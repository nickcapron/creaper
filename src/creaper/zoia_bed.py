"""The tension bed for the ZOIA: one held note, a feedback texture, one Tension control.

Why on the pedal (sound review 2026-12-09, 3.3): a feedback network tuned blind in numpy
needs a render per guess; on the pedal a CC moves it and the print is the result. Print
the same bed at three Tension settings (notes["prints"]) and the game crossfades them as
an occupation worsens: adaptive music from one patch.

The chain:

    seeds (2-3 Oscillators at the played note, the second FM-ing the first) -> a low-pass
    that follows the note (tone) ---------------------------------------+
    Noise -> a band-pass (air colour) -> VCA (Air) -------------------+-> VCA opened by an
    ADSR on the key (gate) -> both Delay Lines, and a little straight to the panner

    Delay Line A -> SV filter -> Diffuser -> Compressor (left)  -> feedback VCA -> Delay Line B
    Delay Line B -> SV filter -> Diffuser -> Compressor (right) -> feedback VCA -> Delay Line A

    the Compressor's two sides -> Audio Panner (left from A, right from B) -> Plate Reverb
    -> the outputs

The MIDI note sets the root of the seeds, so the bed follows the song's key. A held note
plays it; note-off closes the gate and the loop and reverb die away.

The feedback amount is the level of one stereo VCA inside the loop (a macro moves knobs,
not connections). A VCA's level stops at 1 (unity), and the connection from it back
into the other delay line is set so that at that top one pass, filter peak included,
is LOOP_TOP_DB: under 0 dB around the loop at every macro setting, by construction. The
Compressor in the loop holds the level where the repeats pile up, as a second guard.

Motion: four slow LFOs (each delay's time, the pan, the clock of a Sample and Hold) and
a Random held by that clock and smoothed by a CV Filter, which moves the two loop
filters' cutoffs apart every few seconds: no ten seconds like the next.

Macros: Tension (feedback, the FM between the seeds and the seeds' filter opening, one
CC), Brightness (the loop filters), Motion (the LFOs' rates), Air (the noise share),
Dissolve (the reverb's mix).

The builder contract (same as zoia_voice): bed_spec(sound, name, ...) gives the
description for zoia_design.compile_patch and the notes (kind, cc_snapshot, not_built,
assumes, play, check, prints); design_bed compiles it. check holds zoia_judge.judge_bed's
measure names, so judge(judge_bed(audio, fs), notes["check"]) reads every line.
"""

from __future__ import annotations

import copy
import math
from typing import Any

from . import zoia_design as zd
from . import zoia_modules as zm
from . import zoia_voice as zv

# One pass through the loop (a delay line, its filter, its Diffuser, the Compressor and
# the feedback VCA into the other line) at the VCA's top (level 1, Tension 127). Two
# passes make the way around the loop: twice this, -6 dB. Leaves room for a pedal whose
# modules add a little gain, and lets a bed fall 60 dB in about 8 s after the key is up.
LOOP_TOP_DB = -3.0
FB_LOW = 0.25                    # the feedback VCA at Tension 0: a pass at -15 dB, one soft repeat
SEEDS_SUM = 0.85                 # the seeds into their low-pass together: under its 1.25 dB peak
SEED_IN, AIR_LOOP = 0.14, 0.15   # the gated seeds and air into each delay line (with the loop's way in: under 1)
TONE_SPAN = 0.3                  # Tension moves the seeds' filter three octaves (0.1 a knob an octave)
BRIGHT_SPAN = 0.15               # Brightness moves the loop filters 1.5 octaves either way
LOOP_B_OFFSET = 0.025            # line B's filter a quarter octave over A's: the two sides differ
DRIFT_DEPTH = 0.1                # the held Random moves each loop filter up to an octave either way
DRIFT_TONE = 0.05                # and the seeds' filter half an octave
DRIFT_FM = 0.3                   # and the FM depth by this share of its top, either way
DRIFT_MS = 900.0                 # and glides there over about this long (the CV Filter)
TIME_DEPTH = 0.003               # an LFO moves a delay's time knob this far: about 4 % of the time
PAN_DEPTH = 0.15                 # the pan LFO sways between 0.35 and 0.65
MOTION_SPAN = 2.0                # Motion: the LFOs at half to twice their designed rates
LFO_RATIOS = (1.0, 0.73, 0.41, 1.9)    # delay A, delay B, pan, the Sample and Hold's clock: never in step
DISSOLVE_TOP = 0.8               # Dissolve 127: the reverb's mix at 0.8 (some loop stays in front)
DIFFUSER_GAIN = 0.7              # -3 dB, where a Diffuser smears best (zoia-architecture 2.6)
COMP_THRESHOLD_DB = -14.0
PRINTS = (("low", 16), ("middle", 64), ("high", 112))   # the Tension CCs to print for the game
SETTLE_S = 4.0                   # the swell skipped before a print is judged
JUDGE_S = 60.0                   # and the minute judged after it (the sound review's length)
DIE_AWAY_S = 20.0                # after note-off, the bed is 60 dB down within this long
FILTER_PEAK = {"lowpass": 1.0 / math.sqrt(0.75), "bandpass": 1.0}   # an SV filter's highest gain at Q 1

