"""An FM voice for the ZOIA: two sine oscillators per voice, the modulator's audio into
the carrier's FM input. Bells, tines, glass, metallic bass and interface tones: what FM
at audio rate gives that the microKORG and the subtractive voice (zoia_voice) cannot.

Per voice: a sine carrier with its FM input on, a sine modulator, a VCA on the modulator
whose level is the index (an index envelope times the Index macro times velocity, in a
Multiplier), and an amp envelope and VCA. The voices share MIDI Notes In, a bus and the
output.

The note CV goes to both oscillators at full strength, and the ratio is a fixed offset on
the modulator's frequency knob, 0.1 x log2(ratio) (0.1 for 2:1, 0.1585 for 3:1): the
ZOIA's pitch is 0.1 a knob per octave, so the ratio holds in every key. Scaling the note
with a Multiplier instead would change the ratio with the key. An offset below the note
comes from a CV Invert, as zoia_voice's tune does.

The index is in the twin's units: an FM input at full scale swings the carrier by its own
frequency (index 1). The classic FM index (beta, the peak deviation over the modulator's
frequency) is index / ratio. The pedal's index is not measured yet (probe task 2.4), so
every sound here says so in `assumes`. A connection tops out at +12 dB, so the index
does too (about 3.98).

fm_spec and design_fm keep the builder contract of zoia_voice: (spec, notes) and
(patch, report, notes), notes carrying the CC snapshot that plays the designed sound,
what was asked and not built, what the sound rests on, a test phrase and what a render
or a print of it should measure.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from . import zoia_design as zd
from . import zoia_modules as zm
from . import zoia_voice as zv
from .zoia_judge import WITHOUT_SNAPSHOT

KIND = "fm"
POLY_VOICES = 4
INDEX_MAX = 10 ** (zd.DB_MAX / 20)       # +12 dB: the most a connection gives
RATIO_RANGE = (0.125, 16.0)
DETUNE_SPAN_CENTS = 50.0                  # the Mod detune macro reaches this far either way
PLAY_VELOCITY = 100
INDEX_DECAY_TOP_MS = 3000.0               # the Index decay macro's top
CHORD_SPREAD_DB = 4.0                     # the chord's peak with free-running phases: this far under its leveled one
HOLD_MAX_S = 3.0                          # play's single notes are held up to this (zoia_judge's sweep holds as long)

FIELDS = {"ratio", "mod_cents", "index", "index_env", "amp_env", "velocity_to_index", "voices", "one_shot",
          "register", "about"}
ENV_FIELDS = {"attack_ms", "decay_ms", "sustain", "release_ms"}
DEFAULTS: dict[str, Any] = {
    "ratio": 1.0, "mod_cents": 0.0, "index": 1.0,
    "index_env": {"attack_ms": 2, "decay_ms": 600, "sustain": 0.2, "release_ms": 300},
    "amp_env": {"attack_ms": 2, "decay_ms": 1500, "sustain": 0.6, "release_ms": 300},
    "velocity_to_index": 0.0, "voices": POLY_VOICES, "one_shot": False, "register": 60,
}

# The fields, in the twin's index units (see the module docstring).
# ratio: the modulator's frequency over the carrier's; mod_cents: the modulator detuned
# from that, for slow beating; index: the peak index at velocity 100 with the snapshot;
# index_env / amp_env: attack_ms, decay_ms (the time to fall 20 dB), sustain 0..1,
# release_ms; velocity_to_index: 0..1, how much of the index velocity takes away;
# one_shot: both envelopes run attack-decay to the end on any note, whatever its length
# (sustain and release are ignored); register: the note the sound is built around (the
# test phrase plays an octave either side of it); about: what it is for.
FM_SOUNDS: dict[str, dict] = {
    "fm bell": {
        "about": "a struck bell for motifs and chimes: inharmonic 3.5:1, bright strike that darkens as it rings",
        "ratio": 3.5, "index": 3.2, "velocity_to_index": 0.5, "register": 72,
        "index_env": {"attack_ms": 1, "decay_ms": 1200, "sustain": 0.0, "release_ms": 1500},
        "amp_env": {"attack_ms": 1.5, "decay_ms": 4000, "sustain": 0.0, "release_ms": 1500}},
    "fm tine": {
        "about": "an electric piano tine: 1:1 with the modulator a few cents off, a bark on the attack that "
                 "settles to a soft, slowly beating tone",
        "ratio": 1.0, "mod_cents": 3.0, "index": 1.6, "velocity_to_index": 0.7, "register": 60,
        "index_env": {"attack_ms": 1, "decay_ms": 350, "sustain": 0.12, "release_ms": 300},
        "amp_env": {"attack_ms": 1.5, "decay_ms": 2500, "sustain": 0.0, "release_ms": 350}},
    "glass pad": {
        "about": "a glassy pad: 3:1 at a low index that swells in with the amp, the modulator detuned for shimmer",
        "ratio": 3.0, "mod_cents": 4.0, "index": 0.9, "velocity_to_index": 0.2, "register": 60,
        "index_env": {"attack_ms": 900, "decay_ms": 1500, "sustain": 0.6, "release_ms": 1500},
        "amp_env": {"attack_ms": 600, "decay_ms": 1000, "sustain": 1.0, "release_ms": 1500}},
    "metal bass": {
        "about": "a hard, metallic bass: 1:1 at a high index that snaps down to a gritty sustain",
        "ratio": 1.0, "index": 3.0, "velocity_to_index": 0.5, "register": 36, "voices": 2,
        "index_env": {"attack_ms": 1, "decay_ms": 180, "sustain": 0.4, "release_ms": 80},
        "amp_env": {"attack_ms": 1.5, "decay_ms": 600, "sustain": 0.8, "release_ms": 80}},
    "confirm tone": {
        "about": "an interface confirm: a clean 2:1 blip, bright for an instant then a pure tone",
        "ratio": 2.0, "index": 1.2, "register": 84, "one_shot": True,
        "index_env": {"attack_ms": 1, "decay_ms": 60},
        "amp_env": {"attack_ms": 2, "decay_ms": 250}},
    "alert tone": {
        "about": "an interface alert: an inharmonic 1.41:1 (an 'alien' interval) that stays harsh while it rings",
        "ratio": 1.41, "index": 2.4, "register": 79, "one_shot": True,
        "index_env": {"attack_ms": 1, "decay_ms": 500},
        "amp_env": {"attack_ms": 2, "decay_ms": 600}},
}


# ------------------------------------------------------------------------- the sound

def _sound(sound: str | dict) -> tuple[str, dict]:
    """(name, fields): a preset by name, or a dict in FM_SOUNDS' fields over the defaults."""
    if isinstance(sound, str):
        key = sound.strip().lower()
        if key not in FM_SOUNDS:
            raise zd.DesignError(f"no FM sound {sound!r}; there are {', '.join(FM_SOUNDS)}")
        name, given = key, FM_SOUNDS[key]
    elif isinstance(sound, dict):
        name, given = "fm voice", sound
    else:
        raise zd.DesignError("sound is a preset's name or a dict of FM fields")
    unknown = sorted(set(given) - FIELDS)
    if unknown:
        raise zd.DesignError(f"not FM fields: {', '.join(unknown)} (the fields: {', '.join(sorted(FIELDS))})")
    s = {**DEFAULTS, **given}
    for env in ("index_env", "amp_env"):
        e = given.get(env) or {}
        bad = sorted(set(e) - ENV_FIELDS)
        if bad:
            raise zd.DesignError(f"{env}: not envelope fields: {', '.join(bad)} (attack_ms, decay_ms, sustain, release_ms)")
        s[env] = {**DEFAULTS[env], **e}
    try:
        for k in ("ratio", "mod_cents", "index", "velocity_to_index"):
            s[k] = float(s[k])
        s["register"] = int(s["register"])
    except (TypeError, ValueError):
        raise zd.DesignError("ratio, mod_cents, index and velocity_to_index are numbers; register a MIDI note") from None
    if not RATIO_RANGE[0] <= s["ratio"] <= RATIO_RANGE[1]:
        raise zd.DesignError(f"ratio {s['ratio']:g}: {RATIO_RANGE[0]:g} to {RATIO_RANGE[1]:g}")
    if not -100 <= s["mod_cents"] <= 100:
        raise zd.DesignError(f"mod_cents {s['mod_cents']:g}: -100 to 100 (a bigger step is a different ratio)")
    if s["index"] < 0:
        raise zd.DesignError(f"index {s['index']:g}: 0 or more")
    if not 0 <= s["velocity_to_index"] <= 1:
        raise zd.DesignError(f"velocity_to_index {s['velocity_to_index']:g}: 0 to 1")
    if not 12 <= s["register"] <= 115:
        raise zd.DesignError(f"register {s['register']}: a MIDI note 12-115 (the test phrase goes an octave either way)")
    return name, s


