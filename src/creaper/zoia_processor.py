"""The ZOIA as an effect for sounds made in code: alien versions of the weapon set, tails
that bloom after the hit, smeared far-away versions.

Why (sound review 2026-12-09, sections 2 and 3.4): code beat synthesis for battle sound
effects (2026-11-26), so the pedal's only safe way into them is to process sounds code
already made. The code keeps the per-sample detail; the pedal adds what it does well.

A processor is a patch with no MIDI notes: REAPER plays the dry sound out of the
interface into the pedal's left input, and records what comes back. The output is all
wet: the blend with the dry sound is done in REAPER. An Env Follower on the input moves
the effect, so each sound shapes its own effect and no two come back the same.

Three chains (PROCESSOR_SOUNDS):
- 'alien voice': Ring Modulator -> Aliaser -> a short Delay Line comb -> a low-pass. The
  follower moves the ring frequency: a loud hit rings hundreds of Hz away from its own
  harmonics, and as it decays the ring falls to a slow flutter, so a quiet sound keeps
  its harmonics and a loud one does not.
- 'tail': a low-pass -> Plate Reverb (all wet) -> a VCA the follower ducks, so the tail is
  held down while the hit sounds and blooms after it.
- 'smear': three Diffusers fed by the input and by a Delay Line loop through a low-pass
  and a VCA (the repeats), the loop held under 0 dB.

Macros, where they mean something for the chain: Amount (alien voice: how far the
sound's level moves the ring; tail: how deep the ducking; smear: the repeats), Pitch
(alien voice: the ring frequency), Size (the comb's, the plate's or the loop's length),
Darkness (the low-pass, falling as the CC rises). notes["macro_measures"] says which
measure each one moves and which way.

The Pitch Shifter is left out: it costs 15 % and its knob's scale is not known. The
alien voice is still a ring modulator without it (not_built says so).

measure(dry, wet, fs, f0) gives the numbers the check holds, by name, so
zoia_judge.judge(measure(...), notes["check"]) reads them. make_test_input() makes the input
the check is written for: a noise burst with a decaying tone under it, in numpy.

The builder contract (same as zoia_voice): processor_spec(sound, name, ...) gives the
description for zoia_design.compile_patch and the notes (kind, cc_snapshot, not_built,
assumes, play, check, needs_audio); design_processor compiles it.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from . import zoia_design as zd
from . import zoia_modules as zm
from . import zoia_voice as zv

FS = 48000
BLOCK_MS = 64 / FS * 1000.0      # one hop between modules on the pedal (and in the twin): a feedback loop's extra length
TEST_F0 = 220.0                  # the test input's tone
TEST_PEAK_DB = -6.0              # the test input's peak: a code-made hit, mastered with headroom

# alien voice
RING_PITCH_SPAN = 0.2            # the Pitch macro moves the ring 2 octaves either way (0.1 a knob per octave)
RING_DESIGN_KNOB = 0.2           # the ring's own knob at the designed sound, the middle of the Pitch macro
ALIEN_IN_TRIM = 0.5              # the input into the ring: headroom for the comb and the low-pass
ALIEN_DIRECT = 0.5               # the aliased ring straight to the low-pass
ALIEN_COMB = 0.5                 # and through the comb
ALIEN_RISE_MS = 5.0
SIZE_ALIEN_MS = (3.0, 30.0)      # the Size macro's range: the comb's first echo, a metal box to a pipe
# tail
TAIL_IN_TRIM = 0.5
TAIL_RISE_MS = 2.0               # the duck grabs within the hit's first milliseconds
TAIL_PLATE_DB = -2.0             # the plate's level from the test hit, undocked (the twin's reverb, at 2.5 s)
TAIL_DUCK_CV = 0.72              # the follower's mean under the tail's energy: the duck keeps 1 - 0.72 x Amount of it
SIZE_TAIL_S = (1.0, 8.0)
# smear
SMEAR_IN = 0.4                   # input and loop return into the first diffuser: they sum under full scale
SMEAR_RETURN = 0.6
SMEAR_DIFFUSER_SAMPLES = (240, 480, 960)       # sizes rising, as the notes advise (80, 160, 400 and up)
SMEAR_DIFFUSER_GAIN_DB = -3.0                  # the best smear (notes: about -3 dB)
SIZE_SMEAR_MS = (30.0, 400.0)
# every chain
DARK_HZ = (18000.0, 600.0)       # the Darkness macro: the low-pass from open to dark
LP_PEAK = 1.155                  # an SV low-pass at Q 1 peaks 1.25 dB over its passband near the cutoff

CHAIN_FIELDS = {
    "alien voice": ("amount", "ring_hz", "ring_floor_hz", "aliasing", "size_ms", "feedback_db", "cutoff_hz", "fall_ms"),
    "tail": ("amount", "decay_s", "cutoff_hz", "fall_ms"),
    "smear": ("amount", "size_ms", "cutoff_hz"),
}

PROCESSOR_SOUNDS: dict[str, dict] = {
    "alien voice": {
        "chain": "alien voice",
        "description": "Radio barks and alien weapons: the sound rings against a carrier its own level sets (a loud "
                       "hit hundreds of Hz off its harmonics, a slow flutter as it dies), sample-rate grit and a "
                       "short metal comb",
        "amount": 0.8, "ring_hz": 600.0, "ring_floor_hz": 1.0, "aliasing": 0.03, "size_ms": 9.0,
        "feedback_db": -4.0, "cutoff_hz": 7000.0, "fall_ms": 60.0},
    "tail": {
        "chain": "tail",
        "description": "A plate tail held down while the hit sounds and blooming after it: the far end of a "
                       "corridor, a shot's room",
        "amount": 0.8, "decay_s": 2.5, "cutoff_hz": 5000.0, "fall_ms": 250.0},
    "smear": {
        "chain": "smear",
        "description": "The sound smeared into a dark wash of its own repeats: far away, through walls, a memory "
                       "of the hit",
        "amount": 0.7, "size_ms": 120.0, "cutoff_hz": 3500.0},
}


def _sound(sound: str | dict) -> tuple[str, dict]:
    if isinstance(sound, str):
        key = sound.strip().lower()
        if key not in PROCESSOR_SOUNDS:
            raise zd.DesignError(f"no processor sound {sound!r}; there are {', '.join(PROCESSOR_SOUNDS)}")
        return key, dict(PROCESSOR_SOUNDS[key])
    if not isinstance(sound, dict):
        raise zd.DesignError("sound is a name from PROCESSOR_SOUNDS or a dict in its fields")
    chain = str(sound.get("chain", "")).strip().lower()
    if chain not in CHAIN_FIELDS:
        raise zd.DesignError(f"a processor dict names its chain: 'chain' is one of {', '.join(CHAIN_FIELDS)}")
    allowed = ("chain", "description") + CHAIN_FIELDS[chain]
    unknown = [k for k in sound if k not in allowed]
    if unknown:
        raise zd.DesignError(f"not fields of the {chain} chain: {', '.join(unknown)} (its fields: {', '.join(allowed)})")
    base = dict(PROCESSOR_SOUNDS[chain])
    base.update(sound)
    base["chain"] = chain
    return "custom", base


def _between(name: str, value: float, lo: float, hi: float, unit: str = "") -> float:
    value = float(value)
    if not lo <= value <= hi:
        raise zd.DesignError(f"{name} {value:g}{unit}: {lo:g} to {hi:g}{unit}")
    return value


def _freq_knob(hz: float) -> float:
    return math.log2(hz / 27.5) / 10.0


def _strength(amp: float, what: str) -> str:
    db = 20.0 * math.log10(amp)
    if db > zd.DB_MAX:
        raise zd.DesignError(f"{what} needs {db:+.1f} dB of connection, the ZOIA's most is +{zd.DB_MAX:.0f}")
    return f"{db:.2f} dB"


def ring_hz_at(dbfs: float, sound: str | dict = "alien voice", amount: float | None = None) -> float | None:
    """The alien voice's ring frequency for an input held at dbfs (the follower's log
    output: 0 at -60 dBFS, 1 at full scale, as the twin reads it), with Pitch at its
    designed middle. None for other chains."""
    _, s = _sound(sound)
    if s["chain"] != "alien voice":
        return None
    a = float(s["amount"] if amount is None else amount)
    cv = min(max(1.0 + dbfs / 60.0, 0.0), 1.0)
    span = math.log2(float(s["ring_hz"]) / float(s["ring_floor_hz"]))
    return float(s["ring_floor_hz"]) * 2.0 ** (span * cv * a / float(s["amount"]))


def processor_spec(sound: str | dict, name: str | None = None, midi_channel: int = 1,
                   first_cc: int = zv.FIRST_CC) -> tuple[dict, dict]:
    """(description for zoia_design.compile_patch, notes). sound: a name from
    PROCESSOR_SOUNDS or a dict with 'chain' and that chain's fields. notes: kind,
    cc_snapshot (the CCs that make the designed sound), not_built, assumes, play (empty:
    a processor plays audio, not notes), needs_audio (True), check (the output against
    the input, by measure()'s names, for make_test_input()), macro_measures, tail_s (how long
    a render should run past the input's end)."""
    key, s = _sound(sound)
    chain = s["chain"]
    amount = _between("amount", s["amount"], 0.0, 1.0)
    cutoff = _between("cutoff_hz", s["cutoff_hz"], DARK_HZ[1], DARK_HZ[0], " Hz")
    skipped: list[str] = []
    assumes: list[str] = []
    mods: list[dict] = []
    conns: list[list] = []
    macros: list[dict] = []
    snapshot: dict[int, int] = {}
    check: dict[str, Any] = {}
    macro_measures: dict[str, dict] = {}

    # the input: the left jack (a mono sound from the interface's output 3)
    mods.append({"id": "inp", "type": "audio_input", "options": {"channels": "left"}})
    dry = "inp.out_l"
    lp = {"id": "dark", "type": "sv_filter", "options": {"lowpass_output": "on"},
          "params": {"frequency": {"knob": _freq_knob(cutoff)}, "resonance": {"knob": 0.0}}}

    if chain == "alien voice":
        ring_hz = _between("ring_hz", s["ring_hz"], 20.0, 12000.0, " Hz")
        floor_hz = _between("ring_floor_hz", s["ring_floor_hz"], 0.05, 40.0, " Hz")
        if ring_hz <= floor_hz * 2:
            raise zd.DesignError("ring_hz is the carrier at a full-scale input: more than twice ring_floor_hz")
        aliasing = _between("aliasing", s["aliasing"], 0.0, 0.2)
        size_ms = _between("size_ms", s["size_ms"], *SIZE_ALIEN_MS, " ms")
        fb_db = _between("feedback_db", s["feedback_db"], -20.0, -1.0, " dB")
        fall_ms = _between("fall_ms", s["fall_ms"], 5.0, 1000.0, " ms")
        if amount <= 0:
            raise zd.DesignError("amount 0 leaves the ring at its floor: the alien voice needs some")
        if floor_hz >= 27.5 * 2 ** (10 * RING_DESIGN_KNOB):
            raise zd.DesignError(f"ring_floor_hz {floor_hz:g}: too high for the Pitch macro's range")
        # the ring's frequency knob: its own (Pitch) + the follower x Amount x depth - a fixed offset down
        span = _freq_knob(ring_hz) - _freq_knob(floor_hz)          # from silence (cv 0) to full scale (cv 1)
        depth = span / amount
        down = RING_DESIGN_KNOB - _freq_knob(floor_hz)
        g = 10 ** (fb_db / 20.0)
        into_comb = (1.0 - g) * 0.98       # the comb's peak gain stays under 0 dB, and its input's two feeds under full scale
        mods += [
            {"id": "follow", "type": "env_follower", "options": {"rise_fall_time": "on"},
             "params": {"rise": f"{ALIEN_RISE_MS:g} ms", "fall": f"{fall_ms:g} ms"}},
            {"id": "amount", "type": "multiplier", "params": {"in_2": {"knob": amount}}},
            {"id": "ring_down", "type": "cv_invert", "params": {"cv_in": {"knob": min(down, 1.0)}}},
            {"id": "ring", "type": "ring_modulator", "params": {"frequency": {"knob": RING_DESIGN_KNOB},
                                                                "mix": {"knob": 1.0}}},
            {"id": "alias", "type": "aliaser", "params": {"amount": {"knob": aliasing}}},
            {"id": "comb", "type": "delay_line", "options": {"max_time": "16s"},
             "params": {"delay_time": {"knob": _delay_knob(size_ms)}}},
            lp,
        ]
        conns += [
            [dry, "follow.in"], [dry, "ring.in", zd._db_text(ALIEN_IN_TRIM)],
            ["follow.cv_out", "amount.in_1"],
            ["amount.cv_out", "ring.frequency", _strength(depth, f"a ring from {floor_hz:g} to {ring_hz:g} Hz at amount {amount:g}")],
            ["ring_down.cv_out", "ring.frequency", _strength(down / min(down, 1.0), "the ring's floor") if down > 1.0 else "0 dB"],
            ["ring.out", "alias.in"],
            ["alias.out", "dark.in", zd._db_text(ALIEN_DIRECT)],
            ["alias.out", "comb.in", zd._db_text(into_comb)],
            ["comb.out", "comb.in", f"{fb_db:.2f} dB"],
            ["comb.out", "dark.in", zd._db_text(ALIEN_COMB)],
        ]
        tail_head = "dark.lowpass"
        # the level: the ring halves a tone's power; the comb adds direct^2 + (comb x into)^2 / (1 - g^2)
        power = ALIEN_IN_TRIM ** 2 * 0.5 * (ALIEN_DIRECT ** 2 + (ALIEN_COMB * into_comb) ** 2 / (1.0 - g * g))
        makeup = 1.0 / math.sqrt(power)
        comb_t60_ms = (size_ms + BLOCK_MS) * 60.0 / -fb_db        # its first echo at size_ms, then a block later each time
        check.update({
            "off_harmonic_rise_db": "over 3",
            "tail_to_minus_60_db_ms": [0.0, round(2.0 * comb_t60_ms + 300.0)],
        })
        # Amount raises the ring (6 Hz to about 1.3 kHz for a loud hit), so the output brightens all
        # the way up; the off-harmonic share is nearly full by CC 64 and tells the top half nothing
        macro_measures = {"Amount": {"measure": "centroid_hz", "as_cc_rises": "up"},
                          "Pitch": {"measure": "centroid_hz", "as_cc_rises": "up"},
                          "Size": {"measure": "comb_ms", "as_cc_rises": "up",
                                   "input": "the noise burst alone: make_test_input(tone=False)"},
                          "Darkness": {"measure": "centroid_hz", "as_cc_rises": "down"}}
        skipped.append("the Pitch Shifter (sound review 3.4 lists it in this chain): left out, it costs 15 % and its "
                       "knob's scale is not known (probe P21); the chain is a ring modulator without it")
        assumes += [
            "the Env Follower's default output (option byte 0) is a log scale, 0 at -60 dBFS and 1 at full scale, "
            "as the twin reads it: the ring frequency at each level (ring_hz_at) rests on it. No probe measures it",
            "the Ring Modulator's mix is block 4 and 1.0 is all ring (the Module Index's order; blocks 2-4 have not "
            "been seen in a real patch); its frequency knob takes a CV below 0 down to 0.03 Hz",
            "the Ring Modulator's carrier is a sine (waveform byte 0, the catalogue's guess) and runs free: a quiet "
            "sound's slow flutter starts at a different phase each time",
            f"the Aliaser's amount ({aliasing:g} of the knob) keeps one sample in {1 + 99 * aliasing:.0f} on the "
            "twin: its unit is disputed (samples or Hz) and nothing has measured it, so the grit may be more or "
            "less than designed",
            "the Delay Line's max_time byte 4 is 16 s (probe P16) and its time follows that setting's curve",
        ]
    elif chain == "tail":
        decay_s = _between("decay_s", s["decay_s"], *SIZE_TAIL_S, " s")
        fall_ms = _between("fall_ms", s["fall_ms"], 20.0, 2000.0, " ms")
        mods += [
            {"id": "follow", "type": "env_follower", "options": {"rise_fall_time": "on"},
             "params": {"rise": f"{TAIL_RISE_MS:g} ms", "fall": f"{fall_ms:g} ms"}},
            {"id": "amount", "type": "multiplier", "params": {"in_2": {"knob": amount}}},
            {"id": "duck_inv", "type": "cv_invert"},
            lp,
            {"id": "plate", "type": "plate_reverb", "params": {"mix": {"knob": 1.0}, "decay": f"{decay_s:g} s"}},
            {"id": "duck", "type": "vca", "options": {"channels": "stereo"}, "params": {"level": {"knob": 1.0}}},
        ]
        conns += [
            [dry, "follow.in"], [dry, "dark.in", zd._db_text(TAIL_IN_TRIM)],
            ["follow.cv_out", "amount.in_1"], ["amount.cv_out", "duck_inv.cv_in"], ["duck_inv.cv_out", "duck.level"],
            ["dark.lowpass", "plate.in_l"], ["dark.lowpass", "plate.in_r"],
            ["plate.out_l", "duck.in_l"], ["plate.out_r", "duck.in_r"],
        ]
        tail_head = "duck"
        # the plate gives back about the power it is fed (the twin's is level-matched, 2 dB under for the test hit);
        # the duck keeps 1 - 0.72 x Amount of the tail's amplitude (both read on the twin, for make_test_input())
        makeup = 1.0 / (TAIL_IN_TRIM * 10 ** (TAIL_PLATE_DB / 20.0) * (1.0 - TAIL_DUCK_CV * amount))
        check.update({
            "wet_peak_delay_ms": "over 80",
            "tail_to_minus_60_db_ms": [round(max(decay_s * 1000.0 - 1200.0, 0.0)), round(decay_s * 1500.0 + 500.0)],
        })
        macro_measures = {"Amount": {"measure": "energy_centre_delay_ms", "as_cc_rises": "up"},
                          "Size": {"measure": "tail_to_minus_60_db_ms", "as_cc_rises": "up"},
                          "Darkness": {"measure": "centroid_hz", "as_cc_rises": "down"}}
        skipped.append("the follower ducks a VCA after the plate, not the plate's mix: the plate stays all wet (mix at "
                       "1), since ducking the mix toward 0 would bring the dry sound back in")
        assumes += [
            "the Plate Reverb's block 2 is mix and block 3 decay (probe P18 settles it): if they are the other way "
            f"round, the mix knob at 1 is an endless decay and the decay knob a mix of {zm.knob('decay', decay_s):.2f}",
            "the Plate Reverb at mix 1 sends no dry sound, and gives back about the power it is fed (the twin's "
            "reverb is level-matched: the output gain rests on it)",
            "the Env Follower's default output is a log scale, 0 at -60 dBFS and 1 at full scale (the twin's "
            "reading): the duck lets go as the sound decays in dB, so how late the tail blooms rests on it",
            "the plate's right input takes the same sound as its left: the left jack alone feeds it",
        ]
    else:   # smear
        size_ms = _between("size_ms", s["size_ms"], *SIZE_SMEAR_MS, " ms")
        for i, samples in enumerate(SMEAR_DIFFUSER_SAMPLES):
            mods.append({"id": f"diff{i}", "type": "diffuser",
                         "params": {"gain": f"{SMEAR_DIFFUSER_GAIN_DB:g} dB", "size": {"knob": (samples - 80) / 4920.0}}})
        mods += [
            {"id": "loop", "type": "delay_line", "options": {"max_time": "16s"},
             "params": {"delay_time": {"knob": _delay_knob(size_ms)}}},
            lp,
            {"id": "repeats", "type": "vca", "params": {"level": {"knob": amount}}},
        ]
        conns += [[dry, "diff0.in", zd._db_text(SMEAR_IN)], ["diff0.out", "diff1.in"], ["diff1.out", "diff2.in"],
                  ["diff2.out", "loop.in"], ["loop.out", "dark.in"], ["dark.lowpass", "repeats.in"],
                  ["repeats.out", "diff0.in", zd._db_text(SMEAR_RETURN)]]
        # the wet is taken after the low-pass, so every pass is darker and the first arrives size_ms late
        # (a far-away pre-delay: slide the take earlier in REAPER for none)
        loop_gain = amount * SMEAR_RETURN * LP_PEAK
        if loop_gain >= 1.0:
            raise zd.DesignError("the smear's loop would reach 0 dB")
        tail_head = "dark.lowpass"
        # the diffusers keep power; the repeats add 1 / (1 - g^2) of it (g at the loop's low end, below its peak)
        g_low = amount * SMEAR_RETURN
        makeup = 1.0 / (SMEAR_IN * math.sqrt(1.0 / (1.0 - g_low * g_low)))
        loop_ms = size_ms + 4 * BLOCK_MS + sum(SMEAR_DIFFUSER_SAMPLES) / FS * 1000.0
        t60_ms = loop_ms * 60.0 / max(-20.0 * math.log10(max(loop_gain, 1e-3)), 1.0)
        check.update({
            "energy_centre_delay_ms": "over 20",
            "tail_to_minus_60_db_ms": [round(t60_ms * 0.3), round(t60_ms * 2.0 + 600.0)],
        })
        macro_measures = {"Amount": {"measure": "tail_to_minus_60_db_ms", "as_cc_rises": "up"},
                          "Size": {"measure": "energy_centre_delay_ms", "as_cc_rises": "up"},
                          "Darkness": {"measure": "centroid_hz", "as_cc_rises": "down"}}
        assumes += [
            "the Diffuser's size knob runs 80 to 5000 samples in a straight line (the notes give the range, not the "
            "curve): the smear's density rests on it; mod width and rate are left at their defaults",
            "the Diffuser keeps the power it is fed (an all-pass, as the twin models it), so the loop's gain is the "
            "VCA's level x the return connection, held under 0 dB",
            "the Delay Line's max_time byte 4 is 16 s (probe P16) and its time follows that setting's curve",
        ]

    # the output: all wet, the same level as the dry sound (blend in REAPER)
    gain_db = 20.0 * math.log10(makeup)
    if not -20.0 <= gain_db <= 20.0:
        raise zd.DesignError(f"the output would need {gain_db:+.1f} dB: check the levels")
    mods.append({"id": "out", "type": "audio_output", "params": {"gain": f"{gain_db:.2f} dB"}})
    if tail_head == "duck":
        conns += [["duck.out_l", "out.in_l"], ["duck.out_r", "out.in_r"]]
    else:
        conns += [[tail_head, "out.in_l"], [tail_head, "out.in_r"]]
    tail_s = check["tail_to_minus_60_db_ms"][1] / 1000.0 + 0.3      # a render this long past the input sees the check's longest tail
    check["level_change_db"] = [-6.0, 6.0]
    check["silence_before_dbfs"] = "under -90"
    check["over_full_scale"] = "none: no module's output passes full scale, with a full-scale input"

    # macros
    cc = first_cc

    def macro(label: str, targets: list[tuple[str, float, float]], design: float) -> None:
        """targets: (block ref, from knob, to knob); design: where the first target sits."""
        nonlocal cc
        while cc in zv.SKIP_CCS:
            cc += 1
        if cc > 119:
            skipped.append(f"macro {label}: no CC left under 120 (start the macros lower)")
            return
        lo, hi = targets[0][1], targets[0][2]
        macros.append({"name": label, "cc": cc, "channel": midi_channel,
                       "to": [{"target": t, "from": {"knob": a}, "to": {"knob": b}} for t, a, b in targets]})
        snapshot[cc] = round(min(max((design - lo) / (hi - lo), 0.0), 1.0) * 127)
        cc += 1

    if chain == "alien voice":
        macro("Amount", [("amount.in_2", 0.0, 1.0)], amount)
        macro("Pitch", [("ring.frequency", RING_DESIGN_KNOB - RING_PITCH_SPAN, RING_DESIGN_KNOB + RING_PITCH_SPAN)],
              RING_DESIGN_KNOB)
        macro("Size", [("comb.delay_time", _delay_knob(SIZE_ALIEN_MS[0]), _delay_knob(SIZE_ALIEN_MS[1]))],
              _delay_knob(size_ms))
    elif chain == "tail":
        macro("Amount", [("amount.in_2", 0.0, 1.0)], amount)
        macro("Size", [("plate.decay", zm.knob("decay", SIZE_TAIL_S[0]), zm.knob("decay", SIZE_TAIL_S[1]))],
              zm.knob("decay", decay_s))
    else:
        macro("Amount", [("repeats.level", 0.0, 1.0)], amount)
        macro("Size", [("loop.delay_time", _delay_knob(SIZE_SMEAR_MS[0]), _delay_knob(SIZE_SMEAR_MS[1]))],
              _delay_knob(size_ms))
    macro("Darkness", [("dark.frequency", _freq_knob(DARK_HZ[0]), _freq_knob(DARK_HZ[1]))], _freq_knob(cutoff))

    skipped.append("a stereo input: the left jack only (the sounds are mono; the tail's plate makes the stereo)")
    assumes += [
        "the input arrives at the pedal's full scale when the dry sound peaks at full scale (the interface's output "
        "level and the pedal's input pad, -12 dB at line level, set together before a print)",
        "nothing clips between modules below full scale; the output gain brings the wet back to the dry sound's level",
    ]
    notes = {
        "kind": "processor", "sound": key, "chain": chain, "voices": 0, "cc_snapshot": snapshot,
        "not_built": list(dict.fromkeys(skipped)), "assumes": assumes, "play": [], "needs_audio": True,
        "check": check, "check_input": f"make_test_input(): a 40 ms noise burst over a {TEST_F0:g} Hz tone (four "
                                       f"harmonics) that falls 60 dB in a second, peaking at {TEST_PEAK_DB:g} dBFS; "
                                       f"measure(dry, wet, f0={TEST_F0:g})",
        "macro_measures": {k: v for k, v in macro_measures.items() if any(m["name"] == k for m in macros)},
        "tail_s": round(tail_s, 2), "wet_only": True,
        "input": "the left jack: from the interface's output 3 at line level, the pedal's input pad at -12 dB",
    }
    spec = {"name": (name or key.title())[:16], "midi_channel": midi_channel, "modules": mods,
            "connections": conns, "macros": macros, "page_names": []}
    return spec, notes


def _delay_knob(ms: float) -> float:
    return zm.knob("delay16", max(ms, 0.02))


def design_processor(sound: str | dict, name: str | None = None, midi_channel: int = 1,
                     first_cc: int = zv.FIRST_CC):
    """compile_patch on processor_spec: (patch, report, notes)."""
    spec, notes = processor_spec(sound, name, midi_channel, first_cc)
    patch, report = zd.compile_patch(spec)
    notes["cpu_estimate_percent"] = round(report.cpu, 1)
    return patch, report, notes


# ---------------------------------------------------------------------- the test input

def make_test_input(peak_db: float = TEST_PEAK_DB, seconds: float = 1.5, lead_s: float = 0.1, f0: float = TEST_F0,
                    seed: int = 7, tone: bool = True) -> np.ndarray:
    """A code-made hit in numpy, mono at 48 kHz: lead_s of silence, then a 40 ms noise
    burst over a tone at f0 (four harmonics at 1, 1/2, 1/3, 1/4) that falls 60 dB in a
    second, the whole peaking at peak_db. What notes["check"] is written for.
    tone=False: the noise burst alone, for comb_ms (a tone's period would read instead)."""
    rng = np.random.default_rng(seed)
    n = int(round(seconds * FS))
    t = np.arange(n) / FS
    partials = sum(np.sin(2 * math.pi * f0 * k * t) / k for k in range(1, 5))
    partials = partials * np.exp(-t * math.log(1000.0))        # -60 dB at 1 s
    burst = np.zeros(n)
    m = int(0.04 * FS)
    burst[:m] = rng.uniform(-1.0, 1.0, m) * np.exp(-np.arange(m) / (0.012 * FS))
    x = burst + (partials / np.abs(partials).max() * 0.7 if tone else 0.0)
    x = x / np.abs(x).max() * 10 ** (peak_db / 20.0)
    return np.concatenate([np.zeros(int(round(lead_s * FS))), x])


# --------------------------------------------------------------------------- measuring

def _mono(x: Any) -> np.ndarray:
    a = np.asarray(x, dtype=float)
    return a if a.ndim == 1 else a.mean(axis=1)


def _db(x: float) -> float | None:
    return round(20.0 * math.log10(x), 2) if x > 0 else None


def _envelope_db(x: np.ndarray, fs: float, frame_s: float = 0.01) -> np.ndarray:
    n = max(int(frame_s * fs), 1)
    count = len(x) // n
    if not count:
        return np.full(1, -200.0)
    rms = np.sqrt(np.mean(np.square(x[:count * n]).reshape(count, n), axis=1))
    return 20.0 * np.log10(np.maximum(rms, 1e-10))


def _off_harmonic_share(x: np.ndarray, fs: float, f0: float, frame_s: float = 0.5) -> float | None:
    """The share of x's energy more than a frame's resolution (or 15 cents) from every
    harmonic of f0, from f0/2 to 20 kHz, over 0.5 s frames (a slow flutter on a
    harmonic counts as on it), in dB. Frames hop a quarter frame over x padded by a frame
    at each end, so every moment weighs the same and a plain delay leaves it unchanged."""
    n = int(frame_s * fs)
    x = np.pad(x, (n, n))
    w = np.blackman(n)
    size = 1 << int(math.ceil(math.log2(n * 2)))
    freqs = np.fft.rfftfreq(size, 1 / fs)
    region = (freqs >= f0 / 2) & (freqs <= min(20000.0, fs * 0.49))
    lobe = 3.0 * fs / n
    k = np.maximum(np.round(freqs / f0), 1)
    width = np.minimum(np.maximum(lobe, k * f0 * (2 ** (15.0 / 1200) - 1)), f0 / 4)
    on = np.abs(freqs - k * f0) <= width
    off_sum = total = 0.0
    for a in range(0, len(x) - n + 1, n // 4):
        power = np.abs(np.fft.rfft(x[a:a + n] * w, size)) ** 2
        total += float(power[region].sum())
        off_sum += float(power[region & ~on].sum())
    if total <= 0:
        return None
    return round(10.0 * math.log10(max(off_sum / total, 1e-12)), 2)


def _comb_ms(x: np.ndarray, fs: float, shortest_ms: float = 1.5, longest_ms: float = 40.0) -> float | None:
    """The lag of the output's strongest repeat between shortest_ms and longest_ms: its
    autocorrelation's highest peak there, in ms (a comb's loop on a noise input; on a
    tone it reads the tone's period)."""
    if not np.any(x):
        return None
    size = 1 << int(math.ceil(math.log2(len(x) * 2)))
    spec = np.fft.rfft(x, size)
    r = np.fft.irfft(np.abs(spec) ** 2, size)[:int(longest_ms * fs / 1000.0) + 2]
    a, b = int(shortest_ms * fs / 1000.0), len(r) - 1
    i = a + int(np.argmax(r[a:b]))
    if r[i] <= 0:
        return None
    return round(i / fs * 1000.0, 2)


def _bands_db(x: np.ndarray, fs: float) -> np.ndarray:
    """Third-octave band powers, 50 Hz to 16 kHz, as dB of the whole."""
    spec = np.abs(np.fft.rfft(x)) ** 2
    freqs = np.fft.rfftfreq(len(x), 1 / fs)
    centres = 50.0 * 2 ** (np.arange(0, 26) / 3.0)
    out = []
    for c in centres:
        band = (freqs >= c * 2 ** (-1 / 6)) & (freqs < c * 2 ** (1 / 6))
        out.append(float(spec[band].sum()))
    p = np.array(out)
    return 10.0 * np.log10(np.maximum(p / max(p.sum(), 1e-30), 1e-20))


def measure(dry: Any, wet: Any, fs: float = FS, f0: float | None = None) -> dict:
    """The output against the input, by the names notes["check"] uses (zoia_judge.judge
    reads them): dry is what went into the pedal, wet what came out ((samples,) or
    (samples, channels), the same start; the shorter is padded with silence).

    take_peak_dbfs, input_peak_dbfs; level_change_db (the output's energy over the
    input's, both sides averaged); silence_before_dbfs (the output's RMS before the input
    starts, -120 for none); dc_dbfs; tail_to_minus_60_db_ms (from the input's last
    sample over 60 dB under its peak to the output's last 10 ms frame over 60 dB under
    its loudest; None if the take ends first); wet_peak_delay_ms (the output's loudest
    10 ms frame after the input's) and energy_centre_delay_ms (the output's centre of
    energy in time after the input's); centroid_hz and input_centroid_hz;
    spectral_change_db (the RMS difference of the two's third-octave band levels, each
    as a share of its whole, over the bands either has within 40 dB of its loudest).
    With f0 (the input's tone): off_harmonic_db and input_off_harmonic_db (the share of
    energy off f0's harmonics) and off_harmonic_rise_db, the first less the second."""
    d = _mono(dry)
    w_frames = np.asarray(wet, dtype=float)
    if w_frames.ndim == 1:
        w_frames = w_frames[:, None]
    n = max(len(d), len(w_frames))
    d = np.pad(d, (0, n - len(d)))
    w_frames = np.pad(w_frames, ((0, n - len(w_frames)), (0, 0)))
    w = w_frames.mean(axis=1)
    out: dict[str, Any] = {"fs": fs}
    dpk, wpk = float(np.abs(d).max()) if n else 0.0, float(np.abs(w_frames).max()) if n else 0.0
    out["take_peak_dbfs"] = _db(wpk)
    out["input_peak_dbfs"] = _db(dpk)
    e_in = float(np.sum(d * d))
    e_out = float(np.mean(np.sum(w_frames * w_frames, axis=0)))
    out["level_change_db"] = round(10.0 * math.log10(e_out / e_in), 2) if e_in > 0 and e_out > 0 else None
    loud = np.nonzero(np.abs(d) > dpk * 1e-3)[0] if dpk > 0 else np.zeros(0, dtype=int)
    if len(loud):
        first, last = int(loud[0]), int(loud[-1])
        before = w_frames[:first]
        if first >= 0.01 * fs:
            rms = float(np.sqrt(np.mean(np.square(before), axis=0)).max())
            out["silence_before_dbfs"] = _db(rms) if rms > 0 else -120.0
        else:
            out["silence_before_dbfs"] = None
    else:
        first = last = 0
        out["silence_before_dbfs"] = None
    seg = int(0.05 * fs)
    if n >= seg:
        count = n // seg
        dc = float(np.abs(np.median(w_frames[:count * seg].reshape(count, seg, -1).mean(axis=1), axis=0)).max())
        out["dc_dbfs"] = _db(dc) if dc > 0 else -120.0
    else:
        out["dc_dbfs"] = None
    frame = 0.01
    env_w, env_d = _envelope_db(w, fs, frame), _envelope_db(d, fs, frame)
    out["tail_to_minus_60_db_ms"] = None
    if wpk > 0 and len(loud):
        top = float(env_w.max())
        over = np.nonzero(env_w > top - 60.0)[0]
        end_frame = int(over[-1]) + 1
        if end_frame < len(env_w) - 1:
            out["tail_to_minus_60_db_ms"] = round(max(end_frame * frame * 1000.0 - last / fs * 1000.0, 0.0), 1)
        out["wet_peak_delay_ms"] = round((int(env_w.argmax()) - int(env_d.argmax())) * frame * 1000.0, 1)
        t = np.arange(n) / fs
        out["energy_centre_delay_ms"] = round(1000.0 * (float(np.sum(t * w * w) / max(np.sum(w * w), 1e-30))
                                                        - float(np.sum(t * d * d) / max(e_in, 1e-30))), 1)
    else:
        out["wet_peak_delay_ms"] = out["energy_centre_delay_ms"] = None

    def centroid(x: np.ndarray) -> float | None:
        p = np.abs(np.fft.rfft(x)) ** 2
        f = np.fft.rfftfreq(len(x), 1 / fs)
        return round(float(np.sum(f * p) / p.sum()), 0) if p.sum() > 0 else None

    out["centroid_hz"], out["input_centroid_hz"] = centroid(w), centroid(d)
    out["comb_ms"] = _comb_ms(w, fs)
    if e_in > 0 and e_out > 0:
        bw, bd = _bands_db(w, fs), _bands_db(d, fs)
        keep = (bw > bw.max() - 40.0) | (bd > bd.max() - 40.0)
        out["spectral_change_db"] = round(float(np.sqrt(np.mean((bw[keep] - bd[keep]) ** 2))), 2)
    else:
        out["spectral_change_db"] = None
    if f0:
        o, i = _off_harmonic_share(w, fs, f0), _off_harmonic_share(d, fs, f0)
        out["off_harmonic_db"], out["input_off_harmonic_db"] = o, i
        out["off_harmonic_rise_db"] = round(o - i, 2) if o is not None and i is not None else None
    return out
