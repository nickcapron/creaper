"""A synth voice for the ZOIA from a sound-design blueprint (sound_design.py: the same
blueprints creaper uses on the microKORG and plugin synths), as a zoia_design
description. Each voice is MIDI note -> oscillators -> filter -> VCA with its own
envelopes; the voices sum into one effects chain and the outputs.

The ZOIA's pitch scale makes the translation exact where it matters: a knob or CV moves
pitch 0.1 an octave, so a filter envelope of 2.5 octaves is a connection at 25 %, full
key tracking is the note CV at 100 %, a pitch LFO of 0.3 semitones is 0.25 %.

Every voice gets MIDI CC macros (cutoff, resonance, attack, release, filter decay, effect
mix, drive): after one card trip creaper shapes the sound by CC alone. The macro knobs
sit at the bottom of their range until a CC arrives, so the designed sound is the CC
snapshot the result lists: send those CCs after selecting the patch (Program Change),
every time.

From the sound review (2026-12-09): a voice with a pitch envelope, distortion or an LFO
on pitch or amp ends in a 30 Hz high-pass (no sub-audio thump); the filters of snappy
voices change frequency `instant`, not `smooth`; mono and unison oscillators, and any
that reach past C6, run 2x upsampled (less aliasing); the distortion's drive is a macro
with a 7 kHz low-pass after it; a resonant voice's cutoff and resonance macros glide
over 20 ms so a 7-bit CC sweep doesn't stair-step. Hard sync is refused: the ZOIA has
none, and the FM voice (zoia_fm) makes the tearing sweep instead.

Pads go paraphonic (sound review 1.8): a pad with a slow amp envelope keeps its
oscillators, amp envelope and VCA per voice but shares one filter, so more voices fit
and a chord change does not cut the last chord's release. When the CPU estimate runs
short, things are given up in this order: the delay (REAPER does it in time with the
song), then the per-voice filters (paraphonic), then voices.

Every patch is levelled: after it is built, the first note of its test phrase (`play`)
is rendered on the twin and the output's gain set so it peaks at
zoia_judge.TARGET_PEAK_DBFS (lower when a full chord would pass CHORD_CEILING_DBFS).
level_notes() does it for the voice, the FM pair and the resonator; a bed peaks too late
in its minute to render at design, so its presets' trims were set offline. The level is
the twin's: the pedal's is unmeasured.

The builder contract (notes): kind, cc_snapshot, not_built, assumes, play (a phrase
that suits the sound: chords for a pad or keys, a line for a bass or lead, hits for a
drum), check (in zoia_judge's names) and macro_measures (what each macro moves).
"""

from __future__ import annotations

import math
import re
from typing import Any

from . import zoia_design as zd
from . import zoia_modules as zm

KEY_TRACK_NOTE = 60            # key-tracked cutoffs are the blueprint's cutoff at middle C
FIRST_CC = 20                  # 20-31 are undefined in the MIDI spec: free for macros
POLY_VOICES = 4
UNISON_VOICES = 3
WAVES = {"saw": "sawtooth", "sawtooth": "sawtooth", "square": "square", "pulse": "square",
         "triangle": "triangle", "sine": "sine"}
LFO_SHAPES = {"triangle": "triangle", "saw": "sawtooth", "square": "square", "sine": "sine", "random": "random"}
SYNC_BEATS = {"1/1": 4.0, "1/2": 2.0, "1/4": 1.0, "1/8": 0.5, "1/16": 0.25, "1/32": 0.125,
              "3/16": 0.75, "3/8": 1.5, "1/4t": 2 / 3, "1/8t": 1 / 3, "1/4d": 1.5, "1/8d": 0.75}


HEADROOM_DB = 6.0
# bank select (0, 32), the sustain pedal (64), and the ZOIA's own: zoia_design keeps that list
SKIP_CCS = frozenset({0, 32, 64} | set(zd.RESERVED_CCS))

HIGH_PASS_ROOM_DB = 1.0       # into the high-pass of a lopsided pulse ('square lead' passed full scale by 0.06 dB)
HIGH_PASS_HZ = 30.0            # on a voice that can thump below hearing (pitch envelope, drive, pitch or amp LFO)
DRIVE_DB = 14.0                # the distortion's input gain in the designed sound (the Drive macro's snapshot)
DRIVE_LOW_PASS_HZ = 7000.0     # after the distortion: its fizz above this is what aliases and grates
SNAPPY_FILTER_DECAY_MS = 400.0     # a filter envelope faster than this, or
SNAPPY_ATTACK_MS = 10.0            # an amp attack faster than this: the filters change `instant`
FILTER_CLOSES = 0.3                # a filter envelope's sustain under this closes the filter after its decay
SUSTAIN_FLOOR = 0.05               # an amp sustain at or under this: the note dies in its decay (Decay, not Release)
MIN_AMP_ATTACK_MS = 2.0            # an amp attack is built no faster: a 1 ms rise reads as a click once the
                                   # drive low-pass and upsampling smooth what follows it (zoia_judge: a 2 ms ramp is not one)
UPSAMPLE_ABOVE_NOTE = 84           # C6: an oscillator that reaches past it from middle C runs 2x upsampled
SMOOTH_RESONANCE = 0.3             # past this resonance a 7-bit cutoff sweep stair-steps: the macros glide
SMOOTH_TIME = "20 ms"
# The Cutoff macro's top at middle C. Past it a low-pass leaves a voice's harmonics alone, and its
# resonant peak (two SV stages: the first stays at Q 1, the ZOIA's lowest) climbs off them, so the
# sound turns duller as the CC rises: 'saw lead' read 918, 921, 810 Hz centroid at CC 64, 96, 127.
CUTOFF_TOP_HZ = 12000.0

# Paraphonic pads: oscillators, VCA and ADSR per voice into one shared filter. Chosen for a
# poly blueprint whose amp envelope is slow (an attack over PAD_ATTACK_MS or a release over
# PAD_RELEASE_MS) and whose filter envelope, if any, is not snappy.
PARAPHONIC_VOICES = 8
PAD_ATTACK_MS = 50.0
PAD_RELEASE_MS = 400.0

# Levels: every patch's first note of `play` peaks at zoia_judge.TARGET_PEAK_DBFS; a full
# chord stays CHORD_MARGIN_DB under CHORD_CEILING_DBFS (the target is lowered for a patch
# whose chord would pass it). The output's gain is -100 to +20 dB.
CHORD_CEILING_DBFS = -3.0
CHORD_MARGIN_DB = 0.5
OUTPUT_GAIN_DB = (-100.0, 20.0)
LEVEL_AFTER_OFF_S = 0.05       # the level render stops this long after the first note's note-off
LEVEL_MAX_S = 12.0             # or here, for a long held note (a bed: its peak is set by then, see level())


def _knob(curve: str, value: float, said: list[str] | None = None, what: str = "") -> float:
    """Held to the knob's range on purpose (a blueprint can ask for less than the ZOIA's
    shortest time); with said, a line for not_built when it had to be."""
    raw = zm.CURVES[curve].to_knob(value)
    k = zm.knob(curve, value)
    shortest = curve == "time60" and raw < k          # "as fast as it goes" is what a 0 ms time means
    if said is not None and abs(raw - k) > 1e-6 and not shortest:
        unit = zm.CURVES[curve].unit
        said.append(f"{what} {value:g} {unit}: built at {zm.CURVES[curve].from_knob(k):.3g} {unit}, the ZOIA's "
                    f"{'lowest' if raw < k else 'highest'}".replace("  ", " "))
    return k