def _vel_factor(v: float, velocity: int = PLAY_VELOCITY) -> float:
    """What the velocity input leaves of the index: 1 - v + v * velocity / 127."""
    return 1.0 - v + v * velocity / 127.0


def _env(env: dict, one_shot: bool, said: list[str], what: str) -> tuple[dict, dict]:
    """(options, params) for an ADSR."""
    p = zv._env_params(env, env, said, what)
    if one_shot:
        return {"sustain_release": "off"}, {"attack": p["attack"], "decay": p["decay"]}
    return {}, p


# ------------------------------------------------------------------- the description

def fm_spec(sound: str | dict, name: str | None = None, voices: int | None = None, midi_channel: int = 1,
            first_cc: int = zv.FIRST_CC) -> tuple[dict, dict]:
    """(description for zoia_design.compile_patch, notes). sound: a name from FM_SOUNDS
    or a dict in its fields. notes: kind, voices, cc_snapshot (send it after selecting
    the patch: it is the designed sound), not_built, assumes, play and check."""
    sound_name, s = _sound(sound)
    n = int(voices or s["voices"])
    if not 1 <= n <= 8:
        raise zd.DesignError(f"{n} voices: the ZOIA's MIDI Notes In has 1-8")
    said: list[str] = []
    mods: list[dict] = []
    conns: list[list] = []
    macros: list[dict] = []
    snapshot: dict[int, int] = {}
    one_shot = bool(s["one_shot"])

    # the index: G (the modulator VCA's connection into fm_in) times the Index macro's
    # knob times the envelope times velocity. G leaves the designed index in the middle
    # of the macro, so the macro can double it, up to the +12 dB a connection allows.
    vel = s["velocity_to_index"]
    full = s["index"] / _vel_factor(vel)              # the index at full velocity
    if full > INDEX_MAX:
        said.append(f"index {s['index']:g}{' at velocity 100' if vel else ''}: built at "
                    f"{INDEX_MAX * _vel_factor(vel):.2f}, the most a +12 dB connection gives (the twin's units); "
                    f"check centroid_over_f0 will read lower than the sound asked for")
        full = INDEX_MAX
    gain = min(max(2.0 * full, 1.0), INDEX_MAX)
    index_knob = full / gain

    keys_opts: dict[str, Any] = {"midi_channel": midi_channel, "outputs": n}
    if vel:
        keys_opts["velocity_output"] = "on"
    mods.append({"id": "keys", "type": "midi_notes_in", "options": keys_opts})

    # the ratio as an offset on the modulator's frequency knob; the Mod detune macro moves
    # that knob DETUNE_SPAN either way, so when the low end would go under 0 a shared CV
    # Invert takes the difference off (a ratio under 1 always needs it)
    span = max(DETUNE_SPAN_CENTS, abs(s["mod_cents"]) + 10.0) / 12000.0
    ratio_knob = 0.1 * math.log2(s["ratio"])
    bias = max(span - ratio_knob, 0.0)
    centre = ratio_knob + bias
    if bias:
        mods.append({"id": "ratio_dn", "type": "cv_invert", "params": {"cv_in": {"knob": bias}}})
    mod_knob = centre + s["mod_cents"] / 12000.0

    iopts, iparams = _env(s["index_env"], one_shot, said, "index")
    aopts, aparams = _env(s["amp_env"], one_shot, said, "amp")
    for v in range(n):
        note = f"keys.note_{v}"
        mods += [
            {"id": f"car{v}", "type": "oscillator", "options": {"waveform": "sine", "fm_in": "on"},
             "params": {"frequency": {"knob": 0.0}}},
            {"id": f"mod{v}", "type": "oscillator", "options": {"waveform": "sine"},
             "params": {"frequency": {"knob": mod_knob}}},
            {"id": f"ienv{v}", "type": "adsr", "options": dict(iopts), "params": dict(iparams)},
            {"id": f"ix{v}", "type": "multiplier", "options": {"inputs": "3" if vel else "2"},
             "params": {"in_1": {"knob": 0.0}, "in_2": {"knob": index_knob},
                        **({"in_3": {"knob": 1.0 - vel}} if vel else {})}},
            {"id": f"mvca{v}", "type": "vca"},
            {"id": f"amp{v}", "type": "adsr", "options": dict(aopts), "params": dict(aparams)},
            {"id": f"vca{v}", "type": "vca"},
        ]
        conns += [[note, f"car{v}.frequency"], [note, f"mod{v}.frequency"],
                  [f"keys.gate_{v}", f"ienv{v}.gate"], [f"ienv{v}.cv_out", f"ix{v}.in_1"],
                  [f"ix{v}.cv_out", f"mvca{v}.level"], [f"mod{v}.out", f"mvca{v}.in"],
                  [f"mvca{v}.out", f"car{v}.fm_in", zd._db_text(gain)],
                  [f"keys.gate_{v}", f"amp{v}.gate"], [f"amp{v}.cv_out", f"vca{v}.level"],
                  [f"car{v}.out", f"vca{v}.in"]]
        if vel:
            conns.append([f"keys.velocity_{v}", f"ix{v}.in_3", zv._pct(vel)])
        if bias:
            conns.append(["ratio_dn.cv_out", f"mod{v}.frequency"])

    # the voices sum on a bus at -20 log10(n) dB each: a full chord stays under full scale
    per_voice = -20 * math.log10(n) if n > 1 else 0.0
    mods.append({"id": "bus", "type": "vca", "params": {"level": {"knob": 1.0}}})
    conns += [[f"vca{v}.out", "bus.in", f"{per_voice:.2f} dB"] for v in range(n)]
    mods.append({"id": "out", "type": "audio_output", "params": {"gain": "0 dB"}})
    conns += [["bus.out", "out.in_l"], ["bus.out", "out.in_r"]]

    # macros: (label, [(target, from knob, to knob)], designed knob)
    cc = first_cc
    designed: dict[str, float] = {}

    def macro(label: str, targets: list[str], lo: float, hi: float, design: float) -> None:
        nonlocal cc
        while cc in zv.SKIP_CCS:
            cc += 1
        if cc > 119:
            said.append(f"macro {label}: no CC left under 120 (start the macros lower)")
            return
        lo, hi = min(lo, design), max(hi, design)          # the designed sound is always inside the range
        macros.append({"name": label, "cc": cc, "channel": midi_channel,
                       "to": [{"target": t, "from": {"knob": lo}, "to": {"knob": hi}} for t in targets]})
        snapshot[cc] = round((design - lo) / (hi - lo) * 127)
        designed[label] = lo + snapshot[cc] / 127 * (hi - lo)
        cc += 1

    macro("Index", [f"ix{v}.in_2" for v in range(n)], 0.0, 1.0, index_knob)
    # up to INDEX_DECAY_TOP_MS: past it the index barely falls while a note is held (the macro went
    # to 12 s, and its top third sounded the same)
    macro("Index decay", [f"ienv{v}.decay" for v in range(n)], 0.15, zm.knob("time60", INDEX_DECAY_TOP_MS),
          iparams["decay"]["knob"])
    macro("Mod detune", [f"mod{v}.frequency" for v in range(n)], centre - span, centre + span, mod_knob)
    macro("Attack", [f"amp{v}.attack" for v in range(n)], 0.0, 0.8, aparams["attack"]["knob"])
    if one_shot:      # an attack-decay envelope has no release: its decay is the length
        macro("Decay", [f"amp{v}.decay" for v in range(n)], 0.15, 0.85, aparams["decay"]["knob"])
    else:
        macro("Release", [f"amp{v}.release" for v in range(n)], 0.2, 0.85, aparams["release"]["knob"])

    built = {**s, "index": gain * designed.get("Index", index_knob) * _vel_factor(vel)}
    spec = {"name": str(name or sound_name.title())[:16], "midi_channel": midi_channel, "modules": mods,
            "connections": conns, "macros": macros, "page_names": []}
    play = play_phrase(s, n)
    notes = {"kind": KIND, "sound": sound_name, "voices": n, "cc_snapshot": snapshot,
             "not_built": list(dict.fromkeys(said)), "assumes": list(ASSUMES),
             "index_gain_db": round(20 * math.log10(gain), 2), "play": play, "check": check(built, n, play),
             # how long the brightness lasts, not the held note's centroid: at 1:1 the timbre the decay leaves
             # depends on the phase it leaves the pair at, and a low index barely moves the centroid at all
             "macro_measures": {"Index decay": {"measure": "bright_ms", "as_cc_rises": "up"}}}
    if s.get("about"):
        notes["about"] = s["about"]
    return spec, notes