FIELDS = ("seeds", "fm_top", "tone", "air", "air_hz", "loop_filter", "loop_hz", "times_ms", "motion_hz", "dissolve",
          "decay_s", "attack_ms", "release_ms", "tension", "note", "dry", "out_db", "description")
SEED_FIELDS = ("wave", "semitones", "cents", "level")

BED_SOUNDS: dict[str, dict] = {
    # dry: the gated seeds' share straight to the panner, the same on both sides; the rest of
    # each side is its own loop line. It sets how alike left and right are (a correlation of
    # 0.1-0.6 is the aim). out_db: the output's trim, set on the twin so the designed bed's
    # play peaks at zoia_judge.TARGET_PEAK_DBFS (renders of all 64 s, seed 0: 'dread' read
    # -11.72 dBFS at 6.0, 'machine room' -13.68 at 9.0, 'radio wash' -11.84 at 4.0). Its peak
    # comes late (37-59 s in), so design_bed does not render it: see design_bed.
    "dread": {
        "description": "Occupation dread: a low saw root, a tritone that rubs against it and a sub octave; dark "
                       "repeats that pile up and turn metallic as Tension rises; slow drift",
        "seeds": [{"wave": "sawtooth", "semitones": 0, "cents": 0, "level": 1.0},
                  {"wave": "sine", "semitones": 6, "cents": 7, "level": 0.6},
                  {"wave": "sine", "semitones": -12, "cents": -4, "level": 0.35}],
        "fm_top": 0.6, "tone": 6.0, "air": 0.3, "air_hz": 2000.0, "loop_filter": "lowpass", "loop_hz": 1000.0,
        "times_ms": [430.0, 610.0], "motion_hz": 0.05, "dissolve": 0.4, "decay_s": 3.0,
        "attack_ms": 2500.0, "release_ms": 1500.0, "tension": 0.4, "note": 36, "dry": 0.1, "out_db": 5.7},
    "machine room": {
        "description": "A machine room: a square-wave hum, a whine an octave and a fifth up, ventilation noise; short "
                       "repeats that rattle, quicker drift",
        "seeds": [{"wave": "square", "semitones": 0, "cents": 0, "level": 0.8},
                  {"wave": "sine", "semitones": 19, "cents": -6, "level": 0.35},
                  {"wave": "triangle", "semitones": 12, "cents": 5, "level": 0.5}],
        "fm_top": 0.4, "tone": 5.0, "air": 0.6, "air_hz": 1200.0, "loop_filter": "bandpass", "loop_hz": 900.0,
        "times_ms": [230.0, 310.0], "motion_hz": 0.11, "dissolve": 0.3, "decay_s": 2.0,
        "attack_ms": 1200.0, "release_ms": 1200.0, "tension": 0.4, "note": 43, "dry": 0.05, "out_db": 10.7},
    "radio wash": {
        "description": "A far radio washing in and out: soft tones an octave and a fifth apart under band-limited "
                       "hiss, the loop rolled off above 1.8 kHz, a wide wet tail",
        "seeds": [{"wave": "sine", "semitones": 0, "cents": 0, "level": 0.8},
                  {"wave": "sine", "semitones": 12, "cents": 9, "level": 0.6},
                  {"wave": "triangle", "semitones": 7, "cents": -5, "level": 0.5}],
        "fm_top": 0.35, "tone": 8.0, "air": 0.7, "air_hz": 3000.0, "loop_filter": "lowpass", "loop_hz": 1800.0,
        "times_ms": [330.0, 470.0], "motion_hz": 0.09, "dissolve": 0.5, "decay_s": 3.0,
        "attack_ms": 2000.0, "release_ms": 1500.0, "tension": 0.4, "note": 48, "dry": 0.22, "out_db": 3.8},
}


