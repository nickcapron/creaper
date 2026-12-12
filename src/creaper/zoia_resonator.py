"""Tuned percussion and struck metal for the ZOIA: a resonator bank (modal synthesis).

A short burst of noise (the strike) rings 4-12 SV band-pass filters in parallel (the
modes). Each mode is one partial of the sound: the played note sets its frequency at a
fixed ratio, and its Q sets how long it rings, about 2.2 x Q / f seconds to fall 60 dB.
Harmonic ratios give kalimba and marimba, stretched ones (1, 2.76, 5.4, 8.93) bars and
bells, scattered ones struck metal and clanks.

Why on the pedal (sound review 2026-12-09, 3.2): nothing else in the user's rig does this,
twelve modes cost about 17 % of its CPU, and the strike is audio, so the 750 Hz control
rate never touches the attack. A Random fired by the gate moves two or three modes a few
per cent on every hit, so no two hits are the same.

The chain: Noise -> VCA opened by a 2-8 ms attack-decay envelope (the strike) -> one SV
low-pass that colours it (Hardness: its cutoff, a multiple of the note's frequency) ->
the modes -> the fundamental straight on, the upper modes through a VCA (Brightness) ->
a VCA with an ADSR that ends the ring when the key comes up -> the outputs.

Levels. A band-pass ringing after a short strike swings by about w0 x sqrt(strike energy),
so the higher a mode the louder it rings: each mode's input is cut by its ratio to even
that out, and the strike gets shorter as the note rises (half the length an octave up)
so the level climbs 2-4 dB an octave instead of 6. Noise rings each mode at a level that
differs on every hit (Rayleigh: one hit in five a mode is 6 dB down), so a tuned sound
also strikes with a sine at the note, which rings the fundamental the same every time.
Every level here rests on the twin's band-pass, whose gain at the centre is Q: the
pedal's has not been measured (probe task 2.4).

The builder contract (same as zoia_voice): resonator_spec(sound, name, ...) gives the
description for zoia_design.compile_patch and the notes (cc_snapshot, not_built,
assumes, play, check); design_resonator compiles it.
"""

from __future__ import annotations

import math
import random

from . import zoia_design as zd
from . import zoia_judge as zj
from . import zoia_modules as zm
from . import zoia_voice as zv

FS = 48000
NOISE_POWER = 1.0 / 3.0          # white noise even between -1 and 1 (the twin's; the pedal's is not measured)
MODE_LEVEL = 0.2                 # each mode's typical ring amplitude under a full strike: 14 dB under full scale
PEAK_SPREAD_DB = 4.0             # each hit of play (tuned) or their median (untuned) within this of the target
TUNED_HIT_DB = 2.0               # a sine-struck hit's peak sits this far either side (noise strikes its upper modes)
UNTUNED_HIT_DB = 5.0             # one noise-struck hit can sit this far either side of the usual
# a hit's peak over the modes' summed rms amplitude, measured on the twin: about 2 dB when a sine
# rings the fundamental the same every time, 6.5 dB when noise rings every mode
PEAK_OVER_RMS_DB = (2.0, 6.5)
TOP_HZ = 20000.0
BRIGHT_DESIGN = 0.5              # the upper modes' VCA at the designed sound: room to brighten 6 dB
VARIATION_DESIGN = 0.5           # the Variation macro's knob at the designed sound: the preset's `vary`
# the strike's decay knob per unit of note CV that halves the strike an octave up: time60 is
# 1.33 ms x 45113^k and an octave of note is 0.1 of a knob, so ln 2 / (0.1 x ln 45113) = 0.647
STRIKE_KEY_TRACK = math.log(2.0) / (0.1 * math.log(60000.0 / 1.33))
HARDNESS_WINDOW_S = 0.3        # _brightest_hardness counts each mode's ring this long at most

FIELDS = ("ratios", "levels", "q", "strike_ms", "hardness", "release_ms", "vary", "moved", "tuned", "tone", "note",
          "description")


def _struck_metal_ratios(seed: int = 2209, count: int = 12) -> list[float]:
    """Scattered ratios from a fixed seed: log-even between 1.3 and 11, never closer than
    4 % to another, so each mode stands on its own in a spectrum."""
    rng = random.Random(seed)
    out = [1.0]
    while len(out) < count:
        r = round(1.3 * (11.0 / 1.3) ** rng.random(), 3)
        if all(abs(math.log(r / o)) > math.log(1.04) for o in out):
            out.append(r)
    return sorted(out)