ASSUMES = (
    "index: in the twin's units, where an FM input at full scale swings the carrier by its own frequency "
    "(index 1); the pedal's FM depth is not yet measured (probe task 2.4), so every index here may be off by "
    "a constant factor: brightness, not tuning, would differ",
    "through-zero FM: the carrier's pitch holds whatever the index (it does on the twin; not yet heard on a pedal)",
    "the oscillators run freely and are not reset at a note: the carrier-modulator phase is whatever it was, so "
    "with a whole-number ratio the colour can differ a little from one patch load to the next",
    "envelope decay and release times are times to fall 20 dB, as zoia_voice takes them (not yet measured)",
    "the Multiplier multiplies its inputs, each held to -1..1, and a CV Invert sends -x",
)


def design_fm(sound: str | dict, name: str | None = None, voices: int | None = None, midi_channel: int = 1,
              first_cc: int = zv.FIRST_CC):
    """compile_patch on fm_spec, dropping voices until the CPU estimate is under
    zoia_design.CPU_WARN, then zoia_voice.level_notes: the Audio Output's gain set so the
    first note of play peaks at zoia_judge.TARGET_PEAK_DBFS on the twin. Returns (patch,
    report, notes)."""
    _, s = _sound(sound)
    start = int(voices or s["voices"])
    last_error = None
    for n in range(start, 0, -1):
        spec, notes = fm_spec(sound, name, n, midi_channel, first_cc)
        try:
            patch, report = zd.compile_patch(spec)
        except zd.DesignError as e:
            last_error = e
            continue
        if report.cpu > zd.CPU_WARN and n > 1:
            continue
        if n != start:
            notes["not_built"].append(f"{start} voices would pass the CPU budget: built with {n} (the chord in "
                                      f"play has {n} notes and the next one steals)")
        patch, report = zv.level_notes(spec, notes)
        # the chord: under the ceiling level() keeps it from, by as much as free-running phases lower it
        chord = notes["level"].get("chord_dbfs")
        if chord is not None:
            notes["check"]["peak_dbfs@#3"] = [round(chord - CHORD_SPREAD_DB, 1), zv.CHORD_CEILING_DBFS]
        return patch, report, notes
    raise last_error or zd.DesignError("no voice count fits")