def _note_name(note: int) -> str:
    return ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"][note % 12] + str(note // 12 - 1)


def _sound(sound: str | dict) -> tuple[str, dict]:
    if isinstance(sound, str):
        key = sound.strip().lower()
        if key not in BED_SOUNDS:
            raise zd.DesignError(f"no bed sound {sound!r}; there are {', '.join(BED_SOUNDS)}")
        return key, copy.deepcopy(BED_SOUNDS[key])
    if not isinstance(sound, dict):
        raise zd.DesignError("sound is a name from BED_SOUNDS or a dict in its fields")
    unknown = [k for k in sound if k not in FIELDS]
    if unknown:
        raise zd.DesignError(f"not bed fields: {', '.join(unknown)} (the fields: {', '.join(FIELDS)})")
    base = copy.deepcopy(BED_SOUNDS["dread"])
    base.update(copy.deepcopy(sound))
    return "custom", base


def _range(name: str, value: float, lo: float, hi: float) -> float:
    v = float(value)
    if not lo <= v <= hi:
        raise zd.DesignError(f"{name} {v:g}: {lo:g} to {hi:g}")
    return v


def loop_pass_db(tension_cc: int) -> float:
    """One pass through the loop at a Tension CC (0-127): the feedback VCA's level, the
    connection back into the other line and the loop filter's peak (the Diffuser and the
    Compressor add no gain). Twice this is the way around the loop."""
    level = FB_LOW + (1.0 - FB_LOW) * min(max(tension_cc, 0), 127) / 127.0
    return 20 * math.log10(level) + LOOP_TOP_DB


def _loop_in_db(loop_filter: str) -> float:
    """The feedback VCA's connection into the other delay line: LOOP_TOP_DB with the
    filter's peak taken off, so the top of a pass is LOOP_TOP_DB whatever the filter."""
    return LOOP_TOP_DB - 20 * math.log10(FILTER_PEAK[loop_filter])