RESONATOR_SOUNDS: dict[str, dict] = {
    "kalimba": {
        "description": "Thumb piano: harmonic modes, a soft strike, the fundamental rings and the rest fade fast",
        "ratios": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0], "levels": [1.0, 0.35, 0.2, 0.12, 0.08, 0.05],
        "q": [260.0, 200.0, 160.0, 130.0, 110.0, 100.0], "strike_ms": 3.0, "hardness": 3.0, "release_ms": 900.0,
        "vary": 0.05, "moved": [3, 4, 5], "tuned": True, "tone": 0.5, "note": 72},
    "bar": {
        "description": "A struck bar (glockenspiel, vibes without the motor): the free bar's stretched modes",
        "ratios": [1.0, 2.76, 5.4, 8.93], "levels": [1.0, 0.5, 0.3, 0.2],
        "q": [400.0, 320.0, 260.0, 220.0], "strike_ms": 3.0, "hardness": 4.0, "release_ms": 1500.0,
        "vary": 0.05, "moved": [2, 3], "tuned": True, "tone": 0.5, "note": 72},
    "struck metal": {
        "description": "A sheet or pipe hit with something hard: twelve scattered modes that ring long",
        "ratios": _struck_metal_ratios(), "levels": [1.0, 0.8, 0.7, 0.65, 0.6, 0.5, 0.45, 0.4, 0.35, 0.3, 0.25, 0.2],
        "q": 300.0, "strike_ms": 5.0, "hardness": 8.0, "release_ms": 3000.0,
        "vary": 0.05, "moved": [1, 4, 7], "tuned": False, "tone": 0.0, "note": 48},
    "clank": {
        "description": "A short dull hit on machinery: low-Q scattered modes and a hard strike, gone in a second",
        "ratios": [1.0, 1.59, 2.14, 2.83, 3.71, 4.95], "levels": [1.0, 0.9, 0.7, 0.6, 0.45, 0.3],
        "q": [45.0, 40.0, 35.0, 30.0, 28.0, 25.0], "strike_ms": 6.0, "hardness": 4.0, "release_ms": 250.0,
        "vary": 0.08, "moved": [1, 2, 4], "tuned": False, "tone": 0.0, "note": 43},
}


def _hz(note: float) -> float:
    return 440.0 * 2.0 ** ((note - 69) / 12.0)


def _note_name(note: int) -> str:
    return ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"][note % 12] + str(note // 12 - 1)


def _lowpass_gain(f: float, cutoff: float) -> float:
    """An SV low-pass at resonance knob 0 (Q 1) at f."""
    x = f / cutoff
    return 1.0 / math.sqrt((1.0 - x * x) ** 2 + x * x)


def _brightest_hardness(rings: list[dict]) -> float:
    """The hardness (the strike's cutoff over the note) where the upper modes stand highest
    against the fundamental, each mode's level times the strike low-pass's gain at it, its
    energy counted over HARDNESS_WINDOW_S of its ring at most: the Hardness macro's top."""
    def upper_over_fundamental(h: float) -> float:
        energy = [(m["level"] * _lowpass_gain(m["ratio"], h)) ** 2 * min(m["ring_s"], HARDNESS_WINDOW_S) for m in rings]
        return sum(energy[1:]) / energy[0]
    return max((2 ** (k / 8) for k in range(49)), key=upper_over_fundamental)


def _strike_energy(strike_ms: float) -> float:
    """The strike envelope's squared sum in seconds: a 1.33 ms straight attack (t / 3)
    and a decay that falls 20 dB in strike_ms (t / (2 ln 10))."""
    return 1.33e-3 / 3.0 + strike_ms * 1e-3 / (2.0 * math.log(10.0))


def _strike_integral(strike_ms: float) -> float:
    """The strike envelope's plain sum in seconds: t / 2 for the attack, the decay's time
    constant (strike_ms / ln 10) for the decay."""
    return 1.33e-3 / 2.0 + strike_ms * 1e-3 / math.log(10.0)


def ring_seconds(q: float, hz: float) -> float:
    """Time for a mode to fall 60 dB: 2.2 x Q / f (its decay is e^(-pi f t / Q))."""
    return 3.0 * math.log(10.0) * q / (math.pi * hz)