# ------------------------------------------------------------------ what it should measure

def partials(ratio: float, index: float, phase: float = 0.0, count: int | None = None) -> dict[float, float]:
    """The steady spectrum of sin(t + beta sin(ratio t + phase)), beta = index / ratio:
    {frequency over the carrier's: amplitude}. Each sideband k is J_k(beta) at 1 + k ratio;
    those below zero fold over with their sign turned, and sidebands that land on one
    frequency add by their phases (which is why the phase matters for whole-number ratios)."""
    from scipy.special import jv
    beta = index / ratio if ratio else 0.0
    k_max = count or int(beta + 12)
    acc: dict[float, complex] = {}
    for k in range(-k_max, k_max + 1):
        a = complex(jv(k, beta)) * complex(math.cos(k * phase), math.sin(k * phase))
        f = 1.0 + k * ratio
        if f < 0:
            f, a = -f, -a.conjugate()
        key = round(f, 6)
        acc[key] = acc.get(key, 0) + a
    return {f: abs(a) for f, a in sorted(acc.items()) if abs(a) > 1e-6}


CENTROID_FLOOR = 0.25        # partials under a quarter of the note are left out (a 1:1 pair's 0 Hz sideband)


def predicted_centroid(ratio: float, index: float, phase: float = 0.0) -> float:
    """The amplitude-weighted centroid of partials() over the carrier's frequency."""
    p = {f: a for f, a in partials(ratio, index, phase).items() if f >= CENTROID_FLOOR}
    total = sum(p.values())
    return sum(f * a for f, a in p.items()) / total if total else 1.0