def bed_spec(sound: str | dict, name: str | None = None, midi_channel: int = 1,
             first_cc: int = zv.FIRST_CC) -> tuple[dict, dict]:
    """(description for zoia_design.compile_patch, notes). sound: a name from BED_SOUNDS
    or a dict in its fields. notes: kind, cc_snapshot (the CCs that make the designed
    sound), not_built, assumes, play (one long held note) and check (judge_bed's names:
    judge it from SETTLE_S for JUDGE_S), prints (the three Tension settings to print for
    the game, each with its whole CC snapshot), loop (one pass's gain at each print)."""
    from . import zoia_judge
    key, s = _sound(sound)
    seeds = s["seeds"]
    if not isinstance(seeds, list) or not 2 <= len(seeds) <= 3:
        raise zd.DesignError("seeds: two or three, each {wave, semitones, cents, level}")
    for i, seed in enumerate(seeds):
        bad = [k for k in seed if k not in SEED_FIELDS]
        if bad:
            raise zd.DesignError(f"seed {i}: not seed fields: {', '.join(bad)} (the fields: {', '.join(SEED_FIELDS)})")
        if seed.get("wave", "sine") not in zv.WAVES:
            raise zd.DesignError(f"seed {i}: wave {seed.get('wave')!r} (one of {', '.join(zv.WAVES)})")
        _range(f"seed {i} semitones", seed.get("semitones", 0), -24, 36)
        _range(f"seed {i} level", seed.get("level", 1.0), 0.05, 1.0)
    if float(seeds[0].get("semitones", 0)) != 0:
        raise zd.DesignError("seed 0 is the root: semitones 0 (the others are tuned from it)")
    fm_top = _range("fm_top", s["fm_top"], 0.0, 0.8)
    tone = _range("tone", s["tone"], 1.0, 32.0)
    air = _range("air", s["air"], 0.0, 1.0)
    air_hz = _range("air_hz", s["air_hz"], 200.0, 12000.0)
    loop_filter = s["loop_filter"]
    if loop_filter not in FILTER_PEAK:
        raise zd.DesignError(f"loop_filter {loop_filter!r}: lowpass or bandpass")
    loop_hz = _range("loop_hz", s["loop_hz"], 150.0, 4000.0)
    times = [float(t) for t in s["times_ms"]]
    if len(times) != 2 or not all(60.0 <= t <= 2000.0 for t in times):
        raise zd.DesignError("times_ms: two delay times, each 60-2000 ms")
    motion_hz = _range("motion_hz", s["motion_hz"], 0.01, 0.4)
    dissolve = _range("dissolve", s["dissolve"], 0.0, DISSOLVE_TOP)
    decay_s = _range("decay_s", s["decay_s"], 0.5, 8.0)
    attack_ms = _range("attack_ms", s["attack_ms"], 5.0, 10000.0)
    release_ms = _range("release_ms", s["release_ms"], 50.0, 4000.0)
    tension = _range("tension", s["tension"], 0.0, 1.0)
    dry = _range("dry", s["dry"], 0.0, 0.5)
    out_db = _range("out_db", s["out_db"], -20.0, 20.0)
    note = int(_range("note", s["note"], 24, 84))
    tone_k = 0.1 * math.log2(tone)
    if tone_k - TONE_SPAN * tension < 0:
        raise zd.DesignError(f"tone {tone:g} at tension {tension:g}: Tension 0 would close the seeds' filter below "
                             f"the root (a tone of at least {2 ** (10 * TONE_SPAN * tension):.2f})")

    skipped: list[str] = []
    mods: list[dict] = []
    conns: list[list] = []
    macros: list[dict] = []
    snapshot: dict[int, int] = {}

    mods.append({"id": "keys", "type": "midi_notes_in", "options": {"midi_channel": midi_channel, "outputs": 1}})
    note_cv, gate_cv = "keys.note_0", "keys.gate_0"

    # the seeds: oscillators at the played note, the second FM-ing the first
    total = sum(float(sd.get("level", 1.0)) for sd in seeds)
    for i, sd in enumerate(seeds):
        oid = f"seed{i}"
        opts: dict[str, Any] = {"waveform": zv.WAVES[sd.get("wave", "sine")]}
        if i == 0 and fm_top > 0:
            opts["fm_in"] = "on"
        mods.append({"id": oid, "type": "oscillator", "options": opts, "params": {}})
        offset = float(sd.get("semitones", 0)) / 120.0 + float(sd.get("cents", 0)) / 12000.0
        if offset >= 0:
            mods[-1]["params"]["frequency"] = {"knob": offset}
        else:                               # below the note: a CV Invert held at the amount sends -x into it
            mods[-1]["params"]["frequency"] = {"knob": 0.0}
            mods.append({"id": f"{oid}_dn", "type": "cv_invert", "params": {"cv_in": {"knob": -offset}}})
            conns.append([f"{oid}_dn.cv_out", f"{oid}.frequency"])
        conns += [[note_cv, f"{oid}.frequency"],
                  [f"{oid}.out", "tone.in", zd._db_text(SEEDS_SUM * float(sd.get("level", 1.0)) / total)]]
    if fm_top > 0:
        mods.append({"id": "fm", "type": "vca"})
        conns += [["seed1.out", "fm.in"], ["fm.out", "seed0.fm_in"]]
    mods.append({"id": "tone", "type": "sv_filter", "options": {"lowpass_output": "on"},
                 "params": {"frequency": {"knob": tone_k}, "resonance": {"knob": 0.0}}})
    conns.append([note_cv, "tone.frequency"])

    # the air: noise through a band-pass, its share on a VCA
    mods.append({"id": "noise", "type": "noise"})
    mods.append({"id": "air_tone", "type": "sv_filter",
                 "options": {"lowpass_output": "off", "bandpass_output": "on"},
                 "params": {"frequency": {"knob": zm.knob("freq", air_hz)}, "resonance": {"knob": 0.0}}})
    mods.append({"id": "air", "type": "vca"})
    conns += [["noise.out", "air_tone.in"], ["air_tone.bandpass", "air.in"]]

    # the gate: everything that sounds goes through one stereo VCA the key opens, the seeds on
    # its left and the air on its right. The air goes into the loop only, whose delays make the
    # two sides different noise; the seeds also go a little straight to the panner (the root's body)
    mods.append({"id": "swell", "type": "adsr",
                 "params": {"attack": {"knob": zm.knob("time60", attack_ms)}, "decay": {"knob": zm.knob("time60", 300.0)},
                            "sustain": {"knob": 1.0}, "release": {"knob": zm.knob("time60", release_ms)}}})
    mods.append({"id": "gate", "type": "vca", "options": {"channels": "stereo"}})
    conns += [[gate_cv, "swell.gate"], ["swell.cv_out", "gate.level"],
              ["tone.lowpass", "gate.in_l"], ["air.out", "gate.in_r"]]

    # the loop: two delay lines cross-fed through a filter and a Diffuser each, one stereo
    # Compressor and one stereo feedback VCA for both lines
    out_name = loop_filter
    loop_k = zm.knob("freq", loop_hz)
    loop_in = _loop_in_db(loop_filter)
    for side, (line, other, t) in enumerate((("a", "b", times[0]), ("b", "a", times[1]))):
        ch = "l" if side == 0 else "r"
        k = loop_k + (LOOP_B_OFFSET if line == "b" else 0.0)
        mods.append({"id": f"delay_{line}", "type": "delay_line", "options": {"max_time": "16s"},
                     "params": {"delay_time": {"knob": zm.knob("delay16", t)}}})
        mods.append({"id": f"loop_{line}", "type": "sv_filter",
                     "options": {"lowpass_output": "on" if loop_filter == "lowpass" else "off",
                                 "bandpass_output": "on" if loop_filter == "bandpass" else "off"},
                     "params": {"frequency": {"knob": k}, "resonance": {"knob": 0.0}}})
        mods.append({"id": f"smear_{line}", "type": "diffuser",
                     "params": {"gain": {"knob": DIFFUSER_GAIN}, "size": {"knob": 0.25 + 0.1 * side}}})
        conns += [["gate.out_l", f"delay_{line}.in", zd._db_text(SEED_IN)],
                  ["gate.out_r", f"delay_{line}.in", zd._db_text(AIR_LOOP)],
                  [f"delay_{line}.out", f"loop_{line}.in"], [f"loop_{line}.{out_name}", f"smear_{line}.in"],
                  [f"smear_{line}.out", f"comp.in_{ch}"],
                  [f"comp.out_{ch}", f"feedback.in_{ch}"],
                  [f"feedback.out_{ch}", f"delay_{other}.in", f"{loop_in:.2f} dB"]]
    mods.append({"id": "comp", "type": "compressor", "options": {"channels": "stereo"},
                 "params": {"threshold": {"knob": zm.knob("threshold80", COMP_THRESHOLD_DB)}}})
    mods.append({"id": "feedback", "type": "vca", "options": {"channels": "stereo"}})

    # the motion: four slow LFOs and a Random held by the fourth, smoothed, on the loop filters
    rates = [motion_hz * r for r in LFO_RATIOS]
    lfo_ids = ["sway_a", "sway_b", "sway_pan", "clock"]
    for lid, hz, wave, bipolar in zip(lfo_ids, rates, ("sine", "sine", "triangle", "square"), (True, True, True, False)):
        mods.append({"id": lid, "type": "lfo", "options": {"waveform": wave, "output": "-1..1" if bipolar else "0..1"},
                     "params": {"frequency": {"knob": zm.knob("rate40", hz)}}})
    conns += [["sway_a.cv_out", "delay_a.delay_time", zv._pct(TIME_DEPTH)],
              ["sway_b.cv_out", "delay_b.delay_time", zv._pct(TIME_DEPTH)],
              ["sway_pan.cv_out", "pan.pan", zv._pct(PAN_DEPTH)],
              ["clock.cv_out", "hold.trigger"]]
    mods.append({"id": "chance", "type": "random", "options": {"output": "-1..1"}})
    mods.append({"id": "hold", "type": "sample_and_hold"})
    mods.append({"id": "drift", "type": "cv_filter", "params": {"time_constant": {"knob": zm.knob("time60", DRIFT_MS)}}})
    mods.append({"id": "drift_inv", "type": "cv_invert"})
    conns += [["chance.cv_out", "hold.cv_in"], ["hold.cv_out", "drift.cv_in"],
              ["drift.cv_out", "loop_a.frequency", zv._pct(DRIFT_DEPTH)],
              ["drift.cv_out", "drift_inv.cv_in"], ["drift_inv.cv_out", "loop_b.frequency", zv._pct(DRIFT_DEPTH)],
              ["drift.cv_out", "tone.frequency", zv._pct(DRIFT_TONE)]]
    if fm_top > 0:
        conns.append(["drift_inv.cv_out", "fm.level", zv._pct(DRIFT_FM * fm_top)])

    # out: line A left, line B right, a little of the gated seeds on both, the plate last
    mods.append({"id": "pan", "type": "audio_panner", "options": {"channels": "2in->2out"}})
    mods.append({"id": "plate", "type": "plate_reverb",
                 "params": {"decay": {"knob": zm.knob("decay", decay_s)}, "mix": {"knob": dissolve}}})
    mods.append({"id": "out", "type": "audio_output", "params": {"gain": f"{out_db:g} dB"}})
    conns += [["comp.out_l", "pan.in_l", zd._db_text(1.0 - dry)], ["comp.out_r", "pan.in_r", zd._db_text(1.0 - dry)],
              ["pan.out_l", "plate.in_l"], ["pan.out_r", "plate.in_r"],
              ["plate.out_l", "out.in_l"], ["plate.out_r", "out.in_r"]]
    if dry > 0:
        conns += [["gate.out_l", "pan.in_l", zd._db_text(dry)], ["gate.out_l", "pan.in_r", zd._db_text(dry)]]

    # macros
    cc = first_cc

    def macro(label: str, targets: list[tuple[str, float, float]], design: float, smooth: bool = False) -> int | None:
        """targets: (block ref, knob at CC 0, knob at CC 127); design: the designed
        sound's place between them, 0-1 (the same for every target)."""
        nonlocal cc
        while cc in zv.SKIP_CCS:
            cc += 1
        if cc > 119:
            skipped.append(f"macro {label}: no CC left under 120 (start the macros lower)")
            return None
        entry: dict[str, Any] = {"name": label, "cc": cc, "channel": midi_channel,
                                 "to": [{"target": t, "from": {"knob": a}, "to": {"knob": b}} for t, a, b in targets]}
        if smooth:
            entry["smooth"] = True
        macros.append(entry)
        snapshot[cc] = round(min(max(design, 0.0), 1.0) * 127)
        cc += 1
        return cc - 1

    tension_targets = [("feedback.level", FB_LOW, 1.0)]
    if fm_top > 0:
        tension_targets.append(("fm.level", 0.0, fm_top))
    tone_lo = tone_k - TONE_SPAN * tension
    tension_targets.append(("tone.frequency", tone_lo, min(tone_lo + TONE_SPAN, 1.0)))
    tension_cc = macro("Tension", tension_targets, tension, smooth=True)
    bright = [(f"loop_{line}.frequency", max(loop_k + off - BRIGHT_SPAN, 0.0), min(loop_k + off + BRIGHT_SPAN, 1.0))
              for line, off in (("a", 0.0), ("b", LOOP_B_OFFSET))]
    macro("Brightness", bright, 0.5, smooth=True)
    span = MOTION_SPAN
    macro("Motion", [(f"{lid}.frequency", zm.knob("rate40", hz / span), zm.knob("rate40", hz * span))
                     for lid, hz in zip(lfo_ids, rates)], 0.5)
    macro("Air", [("air.level", 0.0, 1.0)], air)
    macro("Dissolve", [("plate.mix", 0.0, DISSOLVE_TOP)], dissolve / DISSOLVE_TOP)

    # what it cannot do, and what it rests on
    skipped += [
        "Ghostverb (the sound review's other choice): built with the Plate Reverb, 16.7 % CPU; Ghostverb's knobs "
        "have no known scale, so its decay and mix could not be set",
        "more than one note: one voice. A new note retunes the seeds at once; what is in the loop keeps the old "
        "pitch until it dies away (play one root per cue, or let the last one fade first)",
        "velocity: the bed ignores it (Tension and the swell set its level)",
        "a pitch shifter in the loop (shimmer): 15 % CPU, past the 60 % budget with three seeds and the plate",
        "the Diffusers' mod width and mod rate: left at their defaults (the twin does not model them)",
    ]
    assumes = [
        "the loop's top (a pass at -3 dB at Tension 127): a VCA's level stops at 1 when CV pushes it past; an SV "
        "filter at resonance 0 is Q 1, its low-pass peaking 1.25 dB and its band-pass 0 dB; the Diffuser adds no "
        "gain (its gain knob an all-pass coefficient, or an output gain, under 1 either way); the Compressor has no "
        "make-up gain. If the pedal's Compressor adds make-up, the loop is louder than this but the Compressor still "
        "holds it",
        "the Delay Line's max_time option lists 16 s fifth (its order is the catalogue's guess) and its time curve "
        "at 16 s is the decoder's five points; two 16 s lines fit the pedal's delay memory",
        "the Diffuser's size is 80-5000 samples in a straight line over its knob",
        "the Plate Reverb's block 2 is mix and block 3 decay (Dissolve moves the mix)",
        "the Oscillator's FM input is linear: a full-scale input swings the frequency by its own (index 1), so "
        f"Tension 127 is an index of {fm_top:g} between the seeds",
        "the Oscillator's waveform option lists sine, square, triangle, sawtooth in that order (not yet checked)",
        "the LFO's rate curve below 1.5 Hz (its five display points): Motion's slow rates rest on it",
        "the noise is white, even between -1 and 1",
        "the ADSR's times follow the time60 curve, a release falling 20 dB in its time",
        "nothing clips between modules below full scale; the Compressor holds the loop near "
        f"{COMP_THRESHOLD_DB:g} dBFS inside the patch",
    ]

    play = [[note, 100, 0.0, SETTLE_S + JUDGE_S]]
    check: dict[str, Any] = {
        "how": f"render play (or print it) and run zoia_judge.judge_bed on {SETTLE_S:g} s to "
               f"{SETTLE_S + JUDGE_S:g} s (the swell skipped), once per print",
        **dict(zoia_judge.BED_CHECK),
    }
    prints = []
    for pname, value in PRINTS:
        snap = dict(snapshot)
        if tension_cc is not None:
            snap[tension_cc] = value
        prints.append({"name": pname, "tension_cc": value, "cc_snapshot": snap,
                       "loop_pass_db": round(loop_pass_db(value), 1)})
    notes = {
        "kind": "bed", "sound": key, "voices": 1, "cc_snapshot": snapshot,
        "not_built": list(dict.fromkeys(skipped)), "assumes": assumes, "play": play, "check": check,
        "prints": prints, "tension_cc": tension_cc,
        "loop": {"pass_db_at_tension_0": round(loop_pass_db(0), 1),
                 "pass_db_at_tension_127": round(loop_pass_db(127), 1),
                 "around_db_at_tension_127": round(2 * loop_pass_db(127), 1)},
        "die_away_s": DIE_AWAY_S,
    }
    spec = {"name": (name or key.title())[:16], "midi_channel": midi_channel, "modules": mods,
            "connections": conns, "macros": macros, "page_names": []}
    return spec, notes