def _k(curve: str, value: float, said: list[str] | None = None, what: str = "") -> dict:
    return {"knob": _knob(curve, value, said, what)}


def _pct(fraction: float) -> str:
    """A CV connection strength: fraction of full scale."""
    return f"{max(abs(fraction), 1e-5) * 100:.4f}%"


def _sync_hz(sync: str, bpm: float) -> float:
    beats = SYNC_BEATS.get(str(sync).lower())
    if beats is None:
        raise zd.DesignError(f"sync {sync!r}: one of {', '.join(SYNC_BEATS)}")
    return bpm / 60.0 / beats


def _env_params(env: dict | None, default: dict, said: list[str] | None = None, what: str = "") -> dict:
    e = {**default, **(env or {})}
    return {"attack": _k("time60", float(e["attack_ms"]), said, f"{what} attack"),
            "decay": _k("time60", float(e["decay_ms"]), said, f"{what} decay"),
            "sustain": {"knob": min(max(float(e["sustain"]), 0.0), 1.0)},
            "release": _k("time60", float(e["release_ms"]), said, f"{what} release")}


def _amp_asked(bp: dict) -> dict:
    return {"attack_ms": 2, "decay_ms": 300, "sustain": 1.0, "release_ms": 120, **(bp.get("amp_env") or {})}


def _snappy_filter_env(bp: dict) -> bool:
    flt = bp.get("filter") or {}
    if not float(flt.get("env_octaves") or 0.0):
        return False
    fenv = {"attack_ms": 2, "decay_ms": 300, "sustain": 0.0, "release_ms": 120, **(bp.get("filter_env") or {})}
    return float(fenv["decay_ms"]) < SNAPPY_FILTER_DECAY_MS


def is_pad(blueprint: dict) -> bool:
    """A poly blueprint with a slow amp envelope (an attack over PAD_ATTACK_MS or a release
    over PAD_RELEASE_MS), a sustain above 0 and no snappy filter envelope: built paraphonic
    unless told not to. Sustain 0 is a struck sound (a bell): each note keeps its own filter."""
    amp = _amp_asked(blueprint)
    return (blueprint.get("voices", "poly") == "poly" and not _snappy_filter_env(blueprint)
            and float(amp["sustain"]) > 0.0
            and (float(amp["attack_ms"]) > PAD_ATTACK_MS or float(amp["release_ms"]) > PAD_RELEASE_MS))