def centroid_over_f0(x: np.ndarray, fs: float, f0: float) -> float | None:
    """The measured counterpart of predicted_centroid: the magnitude spectrum's centroid
    (Hann window, zero-padded) from a quarter of f0 to 20 kHz, over f0."""
    if len(x) < 64 or not np.any(x):
        return None
    n = 1 << max(15, int(math.ceil(math.log2(len(x) * 2))))
    mag = np.abs(np.fft.rfft((x - np.mean(x)) * np.hanning(len(x)), n))
    f = np.fft.rfftfreq(n, 1 / fs)
    band = (f >= CENTROID_FLOOR * f0) & (f <= min(20000.0, fs / 2))
    total = float(mag[band].sum())
    return float((mag[band] * f[band]).sum() / total / f0) if total else None


def _env_at(env: dict, t_ms: float, one_shot: bool) -> float:
    """An envelope's level t_ms after its gate rose, held all the while (the twin's
    shape: a straight attack, then 20 dB per decay time toward sustain)."""
    a = max(float(env["attack_ms"]), 1.33)
    if t_ms < a:
        return t_ms / a
    sus = 0.0 if one_shot else min(max(float(env["sustain"]), 0.0), 1.0)
    return sus + (1.0 - sus) * 10 ** (-(t_ms - a) / max(float(env["decay_ms"]), 1.33))