def spec_out_db(spec: dict) -> float:
    """The Audio Output's gain in a bed's spec (dB)."""
    out = next(m for m in spec["modules"] if m["id"] == "out")
    return float(str(out["params"]["gain"]).split()[0])


def spec_at(spec: dict, ccs: dict[int, int] | None = None, every: int | None = None) -> dict:
    """The spec with its macros baked in at fixed CC values and taken out: each target's
    knob where the CC would put it. ccs: {cc: 0-127}; every: one value for every macro
    (ccs wins where both name one). So each extreme of a patch can be compiled and
    checked as a patch of its own."""
    out = copy.deepcopy(spec)
    mods = {m["id"]: m for m in out["modules"]}
    for mac in out.get("macros") or []:
        value = (ccs or {}).get(mac["cc"], every if every is not None else 0)
        f = min(max(int(value), 0), 127) / 127.0
        for t in mac["to"]:
            mid, block = t["target"].split(".", 1)
            lo, hi = t["from"]["knob"], t["to"]["knob"]
            mods[mid].setdefault("params", {})[block] = {"knob": lo + (hi - lo) * f}
    out["macros"] = []
    return out


def design_bed(sound: str | dict, name: str | None = None, midi_channel: int = 1,
               first_cc: int = zv.FIRST_CC):
    """compile_patch on bed_spec: (patch, report, notes). Unlike the other builders it does
    not render play to level it: a bed's peak comes anywhere in its minute (37 to 59 s in on
    the presets, the 4 s windows 3-6 dB apart) and the twin takes about 100 s to render it.
    The presets' out_db was set on such renders; the check holds the preview to it."""
    from . import zoia_judge
    spec, notes = bed_spec(sound, name, midi_channel, first_cc)
    patch, report = zd.compile_patch(spec)
    target = zoia_judge.TARGET_PEAK_DBFS
    notes["check"]["peak_dbfs@first"] = [round(target - 1.0, 1), round(target + 1.0, 1)]
    notes["level"] = {"target_dbfs": target, "output_gain_db": float(spec_out_db(spec)),
                      "is": "the twin's level, set offline on a render of the whole of play for the presets: the "
                            "pedal's is not yet measured"}
    if isinstance(sound, dict):
        notes["not_built"].append("the level: a bed's peak comes late in its minute and the twin takes about 100 s "
                                  "to render it, so it is not set at design: preview it and move out_db by "
                                  f"peak_dbfs@first's distance from {target:g} dBFS")
    notes["assumes"].append(f"the level: play peaks at {target:g} dBFS on the twin (the presets' out_db was set on "
                            "renders of all of play); the pedal's own level is not yet measured")
    notes["cpu_estimate_percent"] = round(report.cpu, 1)
    return patch, report, notes