def _sound(sound: str | dict) -> tuple[str, dict]:
    if isinstance(sound, str):
        key = sound.strip().lower()
        if key not in RESONATOR_SOUNDS:
            raise zd.DesignError(f"no resonator sound {sound!r}; there are {', '.join(RESONATOR_SOUNDS)}")
        return key, dict(RESONATOR_SOUNDS[key])
    if not isinstance(sound, dict):
        raise zd.DesignError("sound is a name from RESONATOR_SOUNDS or a dict in its fields")
    unknown = [k for k in sound if k not in FIELDS]
    if unknown:
        raise zd.DesignError(f"not resonator fields: {', '.join(unknown)} (the fields: {', '.join(FIELDS)})")
    base = dict(RESONATOR_SOUNDS["bar"])
    base.update(sound)
    if "ratios" in sound:
        n = len(sound["ratios"])
        if "levels" not in sound:
            base["levels"] = [1.0 / (i + 1) for i in range(n)]
        if "q" not in sound:
            base["q"] = 300.0
        if "moved" not in sound:
            base["moved"] = [i for i in (1, 2) if i < n]
    return "custom", base


def resonator_spec(sound: str | dict, name: str | None = None, midi_channel: int = 1,
                   first_cc: int = zv.FIRST_CC) -> tuple[dict, dict]:
    """(description for zoia_design.compile_patch, notes). sound: a name from
    RESONATOR_SOUNDS or a dict in its fields. notes: kind, cc_snapshot (the CCs that
    make the designed sound), not_built, assumes, play and check (see the module
    docstring), modes (each mode's ratio, Q and ring time at the sound's note)."""
    key, s = _sound(sound)
    ratios = [float(r) for r in s["ratios"]]
    n = len(ratios)
    if not 4 <= n <= 12:
        raise zd.DesignError(f"{n} modes: a resonator bank has 4-12")
    if abs(ratios[0] - 1.0) > 1e-9 or any(r < 1.0 for r in ratios):
        raise zd.DesignError("ratios start at 1 (the played note) and none is below it")
    levels = [float(v) for v in s["levels"]]
    qs = [float(q) for q in s["q"]] if isinstance(s["q"], (list, tuple)) else [float(s["q"])] * n
    if len(levels) != n or len(qs) != n:
        raise zd.DesignError(f"{n} ratios need {n} levels and {n} Qs (or one Q for all)")
    if any(v <= 0 for v in levels):
        raise zd.DesignError("every mode's level is above 0 (leave a mode out instead)")
    if any(not 1.0 <= q <= 1000.0 for q in qs):
        raise zd.DesignError("each Q is 1-1000 (the SV filter's range)")
    strike_ms = float(s["strike_ms"])
    if not 2.0 <= strike_ms <= 8.0:
        raise zd.DesignError(f"strike {strike_ms:g} ms: 2-8 ms")
    hardness = float(s["hardness"])
    vary = float(s["vary"])
    if not 0.0 <= vary <= 0.1:
        raise zd.DesignError(f"vary {vary:g}: 0 to 0.1 (each moved mode moves up to that share either way)")
    moved = sorted({int(i) for i in s["moved"]})
    if any(not 0 <= i < n for i in moved):
        raise zd.DesignError(f"moved modes are numbered 0-{n - 1}")
    tuned = bool(s["tuned"])
    if tuned and 0 in moved:
        raise zd.DesignError("a tuned sound keeps its fundamental (mode 0) still: take 0 out of moved")
    tone = float(s.get("tone") or 0.0)
    if not 0.0 <= tone <= 0.9:
        raise zd.DesignError(f"tone {tone:g}: 0 to 0.9 (the share of the strike that is a sine at the note)")
    note = int(s["note"])
    release_ms = float(s["release_ms"])
    f0 = _hz(note)
    skipped: list[str] = []
    assumes: list[str] = []
    mods: list[dict] = []
    conns: list[list] = []
    macros: list[dict] = []
    snapshot: dict[int, int] = {}

    mods.append({"id": "keys", "type": "midi_notes_in", "options": {"midi_channel": midi_channel, "outputs": 1}})
    note_cv = "keys.note_0"
    gate = "keys.gate_0"
    ref_knob = zd.pitch_knob(note)

    # the strike: noise through a VCA an attack-decay envelope opens, shorter as the note rises.
    # Noise rings each mode at a level that differs on every hit (one hit in five a mode is 6 dB
    # down); a tuned sound adds a sine at the note, which rings the fundamental the same every time
    mods.append({"id": "noise", "type": "noise"})
    if tone:
        mods.append({"id": "tone", "type": "oscillator", "options": {"waveform": "sine"},
                     "params": {"frequency": {"knob": 0.0}}})
        conns += [[note_cv, "tone.frequency"], ["tone.out", "strike.in", zd._db_text(tone)]]
    decay_knob = zm.knob("time60", strike_ms) + STRIKE_KEY_TRACK * ref_knob
    if decay_knob > 1.0:
        raise zd.DesignError(f"note {note}: too low for the strike's key tracking")
    mods.append({"id": "strike_env", "type": "adsr", "options": {"sustain_release": "off"},
                 "params": {"attack": {"knob": 0.0}, "decay": {"knob": decay_knob}}})
    mods.append({"id": "strike_inv", "type": "cv_invert"})
    mods.append({"id": "strike", "type": "vca"})
    conns += [[gate, "strike_env.gate"], [note_cv, "strike_inv.cv_in"],
              ["strike_inv.cv_out", "strike_env.decay", f"{STRIKE_KEY_TRACK * 100:.4f}%"],
              ["strike_env.cv_out", "strike.level"], ["noise.out", "strike.in", zd._db_text(1.0 - tone)]]
    floor_note = note + 12.0 * math.log2(strike_ms / 1.33)
    if floor_note < 127:
        top = int(math.floor(floor_note))
        skipped.append(f"a level even across the keyboard: the strike shortens with the note down to the ZOIA's "
                       f"shortest envelope (1.33 ms) at {_note_name(top)}; above it the level climbs 6 dB an "
                       f"octave, not 2-4 (peak_dbfs at notes over {_note_name(top)} reads high)")

    # the strike's colour: a low-pass that follows the note (Hardness)
    if not 1.0 <= hardness <= 64.0:
        raise zd.DesignError(f"hardness {hardness:g}: the strike's cutoff is 1 to 64 times the note's frequency")
    hard_knob = 0.1 * math.log2(hardness)
    mods.append({"id": "colour", "type": "sv_filter",
                 "options": {"lowpass_output": "on", "freq_change": "instant"},
                 "params": {"frequency": {"knob": hard_knob}, "resonance": {"knob": 0.0}}})
    conns += [["strike.out", "colour.in"], [note_cv, "colour.frequency"]]

    # the modes: each one's input cut by its ratio so they ring at one level under a flat strike
    # a mode's ring amplitude per unit of w0: noise rings it by sqrt(power x energy / fs) on
    # average, a sine at its own frequency by half the envelope's sum (only the fundamental)
    a_noise = (1.0 - tone) * math.sqrt(NOISE_POWER * _strike_energy(strike_ms) / FS)
    a_tone = tone * _strike_integral(strike_ms) / 2.0
    rings: list[dict] = []
    upper_sum = sum(levels[1:])
    c = 1.0 / (levels[0] + upper_sum / BRIGHT_DESIGN)
    w_bright = c * upper_sum / BRIGHT_DESIGN
    mods.append({"id": "bright", "type": "vca"})
    expect_sq = steady_sq = 0.0
    for i, (r, q, lv) in enumerate(zip(ratios, qs, levels)):
        f = f0 * r
        a_flat = math.hypot(a_noise, a_tone) if i == 0 else a_noise
        gain_in = MODE_LEVEL / (2.0 * math.pi * f * a_flat)
        if gain_in > 10 ** (zd.DB_MAX / 20):
            skipped.append(f"mode {i} ({f:.0f} Hz at {_note_name(note)}): needs {20 * math.log10(gain_in):+.1f} dB "
                           f"into it, the ZOIA's most is +{zd.DB_MAX:.0f}: it rings "
                           f"{20 * math.log10(gain_in) - zd.DB_MAX:.1f} dB under its level")
            gain_in = 10 ** (zd.DB_MAX / 20)
        mid = f"mode{i}"
        mods.append({"id": mid, "type": "sv_filter",
                     "options": {"lowpass_output": "off", "bandpass_output": "on", "freq_change": "instant"},
                     "params": {"frequency": {"knob": 0.1 * math.log2(r)},
                                "resonance": {"knob": zm.knob("q1000", q)}}})
        conns += [["colour.lowpass", f"{mid}.in", zd._db_text(gain_in)], [note_cv, f"{mid}.frequency"]]
        amp = gain_in * 2.0 * math.pi * f * a_flat * _lowpass_gain(f, f0 * hardness)
        if i == 0:
            conns.append([f"{mid}.bandpass", "amp.in", zd._db_text(c * lv)])
            expect_sq += (c * lv * amp) ** 2
            steady_sq = (c * lv * amp) ** 2 * a_tone ** 2 / a_flat ** 2
        else:
            conns.append([f"{mid}.bandpass", "bright.in", zd._db_text(lv / upper_sum)])
            expect_sq += (w_bright * BRIGHT_DESIGN * lv / upper_sum * amp) ** 2
        rings.append({"mode": i, "ratio": r, "q": round(q, 1), "hz": round(f, 2),
                      "ring_s": round(ring_seconds(q, f), 3), "level": lv})

    # the hit-to-hit variation: a Random per moved mode, held from one gate to the next
    if moved and vary > 0:
        depth = 0.1 * math.log2(1.0 + vary) / VARIATION_DESIGN
        for i in moved:
            mods.append({"id": f"rnd{i}", "type": "random", "options": {"output": "-1..1", "new_value_on_trigger": "on"}})
            # a tuned sound's Variation is no macro (see below): its depth is fixed at the design
            mods.append({"id": f"vmul{i}", "type": "multiplier",
                         **({"params": {"in_2": {"knob": VARIATION_DESIGN}}} if tuned else {})})
            conns += [[gate, f"rnd{i}.trigger"], [f"rnd{i}.cv_out", f"vmul{i}.in_1"],
                      [f"vmul{i}.cv_out", f"mode{i}.frequency", f"{depth * 100:.4f}%"]]

    # the end of the ring: an ADSR that holds while the key is down and releases after
    mods.append({"id": "amp_env", "type": "adsr",
                 "params": {"attack": {"knob": 0.0}, "decay": {"knob": zm.knob("time60", 300.0)},
                            "sustain": {"knob": 1.0}, "release": {"knob": zm.knob("time60", release_ms)}}})
    mods.append({"id": "amp", "type": "vca"})
    rms = math.sqrt(expect_sq)
    noise_share = 1.0 - steady_sq / expect_sq
    peak_over = PEAK_OVER_RMS_DB[0] + (PEAK_OVER_RMS_DB[1] - PEAK_OVER_RMS_DB[0]) * noise_share
    # a first guess at the output's gain, from the modes' expected level; design_resonator trims it
    # to a render of play's first hit (zoia_voice.level)
    gain_db = zj.TARGET_PEAK_DBFS - peak_over - 20.0 * math.log10(rms)
    if not -100.0 <= gain_db <= 20.0:
        raise zd.DesignError(f"the output would need {gain_db:+.1f} dB: check the levels")
    mods.append({"id": "out", "type": "audio_output", "params": {"gain": f"{gain_db:.2f} dB"}})
    conns += [[gate, "amp_env.gate"], ["amp_env.cv_out", "amp.level"],
              ["bright.out", "amp.in", zd._db_text(w_bright)],
              ["amp.out", "out.in_l"], ["amp.out", "out.in_r"]]

    # macros
    cc = first_cc

    def macro(label: str, targets: list[tuple[str, float, float]], design: float) -> int | None:
        """targets: (block ref, from knob, to knob); design: where the first target sits."""
        nonlocal cc
        while cc in zv.SKIP_CCS:
            cc += 1
        if cc > 119:
            skipped.append(f"macro {label}: no CC left under 120 (start the macros lower)")
            return None
        lo, hi = targets[0][1], targets[0][2]
        macros.append({"name": label, "cc": cc, "channel": midi_channel,
                       "to": [{"target": t, "from": {"knob": a}, "to": {"knob": b}} for t, a, b in targets]})
        snapshot[cc] = round(min(max((design - lo) / (hi - lo), 0.0), 1.0) * 127)
        cc += 1
        return cc - 1

    q_knobs = [zm.knob("q1000", q) for q in qs]
    up = min(math.log(2.0) / math.log(1000.0), 1.0 - max(q_knobs))      # least damping: every Q doubled
    down = min(math.log(10.0) / math.log(1000.0), min(q_knobs))          # most: every Q a tenth
    if up + down > 0.01:
        macro("Damping", [(f"mode{i}.resonance", k + up, k - down) for i, k in enumerate(q_knobs)], q_knobs[0])
    # from the strike's cutoff on the note (the darkest) to where it is brightest: past that the
    # cutoff is over the modes that carry the energy and its Q 1 shoulder leaves them, so the
    # sound stops changing and dulls a little (the range went to 2.8 times the design: its top
    # half moved nothing, and 'struck metal' dipped at the top)
    lo_h = 0.0
    hi_h = min(max(hard_knob, 0.1 * math.log2(_brightest_hardness(rings))), 0.75)
    macro("Hardness", [("colour.frequency", lo_h, hi_h)], hard_knob)
    macro("Brightness", [("bright.level", 0.0, 1.0)], BRIGHT_DESIGN)
    if moved and vary > 0 and not tuned:
        macro("Variation", [(f"vmul{i}.in_2", 0.0, 1.0) for i in moved], VARIATION_DESIGN)
    elif moved and vary > 0:
        # the modes a tuned sound can move are its upper ones, which ring far under the fundamental
        # and die fast ('kalimba' and 'bar': 55-110 dB under it, so the macro moved nothing audible);
        # the ones that carry its energy are the fundamental and the first overtone, and moving
        # those a few per cent from hit to hit is heard as the note (or its octave) going out of tune
        skipped.append("Variation as a macro: on a tuned sound the modes that carry the energy are the fundamental "
                       "and the first overtone, and moving them hit to hit is heard as a tuning wobble; the upper "
                       "modes it may move ring 30 dB or more under the fundamental and die within 0.2 s. The "
                       f"designed variation stays (modes {', '.join(map(str, moved))}, {vary * 100:.0f} % either way), "
                       "with no CC")

    # what it cannot do, and what it rests on
    skipped.append("inharmonicity as one macro: not built (each mode's ratio is its own knob; spreading them "
                   "together needs a CV into every mode scaled by its ratio). Pick a sound with the spread you want")
    skipped.append("more than one voice: a new note retunes the modes still ringing from the last one (fine for "
                   "one hit at a time, audible in a fast melody: the last note's tail jumps to the new pitch)")
    top_ratio = max(ratios) * (1.0 + 2.0 * vary)
    top_note = int(math.floor(69 + 12 * math.log2(TOP_HZ / (440.0 * top_ratio))))
    if top_note < 127:
        skipped.append(f"notes above {_note_name(top_note)} ({top_note}): the top mode (ratio {max(ratios):g}, "
                       f"moved up to {2 * vary * 100:.0f} % by Variation) passes 20 kHz; play up to {_note_name(top_note)}")
    if tone:
        skipped.append("an even level hit to hit in the upper modes: noise strikes them, so each one's level "
                       "differs on every hit (the sine keeps the fundamental steady: a hit's peak within about 2 dB)")
    else:
        skipped.append("an even level hit to hit: the strike is noise, so each mode's level differs on every hit "
                       "(about one hit in five has a mode 6 dB under its usual level) and one hit's peak can sit "
                       "5 dB either side of the usual: peak_dbfs is for the median of several hits")

    assumes += [
        "every level here: the SV filter's band-pass has gain Q at its centre (the twin's model); if the pedal's "
        "is normalised to 1 the modes come out 20 x log10(Q) dB quieter (about 50 dB at Q 300). Probe task 2.4",
        "the SV filter rings stably at Q 25-1000 on the pedal and keeps the resonance knob's Q = 1000^k (Empress's "
        "'1000^CV'); ring times are 2.2 x Q / f on that reading. Probe task 2.4",
        "the noise is white, even between -1 and 1 (the strike's level follows from its power)",
        "the ADSR's times follow the time60 curve and a decay falls 20 dB in its time; the strike's length and its "
        "key tracking (half as long an octave up) rest on it",
        "a Random with new_value_on_trigger holds its value until the next trigger and fires on the gate's rise",
        "nothing clips between modules below full scale; each mode rings at about -14 dBFS inside the patch",
    ]
    if tone:
        assumes.append("the Oscillator's waveform option lists sine first (the catalogue's guess, not yet checked "
                       "on a pedal): if it is another wave, the strike's tone rings the harmonics too")

    # the test phrase and what a render of it should measure
    hit = round(min(max(ring_seconds(qs[0], f0), 0.6), 2.5), 2)
    gap = round(hit + 0.4, 2)
    fifth = note + 7 if note + 7 <= top_note else note - 5
    play = [[note, 100, 0.0, hit], [note, 100, gap, hit], [fifth, 100, 2 * gap, hit]]
    # names are zoia_judge's ('@#0' the first hit of play, '@#2' the fifth): judge(audition(..., check=check), check)
    # reads every line. At the designed sound Variation moves the moved modes up to vary either way of their design
    spread = 1.0 + (vary if moved else 0.0)

    def windows(nt: int) -> dict:
        hz = [_hz(nt) * r for r in ratios]
        wide = [spread if i in moved else 1.0 for i in range(n)]
        return {"hz": [round(f, 2) for f in hz],
                "range": [[round(f / w * 0.97, 1), round(f * w * 1.03, 1)] for f, w in zip(hz, wide)]}
    still = [i for i in range(n) if i not in moved]
    check = {
        ("peak_dbfs" if tone else "median_peak_dbfs"): [zj.TARGET_PEAK_DBFS - PEAK_SPREAD_DB,
                                                         zj.TARGET_PEAK_DBFS + PEAK_SPREAD_DB],
        "peak_dbfs_of": "each hit" if tone else "the median of the hits in play (one hit can be 5 dB either side)",
        "over_full_scale": "none: no module's output passes full scale",
        "mode_hz@#0": windows(note),
        f"mode_hz@#{len(play) - 1}": windows(fifth),
        "mode_hz_note": f"each mode within 3 % of its design; the moved modes ({', '.join(map(str, moved)) or 'none'}) "
                        f"{vary * 100:.0f} % further either way at the designed Variation",
        "ring_s@#0": {"hz": [round(_hz(note) * ratios[i], 2) for i in still],
                      "range": [[round(ring_seconds(qs[i], _hz(note) * ratios[i]) * 0.75, 3),
                                 round(ring_seconds(qs[i], _hz(note) * ratios[i]) * 1.25, 3)] for i in still]},
        "ring_s_of": "the modes Variation does not move",
        "partials_moved_percent": [0.0, round(((1.0 + vary) ** 2 - 1.0) * 100, 1)],
        "level_per_octave": "on average over many hits it climbs 2 to 4 dB an octave (6 above the note where the "
                            "strike stops shortening); play's three hits cannot show it, each hit's level varies "
                            "2-5 dB (zoia_judge's level_per_octave_db reads it over a longer phrase)",
    }
    if tuned:
        check["cents_between_repeats"] = [0.0, 5.0]
    notes = {
        "kind": "resonator", "sound": key, "voices": 1, "cc_snapshot": snapshot,
        "not_built": list(dict.fromkeys(skipped)), "assumes": assumes, "play": play, "check": check,
        "modes": rings, "top_note": top_note,
    }
    spec = {"name": (name or key.title())[:16], "midi_channel": midi_channel, "modules": mods,
            "connections": conns, "macros": macros, "page_names": []}
    return spec, notes


def design_resonator(sound: str | dict, name: str | None = None, midi_channel: int = 1,
                     first_cc: int = zv.FIRST_CC):
    """compile_patch on resonator_spec, then zoia_voice.level_notes: the Audio Output's gain
    trimmed so play's first hit peaks at zoia_judge.TARGET_PEAK_DBFS on the twin (seed 0).
    Returns (patch, report, notes)."""
    spec, notes = resonator_spec(sound, name, midi_channel, first_cc)
    patch, report = zv.level_notes(spec, notes)
    # the first hit is the target at the twin's seed 0; another seed's (or a print's) is within the
    # spread the noise in the strike gives it
    t = notes["level"]["target_dbfs"]
    spread = UNTUNED_HIT_DB if notes["check"].get("median_peak_dbfs") else TUNED_HIT_DB
    notes["check"]["peak_dbfs@first"] = [round(t - spread, 1), round(t + spread, 1)]
    notes["cpu_estimate_percent"] = round(report.cpu, 1)
    return patch, report, notes