def voice_spec(blueprint: dict, name: str, voices: int | None = None, midi_channel: int = 1,
               first_cc: int = FIRST_CC, bpm: float = 120.0, *, paraphonic: bool | None = None,
               delay: bool = True) -> tuple[dict, dict]:
    """(description for zoia_design.compile_patch, notes): notes holds the CC snapshot
    that plays the designed sound, what the ZOIA couldn't do from the blueprint, and the
    builder contract's play, check and macro_measures (the check's level line is the
    target: design_voice levels the patch to it).

    paraphonic: one filter shared by every voice (None: for a pad, is_pad()); voices then
    defaults to PARAPHONIC_VOICES. delay: False leaves the blueprint's delay out (to fit
    the CPU budget)."""
    from . import sound_design
    unknown = sound_design.unknown_fields(blueprint)
    if unknown:
        raise zd.DesignError(f"not blueprint fields: {', '.join(unknown)}")
    bp = blueprint
    if bp.get("osc_mod") == "sync":
        raise zd.DesignError(
            "osc_mod 'sync': the ZOIA's oscillators have no hard sync. Unsynced, the pitch envelope that should tear "
            "the tone bends the note itself instead ('sync lead' would slide 19 semitones and miss its pitch check). "
            "Build the sweep as an FM voice (zoia_fm.design_fm): an index envelope moves the partials while the "
            "note holds its pitch")
    mode = bp.get("voices", "poly")
    para = is_pad(bp) if paraphonic is None else bool(paraphonic)
    para = para and mode != "mono"
    default_n = PARAPHONIC_VOICES if para and mode == "poly" else UNISON_VOICES if mode == "unison" else POLY_VOICES
    n = 1 if mode == "mono" else int(voices or default_n)
    if not 1 <= n <= 8:
        raise zd.DesignError(f"{n} voices: the ZOIA's MIDI Notes In has 1-8")
    para = para and n > 1
    skipped: list[str] = []
    mods: list[dict] = []
    conns: list[list] = []
    macros: list[dict] = []
    snapshot: dict[int, int] = {}

    vel_amp = float(bp.get("velocity_to_amp") or 0.0)
    flt = bp.get("filter") or {}
    vel_flt = float(flt.get("velocity") or 0.0)
    keys_opts: dict[str, Any] = {"midi_channel": midi_channel, "outputs": n}
    if vel_amp or vel_flt:
        keys_opts["velocity_output"] = "on"
    if mode == "unison":
        keys_opts["greedy"] = "yes"          # every output plays the held note
    mods.append({"id": "keys", "type": "midi_notes_in", "options": keys_opts})

    osc1 = bp.get("osc1") or {"wave": "saw", "level": 1.0}
    osc2 = bp.get("osc2")
    noise = float(bp.get("noise") or 0.0)
    if osc1.get("wave") == "noise":
        noise, osc1 = max(noise, float(osc1.get("level", 1.0))), {"wave": "saw", "level": 0.0}
    if osc2 and osc2.get("wave") == "noise":
        noise, osc2 = max(noise, float(osc2.get("level", 1.0))), None
    l1 = float(osc1.get("level", 1.0))
    l2 = float(osc2.get("level", 1.0)) if osc2 else 0.0
    ring = bp.get("osc_mod") == "ring" and osc2
    if bp.get("legato"):
        skipped.append("legato: the envelopes restart on every note (MIDI Notes In gates each note)")
    total = max(1.0, l1 + l2 + noise)
    if noise:
        mods.append({"id": "noise", "type": "noise"})

    # filter type -> SV outputs; lp24 is two 12 dB stages
    ftype = flt.get("type", "lp24")
    out_name = {"lp24": "lowpass", "lp12": "lowpass", "hp": "highpass", "bp": "bandpass"}.get(ftype)
    if out_name is None:
        raise zd.DesignError(f"filter type {ftype!r}: lp24, lp12, hp or bp")
    sv_opts = {"lowpass_output": "on" if out_name == "lowpass" else "off",
               "highpass_output": "on" if out_name == "highpass" else "off",
               "bandpass_output": "on" if out_name == "bandpass" else "off"}
    key_track = float(flt.get("key_track") or 0.0)
    cutoff = float(flt.get("cutoff_hz", 20000 if not flt else 2000))
    if para:
        # one filter for every note: nothing per note reaches it
        if key_track:
            skipped.append(f"key tracking {key_track:g}: the voices share one filter (paraphonic), so it stays at its "
                           f"cutoff at middle C for every note")
        if vel_flt:
            skipped.append("velocity to the filter: the voices share one filter (paraphonic)")
        key_track = vel_flt = 0.0
    # the CVs that add to the knob at middle C and a typical velocity (100): taken off so the
    # designed cutoff is what plays there, not what plays at velocity 0
    cv_at_reference = key_track * (KEY_TRACK_NOTE - 21) / 120.0 + (vel_flt * 0.2 * 0.8 if vel_flt else 0.0)
    cut_knob = _knob("freq", cutoff, skipped, "cutoff") - cv_at_reference
    # the Cutoff macro's top is CUTOFF_TOP_HZ at the phrase's root (the middle of the sound's range)
    root = _register(*_library_family(bp))
    cut_top = zm.knob("freq", CUTOFF_TOP_HZ) - cv_at_reference - key_track * (root - KEY_TRACK_NOTE) / 120.0
    if cut_knob < 0:
        skipped.append(f"cutoff {cutoff:.0f} Hz with key tracking {key_track} and velocity {vel_flt} needs a knob "
                       f"below 0: set at its lowest")
        cut_knob = 0.0
    resonance = float(flt.get("resonance") or 0.0)
    if resonance > 1.0:
        skipped.append(f"resonance {resonance:g}: built at 1.0, the most creaper uses")
    res_knob = min(resonance, 1.0) * 0.5      # resonance 1.0 = Q 32: near self-oscillation
    # an SV filter's peak rises about as Q: take half of that off the input so resonant sounds don't jump in level
    res_trim = 10 ** (-0.5 * 20 * math.log10(1000.0 ** res_knob) / 20)
    # and headroom: a full-scale oscillator through a filter's peak runs up to +6 dB over (measured on the twin);
    # the output makes it back up (0 dB there, where it was -6 dB before this trim), so the patch's level is
    # unchanged and nothing between modules goes over
    res_trim *= 10 ** (-HEADROOM_DB / 20)
    env_oct = float(flt.get("env_octaves") or 0.0)
    amp_default = {"attack_ms": 2, "decay_ms": 300, "sustain": 1.0, "release_ms": 120}
    fenv_default = {"attack_ms": 2, "decay_ms": 300, "sustain": 0.0, "release_ms": 120}
    amp_asked = {**amp_default, **(bp.get("amp_env") or {})}
    if float(amp_asked["attack_ms"]) < MIN_AMP_ATTACK_MS:
        skipped.append(f"amp attack {float(amp_asked['attack_ms']):g} ms: built at {MIN_AMP_ATTACK_MS:g} ms, "
                       "the fastest rise that does not click")
        amp_asked["attack_ms"] = MIN_AMP_ATTACK_MS
    amp_env = _env_params(amp_asked, amp_default, skipped, "amp")
    fenv = _env_params(bp.get("filter_env"), fenv_default, skipped, "filter") if env_oct else None
    # snappy voices (a fast filter envelope or a fast attack) move their filters at once; pads glide
    snappy = (float({**amp_default, **(bp.get("amp_env") or {})}["attack_ms"]) < SNAPPY_ATTACK_MS
              or bool(fenv) and float({**fenv_default, **(bp.get("filter_env") or {})}["decay_ms"]) < SNAPPY_FILTER_DECAY_MS)
    sv_opts["freq_change"] = "instant" if snappy else "smooth"
    penv = bp.get("pitch_env")
    penv_semis = float((penv or {}).get("semitones") or 0.0)
    penv_to = (penv or {}).get("to", "both")
    glide = float(bp.get("glide_ms") or 0.0)
    if glide and n > 1 and mode != "unison":
        skipped.append("glide on a poly patch: each voice glides from its own last note")

    spread = float(bp.get("unison_cents") or 0.0) if mode == "unison" else 0.0
    filters_first, filters_last, amp_envs, filt_envs, vcas, oscs, duty_targets = [], [], [], [], [], [], []
    per_voice = -20 * math.log10(n) if n > 1 else 0.0

    if para:
        # the shared filter: every voice's VCA into it, its envelope opened by any key
        mods.append({"id": "flt", "type": "sv_filter", "options": dict(sv_opts),
                     "params": {"frequency": {"knob": cut_knob}, "resonance": {"knob": 0.0 if ftype == "lp24" else res_knob}}})
        shared_last = "flt"
        if ftype == "lp24":
            mods.append({"id": "fltb", "type": "sv_filter", "options": dict(sv_opts),
                         "params": {"frequency": {"knob": cut_knob}, "resonance": {"knob": res_knob}}})
            conns.append([f"flt.{out_name}", "fltb.in"])
            shared_last = "fltb"
        filters_first.append("flt")
        filters_last.append(shared_last)
        if fenv:
            mods.append({"id": "fenv", "type": "adsr", "params": dict(fenv)})
            filt_envs.append("fenv")
            src = "fenv.cv_out"
            if env_oct < 0:
                mods.append({"id": "finv", "type": "cv_invert"})
                conns.append([src, "finv.cv_in"])
                src = "finv.cv_out"
            for stage in dict.fromkeys(["flt", shared_last]):
                conns.append([src, f"{stage}.frequency", _pct(env_oct / 10.0)])
            skipped.append("a filter envelope per note: the voices share one filter (paraphonic), so its envelope "
                           "starts with the first key after silence and runs on while any key is held")

    def tune(osc: dict, offset: float) -> None:
        """An oscillator's pitch offset from the played note, in knob units (0.1 an octave).
        Upward: its knob. Downward: a CV Invert's knob held at the amount (it sends -x) into
        the frequency, which takes a sum below the note (the input reaches -1)."""
        if offset >= 0:
            osc["params"]["frequency"] = {"knob": offset}
            return
        osc["params"]["frequency"] = {"knob": 0.0}
        mods.append({"id": f"{osc['id']}_dn", "type": "cv_invert", "params": {"cv_in": {"knob": -offset}}})
        conns.append([f"{osc['id']}_dn.cv_out", f"{osc['id']}.frequency"])

    def upsample(osc: dict, which: str, offset: float) -> None:
        """2x upsampling (less aliasing, more CPU) on every mono and unison oscillator, and on
        any that reaches past C6 from middle C with its transposition and pitch envelope."""
        env_up = max(penv_semis, 0.0) if penv_to in ("both", which) or (which == "osc1" and not osc2) else 0.0
        if mode in ("mono", "unison") or KEY_TRACK_NOTE + offset * 120.0 + env_up > UPSAMPLE_ABOVE_NOTE:
            osc["options"]["upsampling"] = "2x"

    for v in range(n):
        note = f"keys.note_{v}"
        if glide and (n == 1 or mode == "unison"):
            mods.append({"id": f"glide{v}", "type": "slew_limiter", "params": {"slew_rate": _k("time60", glide, skipped, "glide")}})
            conns.append([note, f"glide{v}.cv_in"])
            note = f"glide{v}.cv_out"
        detune = 0.0
        if spread and n > 1:
            detune = (v / (n - 1) - 0.5) * spread / 1200.0 / 10.0     # cents -> knob (0.1 an octave), around the note
        w1 = osc1.get("wave", "saw")
        o1 = {"id": f"osc{v}a", "type": "oscillator", "options": {"waveform": WAVES.get(w1, "sawtooth")}, "params": {}}
        if w1 == "pulse" or osc1.get("pwm"):
            o1["options"]["duty_cycle"] = "on"
            o1["params"]["duty_cycle"] = float(osc1.get("width", 0.5)) * 100
            duty_targets.append(f"osc{v}a.duty_cycle")
        use1 = l1 > 0 or ring
        if use1:
            mods.append(o1)
            tune(o1, detune)
            upsample(o1, "osc1", detune)
            oscs.append(f"osc{v}a")
            conns.append([note, f"osc{v}a.frequency"])
        elif duty_targets and duty_targets[-1] == f"osc{v}a.duty_cycle":
            duty_targets.pop()
        if osc2:
            off = float(osc2.get("semitones", 0)) / 120.0 + float(osc2.get("cents", 0)) / 12000.0 + detune
            o2 = {"id": f"osc{v}b", "type": "oscillator",
                  "options": {"waveform": WAVES.get(osc2.get("wave", "saw"), "sawtooth")}, "params": {}}
            mods.append(o2)
            tune(o2, off)
            upsample(o2, "osc2", off)
            oscs.append(f"osc{v}b")
            conns.append([note, f"osc{v}b.frequency"])
        # paraphonic: the oscillators into the voice's VCA, the VCA into the shared filter
        # (the filter's trim and the voice's share of the bus on that connection); else the
        # oscillators into the voice's own filter, its trim on their connections
        into, trim = (f"vca{v}.in", 1.0) if para else (f"flt{v}.in", res_trim)
        last = f"flt{v}"
        if not para:
            f1 = {"id": f"flt{v}", "type": "sv_filter", "options": dict(sv_opts),
                  "params": {"frequency": {"knob": cut_knob}, "resonance": {"knob": 0.0 if ftype == "lp24" else res_knob}}}
            mods.append(f1)
            filters_first.append(f"flt{v}")
            if ftype == "lp24":
                mods.append({"id": f"flt{v}b", "type": "sv_filter", "options": dict(sv_opts),
                             "params": {"frequency": {"knob": cut_knob}, "resonance": {"knob": res_knob}}})
                conns.append([f"flt{v}.{out_name}", f"flt{v}b.in"])
                last = f"flt{v}b"
            filters_last.append(last)
        if ring:
            mods.append({"id": f"ring{v}", "type": "audio_multiply"})
            # oscillators are full scale already: the +12 dB "hot signal" advice is for guitars
            conns += [[f"osc{v}a.out", f"ring{v}.in_1"], [f"osc{v}b.out", f"ring{v}.in_2"],
                      [f"ring{v}.out", into, zd._db_text(l2 / total * trim)]]
            if l1:
                conns.append([f"osc{v}a.out", into, zd._db_text(l1 / total * trim)])
        else:
            if l1:
                conns.append([f"osc{v}a.out", into, zd._db_text(l1 / total * trim)])
            if osc2 and l2:
                conns.append([f"osc{v}b.out", into, zd._db_text(l2 / total * trim)])
        if noise:
            conns.append(["noise.out", into, zd._db_text(noise / total * trim)])
        if not para:
            for stage in filters_first[-1:] + ([last] if last != f"flt{v}" else []):
                if key_track:
                    conns.append([note, f"{stage}.frequency", _pct(key_track)])
        # envelopes
        mods.append({"id": f"amp{v}", "type": "adsr", "params": dict(amp_env)})
        conns.append([f"keys.gate_{v}", f"amp{v}.gate"])
        amp_envs.append(f"amp{v}")
        mods.append({"id": f"vca{v}", "type": "vca"})
        vcas.append(f"vca{v}")
        if para:
            conns.append([f"vca{v}.out", "flt.in", zd._db_text(10 ** (per_voice / 20) * res_trim)])
            if fenv:
                conns.append([f"keys.gate_{v}", "fenv.gate"])      # any key held keeps it open
        else:
            conns.append([f"{last}.{out_name}", f"vca{v}.in"])
        if vel_amp:
            mods.append({"id": f"vel{v}", "type": "multiplier", "params": {"in_1": {"knob": 0.0}, "in_2": {"knob": 1 - vel_amp}}})
            conns += [[f"amp{v}.cv_out", f"vel{v}.in_1"], [f"keys.velocity_{v}", f"vel{v}.in_2", _pct(vel_amp)],
                      [f"vel{v}.cv_out", f"vca{v}.level"]]
        else:
            conns.append([f"amp{v}.cv_out", f"vca{v}.level"])
        if fenv and not para:
            mods.append({"id": f"fenv{v}", "type": "adsr", "params": dict(fenv)})
            conns.append([f"keys.gate_{v}", f"fenv{v}.gate"])
            filt_envs.append(f"fenv{v}")
            src = f"fenv{v}.cv_out"
            if env_oct < 0:
                mods.append({"id": f"finv{v}", "type": "cv_invert"})
                conns.append([src, f"finv{v}.cv_in"])
                src = f"finv{v}.cv_out"
            for stage in {f"flt{v}", last}:
                conns.append([src, f"{stage}.frequency", _pct(env_oct / 10.0)])
        if vel_flt:
            for stage in {f"flt{v}", last}:
                conns.append([f"keys.velocity_{v}", f"{stage}.frequency", _pct(vel_flt * 0.2)])   # full velocity: 2 octaves
        if penv and float(penv.get("semitones") or 0):
            semis = float(penv["semitones"])
            mods.append({"id": f"penv{v}", "type": "adsr",
                         "options": {"sustain_release": "off"},
                         "params": {"attack": {"knob": 0.0}, "decay": _k("time60", float(penv.get("decay_ms", 120)), skipped, "pitch envelope decay")}})
            conns.append([f"keys.gate_{v}", f"penv{v}.gate"])
            src = f"penv{v}.cv_out"
            if semis < 0:
                mods.append({"id": f"pinv{v}", "type": "cv_invert"})
                conns.append([src, f"pinv{v}.cv_in"])
                src = f"pinv{v}.cv_out"
            to = penv.get("to", "both")
            targets = [f"osc{v}a"] if to == "osc1" or not osc2 else [f"osc{v}b"] if to == "osc2" else [f"osc{v}a", f"osc{v}b"]
            for t in [t for t in targets if t in oscs]:
                conns.append([src, f"{t}.frequency", _pct(abs(semis) / 120.0)])

    # voices -> one bus: a VCA for amp LFOs, else straight on
    mods.append({"id": "bus", "type": "vca", "params": {"level": {"knob": 1.0}}})
    if para:
        conns.append([f"{filters_last[0]}.{out_name}", "bus.in"])
    else:
        for v in vcas:
            conns.append([f"{v}.out", "bus.in", f"{per_voice:.2f} dB"])
    head = "bus.out"           # where the sound is: 'module.out' while mono, a stereo module's id after
    stereo = False

    # a 30 Hz high-pass on a voice that can thump below hearing: a pitch envelope, distortion, an LFO
    # on pitch or amp. An SV Filter's high-pass (its outputs are confirmed; a Multi Filter's shape
    # order is a guess, and the wrong guess is a 30 Hz low-pass: silence). Mono, so one serves:
    # placed before the first stereo module or the distortion, as late in the chain as that allows.
    fx = bp.get("fx") or {}
    lfo_low = any(float((bp.get(k) or {}).get("depth") or 0) and (bp.get(k) or {}).get("to", "pitch") in ("pitch", "amp")
                  for k in ("lfo1", "lfo2"))
    # and a pulse that is not square (or whose width moves) through a filter that passes DC: its
    # wave is lopsided, so it carries DC ('pwm pad' read -32 dBFS of it)
    lopsided = any(o.get("wave") == "pulse" and (abs(float(o.get("width", 0.5)) - 0.5) > 1e-6 or o.get("pwm"))
                   for o in ([osc1] if l1 > 0 else []) + ([osc2] if osc2 and l2 > 0 else []))
    wants_high_pass = (bool(penv_semis and oscs) or bool(fx.get("distortion")) or lfo_low
                       or lopsided and ftype in ("lp24", "lp12"))
    high_passed = False

    def high_pass() -> None:
        nonlocal head, high_passed
        if not wants_high_pass or high_passed or stereo:
            return
        mods.append({"id": "hpf", "type": "sv_filter",
                     "options": {"lowpass_output": "off", "highpass_output": "on", "bandpass_output": "off"},
                     "params": {"frequency": f"{HIGH_PASS_HZ:g} Hz", "resonance": {"knob": 0.0}}})
        # a lopsided pulse loses its DC here and swings further on one side: 1 dB of room (the
        # output makes it back). Not before the drive, whose input level is the sound
        room = [f"{-HIGH_PASS_ROOM_DB:.2f} dB"] if lopsided and not fx.get("distortion") else []
        conns.append([_mono(head), "hpf.in", *room])
        head, high_passed = "hpf.highpass", True

    # LFOs (shared by all voices); one is added only when something takes its output
    for lname in ("lfo1", "lfo2"):
        lfo = bp.get(lname)
        if not lfo:
            continue
        depth, to = float(lfo.get("depth") or 0), lfo.get("to", "pitch")
        pwm_here = lname == "lfo1" and bool(osc1.get("pwm")) and bool(duty_targets)
        builds = False
        if depth:
            if to not in ("pitch", "cutoff", "amp", "width", "pan"):
                skipped.append(f"{lname} to {to}: not built on the ZOIA")
            elif to == "width" and not duty_targets:
                skipped.append(f"{lname} to width: osc1 is not a pulse")
            elif to == "pan" and any(m["id"] == "pan" for m in mods):
                skipped.append(f"{lname} to pan: one LFO already pans the voice")
            elif to == "pitch" and not oscs:
                skipped.append(f"{lname} to pitch: the voice has no oscillator (noise only)")
            else:
                builds = True
        if not builds and not pwm_here:
            continue
        hz = _sync_hz(lfo["sync"], bpm) if lfo.get("sync") else float(lfo.get("hz", 1.0))
        mods.append({"id": lname, "type": "lfo",
                     "options": {"waveform": LFO_SHAPES.get(lfo.get("shape", "triangle"), "triangle"), "output": "-1..1"},
                     "params": {"frequency": _k("rate40", hz, skipped, f"{lname} rate")}})
        if builds and to == "pitch":
            for o in oscs:
                conns.append([f"{lname}.cv_out", f"{o}.frequency", _pct(depth / 120.0)])
        elif builds and to == "cutoff":
            for f in set(filters_first + filters_last):
                conns.append([f"{lname}.cv_out", f"{f}.frequency", _pct(depth / 10.0)])
        elif builds and to == "amp":
            mods[-1]["options"]["output"] = "0..1"
            mods[[m["id"] for m in mods].index("bus")]["params"]["level"] = {"knob": 1.0 - depth}
            conns.append([f"{lname}.cv_out", "bus.level", _pct(depth)])
        elif builds and to == "width":
            for d in duty_targets:
                conns.append([f"{lname}.cv_out", d, _pct(depth * 0.45)])
        elif builds and to == "pan":
            high_pass()
            mods.append({"id": "pan", "type": "audio_panner"})
            conns += [[_mono(head), "pan.in"], [f"{lname}.cv_out", "pan.pan", _pct(depth * 0.5)]]
            head, stereo = "pan", True
        if pwm_here and not (builds and to == "width"):
            for d in duty_targets:
                conns.append([f"{lname}.cv_out", d, _pct(float(osc1["pwm"]) * 0.45)])

    # effects: distortion -> chorus/ensemble -> delay
    fx_mix_targets: list[tuple[str, str, float]] = []
    drive_knob = None
    if fx.get("distortion"):
        # the high-pass goes before the drive: after it, it tilts the clipped wave's flat tops
        # (measured: 'acid bass' at C2 peaked 2.8 dB higher, the same loudness), and the drive is
        # symmetric, so it adds nothing below 30 Hz for the filter to take out
        high_pass()
        if stereo:
            skipped.append("distortion after a stereo pan: left side only")
        drive_knob = zm.knob("od_gain", DRIVE_DB)
        mods.append({"id": "drive", "type": "od_distortion",
                     "params": {"input_gain": {"knob": drive_knob}, "output_gain": "-10 dB"}})
        mods.append({"id": "drive_lp", "type": "sv_filter", "options": {"lowpass_output": "on"},
                     "params": {"frequency": f"{DRIVE_LOW_PASS_HZ:g} Hz", "resonance": {"knob": 0.0}}})
        conns += [[_mono(head), "drive.in"], ["drive.out", "drive_lp.in"]]
        head, stereo = "drive_lp.lowpass", False
    if fx.get("phaser"):
        skipped.append("phaser: not in creaper's ZOIA catalogue yet (its blocks aren't confirmed)")
    cho = float(fx.get("chorus") or fx.get("ensemble") or 0.0)
    if cho:
        high_pass()
        mods.append({"id": "chorus", "type": "chorus", "options": {"channels": "stereo" if stereo else "1in->2out"},
                     "params": {"mix": min(cho, 1.0) * 0.5, "width": 0.6 if fx.get("ensemble") else 0.4}})
        if stereo:
            conns += [[f"{head}.out_l", "chorus.in_l"], [f"{head}.out_r", "chorus.in_r"]]
        else:
            conns.append([_mono(head), "chorus.in_l"])
        head, stereo = "chorus", True
        fx_mix_targets.append(("Chorus mix", "chorus.mix", min(cho, 1.0) * 0.5))
    dly = fx.get("delay")
    if dly and not delay:
        skipped.append("delay: left out to fit the CPU budget; put it in REAPER, where it follows the song's tempo "
                       "(a delay on the pedal holds one fixed time)")
        dly = None
    if dly:
        high_pass()
        ms = float(dly["ms"]) if "ms" in dly else 1000.0 / _sync_hz(dly.get("sync", "1/4"), bpm)
        if not 62.5 <= ms <= 2000.0:
            skipped.append(f"delay {ms:.0f} ms: built at {min(max(ms, 62.5), 2000.0):.0f} ms, the ZOIA's Delay w/Mod range")
        mix = float(dly.get("mix", 0.2))
        mods.append({"id": "delay", "type": "delay_w_mod",
                     "options": {"channels": "stereo" if stereo else "1in->2out"},
                     "params": {"delay_time": min(max(ms, 62.5), 2000.0), "feedback": "-9 dB", "mix": mix,
                                "mod_depth": 0.05}})
        if stereo:
            conns += [[f"{head}.out_l", "delay.in_l"], [f"{head}.out_r", "delay.in_r"]]
        else:
            conns.append([_mono(head), "delay.in_l"])
        head, stereo = "delay", True
        fx_mix_targets.append(("Delay mix", "delay.mix", mix))
    high_pass()
    mods.append({"id": "out", "type": "audio_output", "params": {"gain": f"{HEADROOM_DB - 6.0:g} dB"}})
    if stereo:
        conns += [[f"{head}.out_l", "out.in_l"], [f"{head}.out_r", "out.in_r"]]
    else:
        conns += [[_mono(head), "out.in_l"], [_mono(head), "out.in_r"]]

    # macros
    cc = first_cc

    def macro(label: str, targets: list[tuple[str, str, float, float, float]], smooth: str | None = None) -> None:
        """targets: (block ref, curve, from knob, to knob, designed knob). A range that leaves out
        the designed value widens to take it in, so the snapshot plays the design, never a
        CC held at 0 or 127 short of it. smooth: the compiler's CV Filter after the CC."""
        nonlocal cc
        if not targets:
            return
        while cc in SKIP_CCS:
            cc += 1
        if cc > 119:
            skipped.append(f"macro {label}: no CC left under 120 (start the macros lower)")
            return
        targets = [(t, c, min(a, d), max(b, d), d) for t, c, a, b, d in targets]
        lo, hi, design = targets[0][2], targets[0][3], targets[0][4]
        entry: dict[str, Any] = {"name": label, "cc": cc, "channel": midi_channel,
                                 "to": [{"target": t, "from": {"knob": a}, "to": {"knob": b}} for t, _, a, b, _ in targets]}
        if smooth:
            entry["smooth"] = smooth
        macros.append(entry)
        snapshot[cc] = round((design - lo) / (hi - lo) * 127)
        cc += 1

    smooth = SMOOTH_TIME if resonance > SMOOTH_RESONANCE else None
    # a voice of sines alone has no harmonics for the filter to shape: its Cutoff and Resonance
    # would only change the level ('sub bass': centroid 33 Hz at every Cutoff CC)
    waves = [osc1.get("wave", "saw")] * (l1 > 0) + [(osc2 or {}).get("wave", "saw")] * bool(osc2 and l2 > 0)
    # and sines with triangles, unresonant and with no filter envelope, little more: a triangle's
    # overtones sit 19 dB and more under its note ('organ': centroid 379 to 402 Hz over the whole
    # Cutoff range, the range reaching down to its top oscillator's note)
    soft = all(w in ("sine", "triangle") for w in waves) and resonance < 0.2 and not env_oct
    sines = bool(waves) and (all(w == "sine" for w in waves) or soft) and not noise and not ring
    if sines:
        skipped.append("Cutoff and Resonance macros: the voice is " + ("sines alone" if all(w == "sine" for w in waves)
                       else "sines and triangles with no resonance") + ", so the filter has next to no harmonics to "
                       "shape (it would mostly change the level)")
    else:
        # the cutoff macro: 2.5 octaves either way, its top held under CUTOFF_TOP_HZ at the phrase's root
        top = min(cut_knob + 0.25, max(cut_top, cut_knob + 0.05), 1.0)
        cut_targets = [(f"{f}.frequency", "freq", max(cut_knob - 0.25, 0.0), top, cut_knob)
                       for f in dict.fromkeys(filters_first + filters_last)]
        macro("Cutoff", cut_targets, smooth)
        # top at Q 22: past that the level climbs more than the input trim allows for
        macro("Resonance", [(f"{f}.resonance", "q1000", 0.0, max(0.45, res_knob + 0.01), res_knob)
                            for f in filters_last], smooth)
    a = amp_env["attack"]["knob"]
    # from the fastest attack that does not click; and when a filter envelope closes the filter
    # (sustain under FILTER_CLOSES), no slower than its decay: past it the amp opens on a closed
    # filter and the note only gets quieter ('acid bass' read 145 ms at an 820 ms and a 6.8 s attack)
    attack_top = 0.8
    if fenv and float(fenv["sustain"]["knob"]) < FILTER_CLOSES:
        attack_top = fenv["decay"]["knob"]
    macro("Attack", [(f"{e}.attack", "time60", zm.knob("time60", MIN_AMP_ATTACK_MS), attack_top, a) for e in amp_envs])
    r = amp_env["release"]["knob"]
    if float(amp_env["sustain"]["knob"]) > SUSTAIN_FLOOR:
        macro("Release", [(f"{e}.release", "time60", 0.2, 0.85, r) for e in amp_envs])
    else:
        # a note that dies in its decay: the decay is its length, and a key let go early ends it
        # by the release; one macro moves both (a release macro alone is heard only on notes
        # shorter than the decay: 'synth kick' read no tail at any CC)
        d = amp_env["decay"]["knob"]
        lo, hi = min(0.15, d), max(0.85, d)
        macro("Decay", [(f"{e}.decay", "time60", lo, hi, d) for e in amp_envs]
              + [(f"{e}.release", "time60", max(r - (d - lo), 0.0), min(r + (hi - d), 1.0), r) for e in amp_envs])
    if filt_envs and float(fenv["sustain"]["knob"]) < 0.95:      # a filter envelope that holds at the top has no decay
        d = fenv["decay"]["knob"]
        macro("Filter decay", [(f"{e}.decay", "time60", 0.15, 0.8, d) for e in filt_envs])
    for label, target, mix in fx_mix_targets:      # one each: a shared CC would set both to one value
        macro(label, [(target, "lin01", 0.0, 1.0, mix)])
    if drive_knob is not None:                     # last, so no other macro's CC moves for a driven voice
        macro("Drive", [("drive.input_gain", "od_gain", 0.0, 1.0, drive_knob)])

    spec = {"name": name[:16], "midi_channel": midi_channel, "modules": mods, "connections": conns, "macros": macros,
            "page_names": []}
    assumes = []
    upsampled = sum(1 for m in mods if m["type"] == "oscillator" and m["options"].get("upsampling") == "2x")
    if upsampled:
        assumes.append(f"{upsampled} oscillator{'s' if upsampled > 1 else ''} 2x upsampled: the CPU estimate counts each "
                       f"at a plain oscillator's cost; what upsampling adds is not measured on a unit")
    if snappy:
        assumes.append("filters set to change frequency 'instant' for snappy envelopes: whether that zippers at "
                       "high resonance is not yet heard on a unit")
    if para:
        assumes.append("paraphonic: the voices' VCAs sum into one filter; MIDI Notes In's gates summed into one "
                       "envelope's gate read as high while any key is held (the twin's model)")
    play, family = _play(bp, n, amp_asked)
    notes = {"kind": "subtractive", "voices": n, "paraphonic": para, "cc_snapshot": snapshot,
             "not_built": list(dict.fromkeys(skipped)),
             "decay_times": "the blueprint's decay and release are times to fall 20 dB; the ZOIA's ADSR times are "
                            "taken as the same (not yet measured on a unit)",
             "assumes": assumes, "play": play, "family": family,
             "check": _check(bp, play, family, n, amp_asked, bool(dly), bool(cho)),
             "macro_measures": _macro_measures(macros)}
    return spec, notes