def _hz(note: int) -> float:
    return 440.0 * 2 ** ((note - 69) / 12)


def play_phrase(s: dict, n: int) -> list[list]:
    """Three single notes (an octave under the register, the register, an octave over),
    then a chord of n notes, then one more note while the chord holds, which steals.
    Each single note is followed by time for its release (or decay) to fall 20 dB."""
    r, one_shot = s["register"], s["one_shot"]
    amp = s["amp_env"]
    if one_shot:
        hold = 0.5
        tail = 1.25 * float(amp["decay_ms"]) / 1000 + 0.1
    else:
        # long enough for the index envelope to rise and fall: a macro sweep holds the first note
        # this long, and 'glass pad' (900 ms up, 1500 down) held 1.5 s showed its Index decay nothing
        ienv = s["index_env"]
        opens = (float(ienv["attack_ms"]) + float(ienv["decay_ms"])) / 1000
        hold = round(min(max(1.0, 1.5 * float(amp["attack_ms"]) / 1000 + 0.6, opens), HOLD_MAX_S), 2)
        tail = 1.25 * float(amp["release_ms"]) / 1000 + 0.1
    step = round(hold + min(max(tail, 0.6), 3.5), 2)
    out = [[r - 12, PLAY_VELOCITY, 0.0, hold], [r, PLAY_VELOCITY, step, hold], [r + 12, PLAY_VELOCITY, 2 * step, hold]]
    chord = [r + i for i in (0, 4, 7, 11, 14, 17, 21, 24)[:n]]
    at = 3 * step
    out += [[c, PLAY_VELOCITY, at, hold] for c in chord]
    out.append([r + 2, PLAY_VELOCITY, round(at + hold / 2, 3), round(hold / 2, 3)])
    return [[int(a), int(b), float(c), float(d)] for a, b, c, d in out]


