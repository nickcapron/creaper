"""A synth voice for the ZOIA from a sound-design blueprint (sound_design.py: the same
blueprints creaper uses on the microKORG and plugin synths), as a zoia_design
description. Each voice is MIDI note -> oscillators -> filter -> VCA with its own
envelopes; the voices sum into one effects chain and the outputs.

The ZOIA's pitch scale makes the translation exact where it matters: a knob or CV moves
pitch 0.1 an octave, so a filter envelope of 2.5 octaves is a connection at 25 %, full
key tracking is the note CV at 100 %, a pitch LFO of 0.3 semitones is 0.25 %.

Every voice gets MIDI CC macros (cutoff, resonance, attack, release, filter decay, effect
mix): after one card trip creaper shapes the sound by CC alone. The macro knobs sit at
the bottom of their range until a CC arrives, so the designed sound is the CC snapshot
the result lists: send those CCs after selecting the patch (Program Change), every time.
"""

from __future__ import annotations

import math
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
SKIP_CCS = {0, 32, 64, 60, 61, 62, 63}      # bank select, sustain pedal, the ZOIA's own (60-63)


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


def voice_spec(blueprint: dict, name: str, voices: int | None = None, midi_channel: int = 1,
               first_cc: int = FIRST_CC, bpm: float = 120.0) -> tuple[dict, dict]:
    """(description for zoia_design.compile_patch, notes): notes holds the CC snapshot
    that plays the designed sound, and what the ZOIA couldn't do from the blueprint."""
    from . import sound_design
    unknown = sound_design.unknown_fields(blueprint)
    if unknown:
        raise zd.DesignError(f"not blueprint fields: {', '.join(unknown)}")
    bp = blueprint
    mode = bp.get("voices", "poly")
    n = 1 if mode == "mono" else int(voices or (UNISON_VOICES if mode == "unison" else POLY_VOICES))
    if not 1 <= n <= 8:
        raise zd.DesignError(f"{n} voices: the ZOIA's MIDI Notes In has 1-8")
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
    if bp.get("osc_mod") == "sync":
        skipped.append("oscillator sync: the ZOIA's oscillators have no hard sync; osc2 plays unsynced "
                       "(a pitch envelope on it gives some of the sweep)")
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
    cut_knob = _knob("freq", cutoff, skipped, "cutoff") - key_track * (KEY_TRACK_NOTE - 21) / 120.0
    if vel_flt:
        cut_knob -= vel_flt * 0.2 * 0.8      # the designed cutoff at a typical velocity (100), not at 0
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
    # the output makes it back up, so the patch's level is unchanged and nothing between modules goes over
    res_trim *= 10 ** (-HEADROOM_DB / 20)
    env_oct = float(flt.get("env_octaves") or 0.0)
    amp_env = _env_params(bp.get("amp_env"), {"attack_ms": 2, "decay_ms": 300, "sustain": 1.0, "release_ms": 120},
                          skipped, "amp")
    fenv = _env_params(bp.get("filter_env"), {"attack_ms": 2, "decay_ms": 300, "sustain": 0.0, "release_ms": 120},
                       skipped, "filter") if env_oct else None
    penv = bp.get("pitch_env")
    glide = float(bp.get("glide_ms") or 0.0)
    if glide and n > 1 and mode != "unison":
        skipped.append("glide on a poly patch: each voice glides from its own last note")

    spread = float(bp.get("unison_cents") or 0.0) if mode == "unison" else 0.0
    filters_first, filters_last, amp_envs, filt_envs, vcas, oscs, duty_targets = [], [], [], [], [], [], []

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
            oscs.append(f"osc{v}b")
            conns.append([note, f"osc{v}b.frequency"])
        f1 = {"id": f"flt{v}", "type": "sv_filter", "options": dict(sv_opts),
              "params": {"frequency": {"knob": cut_knob}, "resonance": {"knob": 0.0 if ftype == "lp24" else res_knob}}}
        mods.append(f1)
        filters_first.append(f"flt{v}")
        last = f"flt{v}"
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
                      [f"ring{v}.out", f"flt{v}.in", zd._db_text(l2 / total * res_trim)]]
            if l1:
                conns.append([f"osc{v}a.out", f"flt{v}.in", zd._db_text(l1 / total * res_trim)])
        else:
            if l1:
                conns.append([f"osc{v}a.out", f"flt{v}.in", zd._db_text(l1 / total * res_trim)])
            if osc2 and l2:
                conns.append([f"osc{v}b.out", f"flt{v}.in", zd._db_text(l2 / total * res_trim)])
        if noise:
            conns.append(["noise.out", f"flt{v}.in", zd._db_text(noise / total * res_trim)])
        for stage in filters_first[-1:] + ([last] if last != f"flt{v}" else []):
            if key_track:
                conns.append([note, f"{stage}.frequency", _pct(key_track)])
        # envelopes
        mods.append({"id": f"amp{v}", "type": "adsr", "params": dict(amp_env)})
        conns.append([f"keys.gate_{v}", f"amp{v}.gate"])
        amp_envs.append(f"amp{v}")
        mods.append({"id": f"vca{v}", "type": "vca"})
        vcas.append(f"vca{v}")
        conns.append([f"{last}.{out_name}", f"vca{v}.in"])
        if vel_amp:
            mods.append({"id": f"vel{v}", "type": "multiplier", "params": {"in_1": {"knob": 0.0}, "in_2": {"knob": 1 - vel_amp}}})
            conns += [[f"amp{v}.cv_out", f"vel{v}.in_1"], [f"keys.velocity_{v}", f"vel{v}.in_2", _pct(vel_amp)],
                      [f"vel{v}.cv_out", f"vca{v}.level"]]
        else:
            conns.append([f"amp{v}.cv_out", f"vca{v}.level"])
        if fenv:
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
    per_voice = -20 * math.log10(n) if n > 1 else 0.0
    chain: list[str] = []          # (module.out) heads, mono until a stereo effect
    mods.append({"id": "bus", "type": "vca", "params": {"level": {"knob": 1.0}}})
    for v in vcas:
        conns.append([f"{v}.out", "bus.in", f"{per_voice:.2f} dB"])
    head = "bus.out"
    stereo = False

    # LFOs (shared by all voices)
    for lname in ("lfo1", "lfo2"):
        lfo = bp.get(lname)
        if not lfo or not float(lfo.get("depth") or 0) and not (lname == "lfo1" and osc1.get("pwm")):
            continue
        hz = _sync_hz(lfo["sync"], bpm) if lfo.get("sync") else float(lfo.get("hz", 1.0))
        depth, to = float(lfo.get("depth") or 0), lfo.get("to", "pitch")
        pwm_here = lname == "lfo1" and bool(osc1.get("pwm")) and bool(duty_targets)
        if to not in ("pitch", "cutoff", "amp", "width", "pan"):
            skipped.append(f"{lname} to {to}: not built on the ZOIA")
            if not pwm_here:
                continue
        elif to == "width" and not duty_targets:
            skipped.append(f"{lname} to width: osc1 is not a pulse")
            continue
        elif to == "pan" and any(m["id"] == "pan" for m in mods):
            skipped.append(f"{lname} to pan: one LFO already pans the voice")
            if not pwm_here:
                continue
        mods.append({"id": lname, "type": "lfo",
                     "options": {"waveform": LFO_SHAPES.get(lfo.get("shape", "triangle"), "triangle"), "output": "-1..1"},
                     "params": {"frequency": _k("rate40", hz, skipped, f"{lname} rate")}})
        if to == "pitch":
            for o in oscs:
                conns.append([f"{lname}.cv_out", f"{o}.frequency", _pct(depth / 120.0)])
        elif to == "cutoff":
            for f in set(filters_first + filters_last):
                conns.append([f"{lname}.cv_out", f"{f}.frequency", _pct(depth / 10.0)])
        elif to == "amp":
            mods[-1]["options"]["output"] = "0..1"
            mods[[m["id"] for m in mods].index("bus")]["params"]["level"] = {"knob": 1.0 - depth}
            conns.append([f"{lname}.cv_out", "bus.level", _pct(depth)])
        elif to == "width":
            for d in duty_targets:
                conns.append([f"{lname}.cv_out", d, _pct(depth * 0.45)])
        elif to == "pan" and not any(m["id"] == "pan" for m in mods):
            mods.append({"id": "pan", "type": "audio_panner"})
            conns += [[head, "pan.in"], [f"{lname}.cv_out", "pan.pan", _pct(depth * 0.5)]]
            head, stereo = "pan", True
        if lname == "lfo1" and osc1.get("pwm") and to != "width":
            for d in duty_targets:
                conns.append([f"{lname}.cv_out", d, _pct(float(osc1["pwm"]) * 0.45)])

    # effects: distortion -> chorus/ensemble -> delay
    fx = bp.get("fx") or {}
    fx_mix_targets: list[tuple[str, str, float]] = []
    if fx.get("distortion"):
        if stereo:
            skipped.append("distortion after a stereo pan: left side only")
        mods.append({"id": "drive", "type": "od_distortion", "params": {"input_gain": 14.0, "output_gain": "-10 dB"}})
        conns.append([_mono(head), "drive.in"])
        head, stereo = "drive.out", False
    if fx.get("phaser"):
        skipped.append("phaser: not in creaper's ZOIA catalogue yet (its blocks aren't confirmed)")
    cho = float(fx.get("chorus") or fx.get("ensemble") or 0.0)
    if cho:
        mods.append({"id": "chorus", "type": "chorus", "options": {"channels": "stereo" if stereo else "1in->2out"},
                     "params": {"mix": min(cho, 1.0) * 0.5, "width": 0.6 if fx.get("ensemble") else 0.4}})
        if stereo:
            conns += [[f"{head}.out_l", "chorus.in_l"], [f"{head}.out_r", "chorus.in_r"]]
        else:
            conns.append([_mono(head), "chorus.in_l"])
        head, stereo = "chorus", True
        fx_mix_targets.append(("Chorus mix", "chorus.mix", min(cho, 1.0) * 0.5))
    dly = fx.get("delay")
    if dly:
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
    mods.append({"id": "out", "type": "audio_output", "params": {"gain": f"{HEADROOM_DB - 6.0:g} dB"}})
    if stereo:
        conns += [[f"{head}.out_l", "out.in_l"], [f"{head}.out_r", "out.in_r"]]
    else:
        conns += [[_mono(head), "out.in_l"], [_mono(head), "out.in_r"]]

    # macros
    cc = first_cc

    def macro(label: str, targets: list[tuple[str, str, float, float, float]]) -> None:
        """targets: (block ref, curve, from knob, to knob, designed knob)."""
        nonlocal cc
        if not targets:
            return
        while cc in SKIP_CCS:
            cc += 1
        if cc > 119:
            skipped.append(f"macro {label}: no CC left under 120 (start the macros lower)")
            return
        lo, hi, design = targets[0][2], targets[0][3], targets[0][4]
        macros.append({"name": label, "cc": cc, "channel": midi_channel,
                       "to": [{"target": t, "from": {"knob": a}, "to": {"knob": b}} for t, _, a, b, _ in targets]})
        snapshot[cc] = round(min(max((design - lo) / (hi - lo), 0.0), 1.0) * 127)
        cc += 1

    cut_targets = [(f"{f}.frequency", "freq", max(cut_knob - 0.25, 0.0), min(cut_knob + 0.25, 1.0), cut_knob)
                   for f in dict.fromkeys(filters_first + filters_last)]
    macro("Cutoff", cut_targets)
    # top at Q 22: past that the level climbs more than the input trim allows for
    macro("Resonance", [(f"{f}.resonance", "q1000", 0.0, max(0.45, res_knob + 0.01), res_knob) for f in filters_last])
    a = amp_env["attack"]["knob"]
    macro("Attack", [(f"{e}.attack", "time60", 0.0, 0.8, a) for e in amp_envs])
    r = amp_env["release"]["knob"]
    macro("Release", [(f"{e}.release", "time60", 0.2, 0.85, r) for e in amp_envs])
    if filt_envs:
        d = fenv["decay"]["knob"]
        macro("Filter decay", [(f"{e}.decay", "time60", 0.15, 0.8, d) for e in filt_envs])
    for label, target, mix in fx_mix_targets:      # one each: a shared CC would set both to one value
        macro(label, [(target, "lin01", 0.0, 1.0, mix)])

    spec = {"name": name[:16], "midi_channel": midi_channel, "modules": mods, "connections": conns, "macros": macros,
            "page_names": []}
    notes = {"voices": n, "cc_snapshot": snapshot, "not_built": list(dict.fromkeys(skipped)),
             "decay_times": "the blueprint's decay and release are times to fall 20 dB; the ZOIA's ADSR times are "
                            "taken as the same (not yet measured on a unit)"}
    return spec, notes


def _mono(head: str) -> str:
    return head if "." in head else f"{head}.out_l"


def design_voice(blueprint: dict, name: str, voices: int | None = None, midi_channel: int = 1,
                 first_cc: int = FIRST_CC, bpm: float = 120.0):
    """compile_patch on voice_spec, dropping voices until the CPU estimate fits.
    Returns (patch, report, notes)."""
    tries = [voices] if voices else None
    mode = blueprint.get("voices", "poly")
    if tries is None:
        start = 1 if mode == "mono" else (UNISON_VOICES if mode == "unison" else POLY_VOICES)
        tries = list(range(start, 0, -1))
    last_error = None
    for n in tries:
        spec, notes = voice_spec(blueprint, name, n, midi_channel, first_cc, bpm)
        try:
            patch, report = zd.compile_patch(spec)
        except zd.DesignError as e:
            last_error = e
            continue
        if report.cpu > zd.CPU_WARN and n != tries[-1]:
            continue
        if n != tries[0]:
            notes["not_built"].append(f"{tries[0]} voices would pass the CPU budget: built with {n}")
        return patch, report, notes
    raise last_error or zd.DesignError("no voice count fits")