def _mono(head: str) -> str:
    return head if "." in head else f"{head}.out_l"


# ----------------------------------------------------------------- play, check, macros

FAMILY_NOTE = {"bass": 36, "lead": 60, "pad": 48, "keys": 60, "fx": 48, "drums": 36}
_NOTE_TEXT = re.compile(r"\b([A-G][#b]?\d)\b")


def _library(blueprint: dict) -> tuple[str | None, dict | None]:
    """The library sound this blueprint is (sound_design.SOUNDS), if it is one."""
    from . import sound_design
    for key, entry in sound_design.SOUNDS.items():
        if entry["blueprint"] == blueprint:
            return key, entry
    return None, None


def _family(bp: dict, entry: dict | None) -> str:
    if entry:
        return entry["family"]
    if bp.get("voices", "poly") == "poly":
        return "pad" if is_pad(bp) else "keys"
    if float(_amp_asked(bp)["sustain"]) <= 0.05:
        return "drums"
    return "bass" if float((bp.get("filter") or {}).get("cutoff_hz", 2000)) < 1000 else "lead"


def _library_family(bp: dict) -> tuple[dict | None, str]:
    _, entry = _library(bp)
    return entry, _family(bp, entry)


def _register(entry: dict | None, family: str) -> int:
    """The phrase's root: the middle of the library's 'play' range, on its C (or the
    lowest note named when the range is under two octaves); else the family's."""
    found = [zd.note_number(t) for t in _NOTE_TEXT.findall((entry or {}).get("play", ""))]
    if not found:
        return FAMILY_NOTE[family]
    lo, hi = min(found), max(found)
    return lo + 12 * ((hi - lo) // 24)


def _play(bp: dict, n: int, amp: dict) -> tuple[list[list], str]:
    """(a test phrase that suits the sound, its family): two chords for a pad or keys (the
    second starts as the first is let go, on other notes, so the first's release can be
    heard under it), a line for a bass, a lead or a decaying key, one held note for a
    transition, two hits for a drum. [[note, velocity, start s, length s], ...]."""
    _, entry = _library(bp)
    family = _family(bp, entry)
    root = _register(entry, family)
    a = float(amp["attack_ms"]) / 1000.0
    r = float(amp["release_ms"]) / 1000.0
    d = float(amp["decay_ms"]) / 1000.0
    sustained = float(amp["sustain"]) > 0.05
    text = ((entry or {}).get("play") or "").lower()
    if family == "pad" or family == "keys" and "broken" not in text and ("chord" in text or not entry):
        size = n if n < 3 else max(3, min(4, n // 2))
        fenv = bp.get("filter_env") or {}
        opens = (float(fenv.get("attack_ms") or 0) + float(fenv.get("decay_ms") or 0)) / 1000.0 \
            if float((bp.get("filter") or {}).get("env_octaves") or 0) else 0.0
        hold = round(min(max(0.8, 1.5 * a + 0.6, opens), 3.0), 2)       # long enough to hear the filter settle
        first, second = (0, 4, 7, 11)[:size], (2, 5, 9, 12)[:size]
        out = [[root + i, 100, 0.0, hold] for i in first] + [[root + i, 100, hold, hold] for i in second]
        return out, family
    if family == "fx":
        fenv = bp.get("filter_env") or {}
        hold = round(max(2.0, 1.2 * max(a, float(fenv.get("attack_ms") or 0) / 1000.0) + 0.5), 2)
        return [[root, 100, 0.0, hold]], family
    if family == "drums":
        length = round(min(max(0.1, 1.5 * d + 0.05), 1.0), 2)
        gap = round(length + max(0.2, 1.25 * r + 0.05), 2)
        return [[root, 100, 0.0, length], [root, 100, gap, length]], family
    # a line: bass, lead, a decaying key
    length = round(max(0.5, 1.5 * a + 0.4) if sustained else min(max(0.3, 1.5 * d + 0.05), 2.0), 2)
    step = round(length + min(max(0.3, 1.25 * r + 0.1), 2.0), 2)
    return [[root + i, 100, round(k * step, 2), length] for k, i in enumerate((0, 7, 12, 5))], family


def _check(bp: dict, play: list[list], family: str, n: int, amp: dict, has_delay: bool, has_chorus: bool) -> dict:
    """What a render of play should measure, in zoia_judge's names, from the blueprint's own
    numbers (the envelopes as built). peak_dbfs@first is the level target; design_voice
    sets it to the one it levelled to."""
    from . import zoia_judge as zj
    a, r = float(amp["attack_ms"]), float(amp["release_ms"])
    d, s = float(amp["decay_ms"]), float(amp["sustain"])
    target = zj.TARGET_PEAK_DBFS
    check: dict[str, Any] = {
        "how": "render play (or print it) and judge it in zoia_judge's names: audition(patch, cc_snapshot, play, "
               "check=check, macro_measures=macro_measures) then judge(result, check). '@first' is the first note "
               "(a chord: its first note, read until the next chord)",
        "peak_dbfs@first": [round(target - 1.0, 1), round(target + 1.0, 1)],
        "stolen_notes": 0,
    }
    chords = len({p[2] for p in play}) < len(play) and family != "drums"
    flt = bp.get("filter") or {}
    osc1 = bp.get("osc1") or {"wave": "saw", "level": 1.0}
    # the level follows the amp envelope alone when nothing else moves it: no filter envelope, no
    # LFO on the cutoff or the level, not mostly noise (whose level the judge reads peak to peak)
    moved = (float(flt.get("env_octaves") or 0) or float(bp.get("noise") or 0) >= float(osc1.get("level", 1.0))
             or any(float((bp.get(k) or {}).get("depth") or 0) and (bp.get(k) or {}).get("to") in ("cutoff", "amp")
                    for k in ("lfo1", "lfo2")))
    if a >= 20 and not moved:
        check["attack_ms@first"] = [round(0.6 * a, 1), round(1.4 * a + 10, 1)]
    # the release, read after the first note's note-off: not when the next chord starts there, nor
    # through a delay (its echo is the tail)
    if s > SUSTAIN_FLOOR and not has_delay and not chords and not moved:
        check["tail_ms@first"] = [round(0.6 * r, 1), round(1.5 * r + 20, 1)]
    pitched = (float(osc1.get("level", 1.0)) > 0 and osc1.get("wave") != "noise" and bp.get("osc_mod") != "ring"
               and not float((bp.get("pitch_env") or {}).get("semitones") or 0)
               and float(bp.get("noise") or 0) < 0.5 * float(osc1.get("level", 1.0))
               and not any(float((bp.get(k) or {}).get("depth") or 0) and (bp.get(k) or {}).get("to", "pitch") == "pitch"
                           for k in ("lfo1", "lfo2"))
               and flt.get("type", "lp24") in ("lp24", "lp12"))
    if pitched and not chords:
        check["cents_off@first"] = [-10.0, 10.0]
    return check


# A macro's measure (zoia_judge's) and which way it goes as its CC rises.
MACRO_MEASURES = {"Cutoff": ("centroid_hz", "up"), "Resonance": ("resonance_rise_db", "up"),
                  "Attack": ("attack_ms", "up"), "Release": ("tail_ms", "up"),
                  "Decay": ("decay_to_minus_20_db_ms", "up"), "Filter decay": ("centroid_hz", "up"),
                  "Chorus mix": ("width_db", "up"), "Delay mix": ("after_off_db", "up"), "Drive": ("overtones_db", "up")}


def _macro_measures(macros: list[dict]) -> dict:
    return {m["name"]: {"measure": MACRO_MEASURES[m["name"]][0], "as_cc_rises": MACRO_MEASURES[m["name"]][1]}
            for m in macros if m["name"] in MACRO_MEASURES}


# --------------------------------------------------------------------------- the level

def _first_window(play: list) -> tuple[list[list], float, float]:
    """(the notes that sound in the first note's window, where its window ends, where
    the level render can stop)."""
    rows = sorted(([float(p[2]), p] for p in play), key=lambda x: x[0])
    first = rows[0][0]
    later = [t for t, _ in rows if t > first + 0.002]
    end = later[0] if later else None
    notes = [list(p) for t, p in rows if end is None or t < end]
    stop = max(first + float(p[3]) for p in notes) + LEVEL_AFTER_OFF_S
    if end is not None:
        stop = min(stop, end)
    return notes, (end if end is not None else stop), min(stop, first + LEVEL_MAX_S)


def _largest_chord(play: list, skip_until: float) -> list[list] | None:
    """The chord with the most notes in play after skip_until, moved to start at 0."""
    by_start: dict[float, list] = {}
    for p in play:
        if float(p[2]) >= skip_until:
            by_start.setdefault(round(float(p[2]), 4), []).append(p)
    chords = [v for v in by_start.values() if len(v) > 1]
    if not chords:
        return None
    biggest = max(chords, key=len)
    t0 = float(biggest[0][2])
    return [[p[0], p[1], float(p[2]) - t0, float(p[3])] for p in biggest]


def level(spec: dict, cc_snapshot: dict, play: list, out_id: str = "out", target: float | None = None,
          what: str = "the first note of play") -> tuple[Any, Any, dict]:
    """Compile spec, render the first note of play on the twin (only as long as its peak
    needs: to its note-off, LEVEL_MAX_S at most) and set the Audio Output's gain so it peaks
    at target (zoia_judge.TARGET_PEAK_DBFS). A chord in play is rendered too: if it would
    pass CHORD_CEILING_DBFS the target is lowered so it does not. The trim is at the output
    only, so nothing inside the patch moves. Returns (patch, report, level notes)."""
    import time
    from . import zoia_judge as zj
    from . import zoia_twin
    target = zj.TARGET_PEAK_DBFS if target is None else target
    began = time.perf_counter()
    out = next(m for m in spec["modules"] if m["id"] == out_id)
    gain = out.setdefault("params", {}).get("gain", "0 dB")
    gain_db = float(str(gain).split()[0]) if not isinstance(gain, dict) else zm.CURVES["gain120"].from_knob(gain["knob"])
    patch, report = zd.compile_patch(spec)
    notes, _, stop = _first_window(play)
    audio, _ = zoia_twin.render(patch, notes, cc_snapshot=cc_snapshot or None, seconds=stop, clip=False)
    first = zj.level_db(audio, zoia_twin.FS, notes)
    if first is None:
        raise zd.DesignError(f"{what} is silent on the twin: nothing to level")
    info: dict[str, Any] = {"target_dbfs": target, "before_dbfs": round(first, 2)}
    trim = target - first
    chord = _largest_chord(play, float(notes[0][2]) + 0.002)
    if chord:
        _, c_stop = _first_window(chord)[1:]
        # its oscillators all started in phase: the highest peak the voices can stack to
        c_audio, _ = zoia_twin.render(patch, chord, cc_snapshot=cc_snapshot or None, seconds=c_stop, clip=False,
                                      free_running=False)
        c_peak = zj.level_db(c_audio, zoia_twin.FS, chord)
        if c_peak is not None:
            ceiling = CHORD_CEILING_DBFS - CHORD_MARGIN_DB
            if c_peak + trim > ceiling:
                trim = ceiling - c_peak
                info["target_dbfs"] = round(first + trim, 2)
                info["lowered"] = (f"a {len(chord)}-note chord would peak at {c_peak + target - first:.1f} dBFS at the "
                                   f"target: the target is lowered to {first + trim:.1f} dBFS so it stays under "
                                   f"{CHORD_CEILING_DBFS:g}")
            info["chord_dbfs"] = round(c_peak + trim, 2)
    new_gain = gain_db + trim
    if new_gain > OUTPUT_GAIN_DB[1]:
        info["short_db"] = round(new_gain - OUTPUT_GAIN_DB[1], 2)
        new_gain = OUTPUT_GAIN_DB[1]
        info["target_dbfs"] = round(first + new_gain - gain_db, 2)
    new_gain = max(new_gain, OUTPUT_GAIN_DB[0])
    out["params"]["gain"] = f"{new_gain:.2f} dB"
    patch, report = zd.compile_patch(spec)
    info.update({"output_gain_db": round(new_gain, 2), "after_dbfs": round(first + new_gain - gain_db, 2),
                 "rendered_s": round(stop, 2), "level_seconds": round(time.perf_counter() - began, 2),
                 "is": "the twin's level: the pedal's is not yet measured"})
    return patch, report, info


def level_notes(spec: dict, notes: dict, check_key: str = "peak_dbfs@first", **kw) -> tuple[Any, Any]:
    """level() a builder's spec by its own notes, and write what it did into them: notes
    ['level'], the check's first-note peak line at the target (1 dB either way), a not_built
    line when the target was lowered or the output ran out of gain, and an assumes line
    that the level is the twin's. Every builder but the processor calls this last.
    Returns (patch, report)."""
    patch, report, info = level(spec, notes["cc_snapshot"], notes["play"], **kw)
    notes["level"] = info
    notes["check"][check_key] = [round(info["target_dbfs"] - 1.0, 1), round(info["target_dbfs"] + 1.0, 1)]
    if info.get("lowered"):
        notes["not_built"].append(f"the level target: {info['lowered']}")
    if info.get("short_db"):
        notes["not_built"].append(f"the level target: {info['short_db']:g} dB short with the output at "
                                  f"+{OUTPUT_GAIN_DB[1]:g} dB (the patch is quiet inside)")
    notes.setdefault("assumes", []).append(
        f"the level: the first note of play peaks at {info['target_dbfs']:g} dBFS on the twin (the Audio Output trimmed "
        f"{info['output_gain_db']:+g} dB to get there); the pedal's own level is not yet measured")
    return patch, report


def design_voice(blueprint: dict, name: str, voices: int | None = None, midi_channel: int = 1,
                 first_cc: int = FIRST_CC, bpm: float = 120.0, *, paraphonic: bool | None = None):
    """compile_patch on voice_spec, then level() it. When the CPU estimate passes
    zoia_design.CPU_WARN it gives up, in order: the delay (REAPER does it in time), the
    per-voice filters (paraphonic: not for a voice whose filter envelope articulates each
    note, nor when told paraphonic=False), then voices. paraphonic: True or False
    overrides is_pad(). Returns (patch, report, notes)."""
    mode = blueprint.get("voices", "poly")
    has_delay = bool((blueprint.get("fx") or {}).get("delay"))
    para0 = (is_pad(blueprint) if paraphonic is None else bool(paraphonic)) and mode != "mono"
    can_para = paraphonic is not False and mode != "mono" and not _snappy_filter_env(blueprint)
    if voices:
        start = int(voices)
    else:
        start = 1 if mode == "mono" else (PARAPHONIC_VOICES if para0 and mode == "poly" else
                                          UNISON_VOICES if mode == "unison" else POLY_VOICES)
    # (voices, paraphonic, delay), in the order they are tried
    tries = [(start, para0, True)]
    if has_delay:
        tries.append((start, para0, False))
    if can_para and not para0 and start > 1:
        tries.append((start, True, not has_delay or False))
    floor = start if voices else 1
    tries += [(k, para0 or can_para and start > 1, False) for k in range(start - 1, floor - 1, -1)]
    last_error = None
    for i, (n, para, keep_delay) in enumerate(tries):
        spec, notes = voice_spec(blueprint, name, n, midi_channel, first_cc, bpm, paraphonic=para, delay=keep_delay)
        try:
            patch, report = zd.compile_patch(spec)
        except zd.DesignError as e:
            last_error = e
            continue
        if report.cpu > zd.CPU_WARN and i != len(tries) - 1:
            continue
        if para and not para0:
            notes["not_built"].append("filters per voice would pass the CPU budget: the voices share one (paraphonic)")
        if n != start:
            notes["not_built"].append(f"{start} voices would pass the CPU budget: built with {n}")
        patch, report = level_notes(spec, notes)
        return patch, report, notes
    raise last_error or zd.DesignError("no voice count fits")