def check(s: dict, n: int, play: list[list]) -> dict:
    """What a render (free-running or not) or a print of `play` should measure. s is the
    sound as built (its index the one the snapshot gives)."""
    one_shot = s["one_shot"]
    ienv, aenv = s["index_env"], s["amp_env"]
    ratio = s["ratio"] * 2 ** (s["mod_cents"] / 1200)
    hold = play[0][3]
    attack_s = max(float(ienv["attack_ms"]), float(aenv["attack_ms"])) / 1000
    early = attack_s + 0.035
    if one_shot:
        late = attack_s + min(2.0 * float(ienv["decay_ms"]), 0.6 * float(aenv["decay_ms"])) / 1000
    else:
        late = min(attack_s + 2.5 * float(ienv["decay_ms"]) / 1000, hold - 0.05)
    late = round(max(late, early + 0.06), 3)
    early = round(early, 3)
    phases = [i * math.pi / 8 for i in range(16)]

    def centroid_range(t: float) -> list[float]:
        index = s["index"] * _env_at(ienv, t * 1000, one_shot)
        values = [predicted_centroid(ratio, index, p) for p in phases]
        return [round(min(values) * 0.85, 3), round(max(values) * 1.15, 3)]

    per_voice = -20 * math.log10(n) if n > 1 else 0.0
    rise = 0.88 * max(float(aenv["attack_ms"]), 1.33)       # a straight attack passes 2 % to 90 % in 88 % of its time
    # names are zoia_judge's: '@first' the first note, '@#1' the second single note, '@#3' the chord's
    # first note (its window runs to the extra note); centroid_over_f0 gives its moments (s after the note)
    out: dict[str, Any] = {
        "how": "render play (or print it) and judge it in zoia_judge's names: audition(patch, cc_snapshot, play, "
               "check=check) then judge(result, check). '@first' is the first note, '@#1' the second, '@#3' the "
               "chord (the fourth note of play, read until the extra note); centroid_over_f0 is the centroid over "
               "the note in 50 ms around each at_s after it starts; 'without_snapshot.' is read on the render "
               "with no CCs. zoia_fm.measure reads the same names from one render and zoia_fm.within compares",
        "peak_dbfs@first": [round(per_voice - 1.5, 1), round(per_voice + 0.5, 1)],
        "peak_dbfs@#3": [round(per_voice - 0.5, 1), 0.0],
        **{f"cents_off@#{i}": [-5.0, 5.0] for i in range(3)},
        "centroid_over_f0@#1": {"at_s": [round(early, 3), round(late, 3)],
                                "range": [centroid_range(early), centroid_range(late)]},
        "attack_ms@first": [round(max(0.0, rise * 0.7 - 3.0), 1), round(rise * 1.3 + 4.0, 1)],
        f"{WITHOUT_SNAPSHOT}centroid_over_f0@#1": {"at_s": [round(early, 3)], "range": [[0.95, 1.1]]},
        "without_snapshot_is": "no CCs: the Index macro sits at 0, a plain sine at the note",
        "stolen_notes": 1,
        "steals": f"the note after the {n}-note chord takes the oldest voice: the chord's root ({_note_name(play[3][0])}) stops",
    }
    if one_shot:
        d = float(aenv["decay_ms"])
        out["decay_to_minus_20_db_ms@first"] = [round(d * 0.8, 1), round(d * 1.25 + 5, 1)]
    else:
        r = float(aenv["release_ms"])
        out["tail_ms@first"] = [round(r * 0.8, 1), round(r * 1.25 + 5, 1)]
    return out


def _note_name(number: int) -> str:
    names = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
    return f"{names[number % 12]}{number // 12 - 1}"


def measure(audio: np.ndarray, fs: float, play: list[list], check_: dict) -> dict:
    """The numbers check() names, in its names, from a render or print of play (left
    channel), so the two can be compared with within(). zoia_judge.audition reads the
    same names its own way."""
    from . import zoia_probe as zp
    x = audio[:, 0] if audio.ndim == 2 else audio
    at = lambda t: int(round(t * fs))                       # noqa: E731
    first, second = play[0], play[1]
    chord_at = play[3][2]
    n = len(play) - 4                                       # three singles, the chord, the note that steals
    out: dict[str, Any] = {}
    one = x[at(first[2]):at(second[2])]
    out["peak_dbfs@first"] = round(zp._db(np.abs(one).max()), 2)
    out["peak_dbfs@#3"] = round(zp._db(np.abs(x[at(chord_at):at(play[3 + n][2])]).max()), 2)
    for i, (note, _, start, length) in enumerate(play[:3]):
        want = _hz(note)
        hz = zp.pitch_hz(x[at(start + 0.05):at(start + length)], fs, want * 0.97, want * 1.03)
        out[f"cents_off@#{i}"] = None if hz is None else round(1200 * math.log2(hz / want), 2)
    f0 = _hz(second[0])
    out["centroid_over_f0@#1"] = [
        (lambda c: None if c is None else round(c, 3))(
            centroid_over_f0(x[at(second[2] + t - 0.025):at(second[2] + t + 0.025)], fs, f0))
        for t in check_["centroid_over_f0@#1"]["at_s"]]
    env, lag = level(one, fs, _hz(first[0]))
    top = float(env.max())
    ms = lambda samples: round(samples / fs * 1000, 2)       # noqa: E731
    first_at = lambda mask: int(np.argmax(mask)) if mask.any() else None      # noqa: E731
    a, b = first_at(env >= 0.02 * top), first_at(env >= 0.9 * top)
    out["attack_ms@first"] = None if a is None or b is None else ms(b - a)
    if "decay_to_minus_20_db_ms@first" in check_:
        i0 = first_at(env >= 0.97 * top)
        i1 = None if i0 is None else first_at(env[i0:] <= 0.1 * top)
        # the window reaches lag ahead at the top and lag behind on the way down
        out["decay_to_minus_20_db_ms@first"] = None if i1 is None else ms(i1 - 2 * lag)
    else:
        off = at(first[3])
        ref = float(env[max(off - lag, 0)])
        i1 = first_at(env[off:] <= 0.1 * ref)
        out["tail_ms@first"] = None if i1 is None else ms(i1 - lag)
    return out


def level(x: np.ndarray, fs: float, f0: float) -> tuple[np.ndarray, int]:
    """(the peak level over each stretch of 1.1 periods of f0 (at least 1 ms), centred on
    each sample; the half-window in samples, which it leads a rise and lags a fall by).
    A rectified and smoothed level dips at every zero crossing of a low note: this does not."""
    from scipy.ndimage import maximum_filter1d
    w = max(int(fs / 1000), int(1.1 * fs / f0))
    return maximum_filter1d(np.abs(x), size=w, mode="constant"), w // 2


def within(measured: dict, check_: dict) -> list[str]:
    """Each measured number outside its range in check, as a line (empty: all inside). A
    check with places ({"at_s": [...], "range": [...]}) is held per place."""
    bad = []

    def one(name: str, value: Any, rng: Any) -> None:
        if isinstance(rng, list) and len(rng) == 2 and all(isinstance(v, (int, float)) for v in rng):
            if value is None or not rng[0] <= value <= rng[1]:
                bad.append(f"{name}: {value} (want {rng[0]} to {rng[1]})")
    for key, value in measured.items():
        rng = check_.get(key)
        if isinstance(value, list) and isinstance(rng, dict) and isinstance(rng.get("range"), list):
            for t, v, r in zip(rng.get("at_s", []), value, rng["range"]):
                one(f"{key} at {t} s", v, r)
        else:
            one(key, value, rng)
    return bad
