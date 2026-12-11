"""The judge: whether a ZOIA sound came out as designed, in numbers.

creaper cannot hear, so this is where a render or a print is measured and held against
what its builder said it should measure. Everything here works on audio arrays
((samples,) or (samples, channels), floats at full scale 1.0), so a twin render
(zoia_twin) and a recording of the pedal go through the same code: the twin now, the
pedal's print after a card session.

- measure(audio, fs, play): per note of the test phrase its peak, cents off, attack,
  time to -20 dB, tail after note-off and centroid; for the whole take the silence
  before the first note, hum, DC, clicks at note on and off, and the share of energy off
  the harmonics at the highest note.
- audition(patch, cc_snapshot, play, macros): renders on the twin and measures; adds the
  twin's over_full_scale, the snapshot proof (the phrase with and without the snapshot
  must differ) and a sweep of each macro from CC 0 to 127 under a held note.
- judge(measured, check): one plain line per miss against a builder's notes["check"].
- compare(a, b, fs): two takes of the same phrase, as differences (level over time,
  centroid over time, partial levels): a coded twin against the ZOIA twin now, the twin
  against the print later. The difference is the translation error.
- judge_bed(audio, fs): the sound review's checks for a long ambient bed.
- level_db(audio, fs, play): the one number every patch type is levelled by, and
  TARGET_PEAK_DBFS.

The checks are the sound review's list (notes/fable-zoia-sound-review-2026-12-09.md,
4.2). The play phrase is a builder's notes["play"]: [[note, velocity, start s, length
s], ...], the note a MIDI number or a name ('C4' = 60).
"""

from __future__ import annotations

import math
import re
from typing import Any, Iterable

import numpy as np
from scipy import signal
from scipy.ndimage import maximum_filter1d, median_filter

from . import analysis
from . import zoia_probe as zp

TARGET_PEAK_DBFS = -12.0         # every patch type's first note of `play` peaks here (task 3.2 levels by it)

LEAD_S = 0.002                   # a note's window opens this early: the twin puts a note on the nearest 64-sample block
MIN_BODY_S = 0.02                # the attack skipped before a note's pitch is read
ATTACK_SETTLE_S = 0.05          # an attack has ended when the level rises less than 0.5 dB over this long
PITCH_SPREAD_CENTS = 35.0        # a note's pitch is the power-weighted centre of what lies this close to its strongest tone
MIN_PITCH_PERIODS = 5            # under this many periods of steady note, cents_off is not read (it would be off by cents)
CLICK_DB = 12.0                  # a note on or off whose edge is this much sharper than the sound around it
CLICK_WINDOW_S = (0.0015, 0.003)  # the edge: from 1.5 ms before the event to 3 ms after
CLICK_REFERENCE_S = 0.010        # the sound it is held against: the 10 ms after (note on) or before (note off)
AUDIBLE_DIFF = 1e-4              # a sample-to-sample step under this (-80 dBFS) is no click at all
HUM_HZ = (50.0, 60.0, 100.0, 120.0, 150.0, 180.0)
MIN_SILENCE_S = 0.01             # less silence than this before the first note: nothing to measure
MIN_HUM_SILENCE_S = 0.25
OFF_HARMONIC_CENTS = 15.0        # a partial this close to a harmonic counts as on it (unison detune)
OFF_HARMONIC_PERIODS = 18        # the highest note needs this many periods for its off-harmonic share
SWEEP_CCS = (0, 32, 64, 96, 127)
SWEEP_HOLD_S = 1.0
SWEEP_TAIL_S = 1.5
SNAPSHOT_DIFFERS_DB = -40.0      # with and without the snapshot, the difference must be louder than this

# The checks every voice is held to (sound review 4.2, "for any voice"), under a
# builder's own: a builder's check of the same name wins. Skipped when there is nothing
# to measure (no silence before the first note, say).
ANY_VOICE_CHECK: dict[str, Any] = {
    "silence_before_dbfs": "under -70",
    "hum_dbfs": "under -70",
    "dc_dbfs": "under -40",
    "click_count": "none",
}

# The bed checks (sound review 4.2, "Bed").
BED_WINDOW_S = 10.0
BED_ALIKE_DB = 1.0               # two windows whose band levels over time differ by less than this are alike
WHISTLE_HZ = 2000.0
WHISTLE_S = 2.0
WHISTLE_DB = 15.0                # a narrow peak this far above the spectrum around it
BED_CHECK: dict[str, Any] = {
    "level_trend_db_per_min": "within 3",
    "alike_windows": "none",
    "correlation": "0.1-0.6",
    "mono_loss_db": "under 3",
    "whistles": "none",
}

# Names a check may use for the measures, in the forms blueprints write them. A
# "_s" name is the same measure in seconds.
ALIASES = {
    "attack": "attack_ms", "decay_ms": "decay_to_minus_20_db_ms", "to_-20db_ms": "decay_to_minus_20_db_ms",
    "decay_to_-20_db_ms": "decay_to_minus_20_db_ms", "release_ms": "tail_ms", "tail_after_off_ms": "tail_ms",
    "centroid": "centroid_hz", "cents": "cents_off", "peak_db": "peak_dbfs", "peak": "peak_dbfs",
    "clicks": "click_count", "silence_before_db": "silence_before_dbfs", "off_harmonic_share_db": "off_harmonic_db",
}
SECONDS = {"attack_s": "attack_ms", "decay_s": "decay_to_minus_20_db_ms", "release_s": "tail_ms", "tail_s": "tail_ms"}

NOTE_MEASURES = ("peak_dbfs", "cents_off", "pitch_hz", "attack_ms", "decay_to_minus_20_db_ms", "tail_ms", "centroid_hz")
TAKE_MEASURES = ("take_peak_dbfs", "first_note_peak_dbfs", "silence_before_dbfs", "hum_dbfs", "dc_dbfs",
                 "click_count", "off_harmonic_db")
MEASURE_NAMES = NOTE_MEASURES + TAKE_MEASURES      # what judge() can hold a check against

# Which measure a macro owns, by a word in its name (first match wins), and what it
# should do as the CC rises. A macro named nothing here is read by the measure it
# moved most.
MACRO_MEASURES = (
    ("filter decay", "centroid_hz"), ("index decay", "centroid_hz"), ("cutoff", "centroid_hz"),
    ("bright", "centroid_hz"), ("hardness", "centroid_hz"), ("index", "centroid_hz"), ("tone", "centroid_hz"),
    ("resonance", "resonance_db"), ("attack", "attack_ms"), ("release", "tail_ms"),
    ("damping", "decay_to_minus_20_db_ms"), ("decay", "decay_to_minus_20_db_ms"),
    ("mix", "after_off_db"), ("reverb", "after_off_db"), ("delay", "after_off_db"), ("dissolve", "after_off_db"),
)
_HELD_MEASURES = ("peak_dbfs", "centroid_hz", "attack_ms", "decay_to_minus_20_db_ms", "tail_ms", "after_off_db",
                  "resonance_db")

NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


# ----------------------------------------------------------------------------- helpers

def _db(x: float) -> float | None:
    x = float(x)
    return round(20 * math.log10(x), 2) if x > 0 else None


def _frames(audio: Any) -> np.ndarray:
    """(samples, channels) floats."""
    a = np.asarray(audio, dtype=float)
    if a.ndim == 1:
        return a[:, None]
    if a.ndim != 2:
        raise ValueError(f"audio of shape {a.shape}: give (samples,) or (samples, channels)")
    return a if a.shape[0] >= a.shape[1] else a.T


def _mono(audio: Any) -> np.ndarray:
    return _frames(audio).mean(axis=1)


def note_name(n: int) -> str:
    return f"{NOTE_NAMES[n % 12]}{n // 12 - 1}"


def note_hz(n: float) -> float:
    return 440.0 * 2 ** ((n - 69) / 12)


def _note_number(note: Any) -> int:
    if isinstance(note, str):
        from . import zoia_design
        return zoia_design.note_number(note)
    return int(note)


def _rows(play: Iterable) -> list[dict]:
    """The phrase as dicts, in time order: note (MIDI number), velocity, start, length."""
    rows = []
    for i, n in enumerate(play or ()):
        if isinstance(n, dict):
            note, vel, start, length = n["note"], n.get("velocity", 100), n["start"], n["length"]
        else:
            note, vel, start, length = n[:4]
        rows.append({"index": i, "note": _note_number(note), "velocity": int(vel), "start": float(start),
                     "length": float(length)})
    if not rows:
        raise ValueError("play is empty: give [[note, velocity, start s, length s], ...]")
    return sorted(rows, key=lambda r: (r["start"], r["index"]))


def _peak_env(mono: np.ndarray, fs: float, lowest_hz: float) -> np.ndarray:
    """The level as the largest |sample| within one period of the lowest note: no ripple
    on a steady tone, and the same delay at both ends of a rise or a fall."""
    size = int(min(max(fs / max(lowest_hz, 20.0), fs * 0.001), fs * 0.05)) | 1
    return maximum_filter1d(np.abs(mono), size=size, mode="constant")


def _first(mask: np.ndarray) -> int | None:
    return int(np.argmax(mask)) if mask.any() else None


def _ms(samples: float, fs: float) -> float:
    return round(samples / fs * 1000, 1)


def _centroid(x: np.ndarray, fs: float) -> float | None:
    if len(x) < 256:
        return None
    found = analysis.spectrum(x, fs).get("spectral_centroid_hz")
    return float(found) if found else None


# ----------------------------------------------------------------------------- measure

def measure(audio: Any, fs: float, notes: Iterable, offset_s: float = 0.0) -> dict:
    """The numbers a listener would notice, per note of the phrase and for the whole take.

    notes: the phrase that was played (a builder's notes["play"]).
    offset_s: how late the take is against the phrase (a print's latency): every note is
    read that much later.

    Per note (in time order): peak_dbfs; pitch_hz and cents_off (the strongest tone near
    the played note after the attack, taken at the power-weighted centre of what lies
    within PITCH_SPREAD_CENTS of it, so a detuned stack reads at its middle; None on a
    note with fewer than MIN_PITCH_PERIODS periods of steady sound); attack_ms (the
    10-90 % rise to the attack's peak, as a straight ramp from silence would take it);
    decay_to_minus_20_db_ms (from the attack's peak, release included; None when it
    holds above that until the next note); tail_ms (from note-off to 20 dB under the
    level at note-off, the blueprints' release; None when the note had died before
    note-off or the next note came first); centroid_hz (power-weighted, while the note
    is held). A note's window runs to the next note's start, so a chord is read as one
    sound.

    For the take: take_peak_dbfs, first_note_peak_dbfs, silence_before_dbfs (RMS before
    the first note), hum_dbfs (the strongest of 50/60 Hz and their harmonics in that
    silence), dc_dbfs, clicks (each note on or off whose edge is CLICK_DB sharper than
    the sound around it) and off_harmonic_db (at the highest note, the share of energy
    not on a harmonic: aliasing, noise, inharmonic partials).
    """
    frames = _frames(audio)
    mono = frames.mean(axis=1)
    total = len(mono)
    rows = _rows(notes)
    for r in rows:
        r["start"] += offset_s
    env = _peak_env(mono, fs, note_hz(min(r["note"] for r in rows)))
    starts = sorted({round(r["start"], 3) for r in rows})

    def at(t: float) -> int:
        return int(min(max(round(t * fs), 0), total))

    per_note: list[dict] = []
    for r in rows:
        later = [s for s in starts if s > r["start"] + LEAD_S]
        a, b = at(r["start"] - LEAD_S), at(later[0] - LEAD_S) if later else total
        off = at(r["start"] + r["length"])
        out: dict[str, Any] = {"note": r["note"], "name": note_name(r["note"]), "start_s": round(r["start"], 4),
                               "length_s": r["length"], "velocity": r["velocity"]}
        per_note.append(out)
        if b - a < 16:
            out.update({k: None for k in NOTE_MEASURES})
            continue
        out["peak_dbfs"] = _db(np.abs(frames[a:b]).max())
        e = env[a:b]
        p = _first_peak(e, fs)
        top = float(e[p])
        if top < 1e-5:
            out.update({k: None for k in NOTE_MEASURES if k != "peak_dbfs"})
            continue
        t10, t90 = _first(e[:p + 1] >= 0.1 * top), _first(e[:p + 1] >= 0.9 * top)
        out["attack_ms"] = _ms((t90 - t10) / 0.8, fs) if t10 is not None and t90 is not None else None
        fell = _first(e[p:] < 0.1 * top)
        out["decay_to_minus_20_db_ms"] = _ms(fell, fs) if fell is not None else None
        out["tail_ms"] = None
        if a < off < b:
            level = float(env[off])
            if level >= 0.01 * top:
                gone = _first(env[off:b] < 0.1 * level)
                out["tail_ms"] = _ms(gone, fs) if gone is not None else None
        sounding_end = min(off, b)
        out["centroid_hz"] = _round(_centroid(mono[a:sounding_end], fs), 0)
        f, cents = _pitch(mono, env, fs, r, rows, a, sounding_end, top)
        out["pitch_hz"], out["cents_off"] = _round(f, 2), _round(cents, 1)

    first_a = at(rows[0]["start"] - LEAD_S)
    take: dict[str, Any] = {"take_peak_dbfs": _db(np.abs(frames).max()) if total else None,
                            "first_note_peak_dbfs": per_note[0].get("peak_dbfs")}
    take.update(_silence(frames, fs, first_a))
    take["dc_dbfs"] = _dc(frames, fs)
    clicks = _clicks(frames, fs, rows, at)
    take["click_count"] = len(clicks)
    take["clicks"] = clicks
    top_row = max(rows, key=lambda r: (r["note"], -r["start"]))
    top_note = next(n for n, r in zip(per_note, rows) if r is top_row)
    take["off_harmonic_db"] = _off_harmonic(mono, env, fs, top_row, top_note, rows, at)
    take["off_harmonic_note"] = top_note["name"]
    return {"fs": fs, "notes": per_note, **take}


def _round(x: float | None, places: int) -> float | None:
    if x is None:
        return None
    return round(float(x), places) if places else float(round(float(x)))


def _first_peak(e: np.ndarray, fs: float) -> int:
    """Where a note's attack ends: the first moment its level stops rising (by less than
    0.5 dB over the next ATTACK_SETTLE_S). Not the loudest moment of the window, which an
    echo or a slow swell can set long after the attack."""
    n = len(e)
    if not n or float(e.max()) <= 0:
        return 0
    rising = np.maximum.accumulate(e)
    ahead = rising[np.minimum(np.arange(n) + int(ATTACK_SETTLE_S * fs), n - 1)]
    settled = _first((rising >= 0.1 * float(e.max())) & (ahead < rising * 10 ** (0.5 / 20)))
    end = n if settled is None else min(settled + int(ATTACK_SETTLE_S * fs) + 1, n)
    return int(np.argmax(e[:end]))


def _body(env: np.ndarray, fs: float, a: int, end: int, top: float) -> tuple[int, int]:
    """The steady part of a note for its pitch: past the attack (a quarter of the note,
    at least MIN_BODY_S), up to a second, and only while the note is within 40 dB of its
    peak."""
    start = a + max(int(MIN_BODY_S * fs), (end - a) // 4)
    stop = min(end, start + int(fs))
    if stop <= start:
        return start, start
    quiet = _first(env[start:stop] < 0.01 * top)
    return start, (start + quiet) if quiet is not None else stop


def _pitch(mono: np.ndarray, env: np.ndarray, fs: float, row: dict, rows: list[dict], a: int, end: int,
           top: float) -> tuple[float | None, float | None]:
    """The strongest tone within half the distance to the nearest other note sounding
    with it (up to half an octave), and its cents off the played note."""
    s, e = _body(env, fs, a, end, top)
    if e - s < max(256, MIN_PITCH_PERIODS * fs / note_hz(row["note"])):
        return None, None
    t0, t1 = s / fs, e / fs
    others = [abs(r["note"] - row["note"]) for r in rows
              if r is not row and r["start"] < t1 and r["start"] + r["length"] > t0 and r["note"] != row["note"]]
    half = min([6.0] + [d / 2 for d in others])
    half = max(half, 0.5)
    want = note_hz(row["note"])
    x = mono[s:e]
    f = zp.pitch_hz(x, fs, want * 2 ** (-half / 12), want * 2 ** (half / 12))
    if f is None:
        return None, None
    f = _centre(x, fs, f)
    return f, 1200 * math.log2(f / want)


def _centre(x: np.ndarray, fs: float, f: float) -> float:
    """The power-weighted centre of the spectrum within PITCH_SPREAD_CENTS of f (or the
    window's main lobe, when that is wider), twice over: a stack of detuned oscillators (unison, a second oscillator 8 cents up) is
    heard at its middle, not at its loudest member. A lone tone stays where it is."""
    size = 1 << max(16, int(math.ceil(math.log2(max(len(x), 2) * 4))))
    freqs = np.fft.rfftfreq(size, 1 / fs)
    power = np.abs(np.fft.rfft((x - x.mean()) * np.hanning(len(x)), size)) ** 2
    spread = 2 ** (PITCH_SPREAD_CENTS / 1200)
    lobe = 2.0 * fs / len(x)               # the Hann window's main lobe, either side: nothing narrower is resolved
    for _ in range(2):
        half = max(f * (spread - 1), lobe)
        near = (freqs >= f - half) & (freqs <= f + half)
        if not near.any() or power[near].sum() <= 0:
            break
        f = float((freqs[near] * power[near]).sum() / power[near].sum())
    return f


def _silence(frames: np.ndarray, fs: float, first: int) -> dict:
    """Level and hum before the first note."""
    out: dict[str, Any] = {"silence_before_dbfs": None, "hum_dbfs": None}
    if first < MIN_SILENCE_S * fs:
        return out
    quiet = frames[:first]
    rms = np.sqrt(np.mean(np.square(quiet), axis=0))
    out["silence_before_dbfs"] = _db(rms.max()) if rms.max() > 0 else -120.0
    if first >= MIN_HUM_SILENCE_S * fs:
        n = quiet.shape[0]
        w = np.hanning(n)
        size = 1 << int(math.ceil(math.log2(n * 4)))
        freqs = np.fft.rfftfreq(size, 1 / fs)
        worst = 0.0
        for ch in range(quiet.shape[1]):
            amp = 2 * np.abs(np.fft.rfft((quiet[:, ch] - quiet[:, ch].mean()) * w, size)) / w.sum()
            for hz in HUM_HZ:
                band = (freqs > hz * 0.97) & (freqs < hz * 1.03)
                worst = max(worst, float(amp[band].max()))
        out["hum_dbfs"] = _db(worst) if worst > 0 else -120.0
    return out


def _dc(frames: np.ndarray, fs: float) -> float | None:
    """The median of 50 ms means, per channel: a steady offset shows in every frame, a
    low note's unfinished cycle in only a few."""
    if not len(frames):
        return None
    n = max(int(0.05 * fs), 1)
    count = max(len(frames) // n, 1)
    means = frames[:count * n].reshape(count, -1, frames.shape[1]).mean(axis=1) if len(frames) >= n \
        else frames.mean(axis=0, keepdims=True)
    dc = float(np.abs(np.median(means, axis=0)).max())
    return _db(dc) if dc > 0 else -120.0


def _clicks(frames: np.ndarray, fs: float, rows: list[dict], at) -> list[dict]:
    """Each note on and note off whose sample-to-sample step is CLICK_DB larger than in
    the 10 ms of sound after it (on) or before it (off). A step from a sine's peak to
    silence is a click; a saw's own reset or a 2 ms ramp is not. A note off at the same
    moment as a note on is read as the note on."""
    step = np.abs(np.diff(frames, axis=0)).max(axis=1) if len(frames) > 1 else np.zeros(0)
    ons = sorted({round(r["start"], 4) for r in rows})
    offs = sorted({round(r["start"] + r["length"], 4) for r in rows} - set(ons))
    before, after = CLICK_WINDOW_S
    found = []
    for kind, times in (("note on", ons), ("note off", offs)):
        for t in times:
            a, b = at(t - before), at(t + after)
            if kind == "note on":
                ra, rb = b, at(t + after + CLICK_REFERENCE_S)
            else:
                ra, rb = at(t - before - CLICK_REFERENCE_S), a
            edge, ref = step[a:b], step[ra:rb]
            if not len(edge) or not len(ref) or edge.max() < AUDIBLE_DIFF:
                continue
            ratio = 20 * math.log10(float(edge.max()) / max(float(ref.max()), 1e-9))
            if ratio >= CLICK_DB:
                who = [note_name(r["note"]) for r in rows
                       if round(r["start"] if kind == "note on" else r["start"] + r["length"], 4) == t]
                found.append({"at_s": t, "event": kind, "notes": who, "db": round(ratio, 1)})
    return sorted(found, key=lambda c: c["at_s"])


def _off_harmonic(mono: np.ndarray, env: np.ndarray, fs: float, row: dict, note: dict, rows: list[dict],
                  at) -> float | None:
    """At one note: the energy more than OFF_HARMONIC_CENTS from every harmonic of its
    pitch, against all of it from half the pitch to 20 kHz, in dB. Needs
    OFF_HARMONIC_PERIODS periods of the note's body, and the note sounding alone."""
    later = [r["start"] for r in rows if r["start"] > row["start"] + LEAD_S]
    a = at(row["start"] - LEAD_S)
    end = min(at(row["start"] + row["length"]), at(later[0] - LEAD_S) if later else len(mono))
    if any(r is not row and r["start"] < end / fs and r["start"] + r["length"] > a / fs for r in rows):
        return None                        # in a chord: other notes' harmonics are not this one's
    if end - a < 16:
        return None
    top = float(env[a:end].max())
    if top < 1e-5:
        return None
    s, e = _body(env, fs, a, end, top)
    f0 = note.get("pitch_hz") or note_hz(row["note"])
    if e - s < OFF_HARMONIC_PERIODS * fs / f0:
        return None
    x = mono[s:e] - mono[s:e].mean()
    w = signal.windows.blackmanharris(len(x))
    size = 1 << int(math.ceil(math.log2(len(x) * 4)))
    power = np.abs(np.fft.rfft(x * w, size)) ** 2
    freqs = np.fft.rfftfreq(size, 1 / fs)
    region = (freqs >= f0 / 2) & (freqs <= min(20000.0, fs * 0.49))
    lobe = 4.5 * fs / len(x)               # Blackman-Harris main lobe, either side
    k = np.maximum(np.round(freqs / f0), 1)
    width = np.minimum(np.maximum(lobe, k * f0 * (2 ** (OFF_HARMONIC_CENTS / 1200) - 1)), f0 / 4)
    on = np.abs(freqs - k * f0) <= width
    total = float(power[region].sum())
    off = float(power[region & ~on].sum())
    if total <= 0:
        return None
    return round(10 * math.log10(max(off / total, 1e-12)), 1)


def level_db(audio: Any, fs: float, play: Iterable | None = None) -> float | None:
    """The one number every patch type is levelled by: the peak (dBFS, either channel)
    of the first note of play, up to the next note's start. Without play, the take's
    peak. Task 3.2 sets each patch's output so this reads TARGET_PEAK_DBFS."""
    frames = _frames(audio)
    if play is None:
        return _db(np.abs(frames).max()) if len(frames) else None
    rows = _rows(play)
    first = rows[0]["start"]
    later = [r["start"] for r in rows if r["start"] > first + LEAD_S]
    a = max(int(round((first - LEAD_S) * fs)), 0)
    b = int(round((later[0] - LEAD_S) * fs)) if later else len(frames)
    part = frames[a:b]
    return _db(np.abs(part).max()) if len(part) else None


# ---------------------------------------------------------------------------- audition

def audition(patch: Any, cc_snapshot: dict | None, play: Iterable, macros: Iterable[dict] | None = None,
             sweep_ccs: Iterable[int] = SWEEP_CCS, return_audio: bool = False, **render_options: Any):
    """Play the phrase on the twin and measure it.

    Returns measure()'s numbers, plus twin (the twin's report), over_full_scale
    (modules inside the patch whose output passed full scale), snapshot (the phrase
    rendered without the CC snapshot must differ: if it does not, the CCs would not reach
    the patch) and, per macro, a sweep: the first note of play held SWEEP_HOLD_S under
    each CC value in sweep_ccs, the measure the macro owns (MACRO_MEASURES, or the one
    that moved most), its values, whether it moved, whether it moved one way, and
    whether there is sound at both ends. macros: the spec's or the compiler report's
    macro list (each with name and cc). render_options go to zoia_twin.render (seed,
    free_running, and the like). return_audio: (result, audio) instead of result.
    """
    from . import zoia_twin
    fs = zoia_twin.FS
    play = [list(p) if not isinstance(p, dict) else p for p in play]
    snapshot = {int(cc): int(v) for cc, v in (cc_snapshot or {}).items()}     # a record read back from JSON has "20"
    audio, report = zoia_twin.render(patch, notes=play, cc_snapshot=snapshot or None, **render_options)
    result = measure(audio, fs, play)
    result["twin"] = report.as_dict()
    result["over_full_scale"] = list(report.over_full_scale)
    if snapshot:
        bare, _ = zoia_twin.render(patch, notes=play, cc_snapshot=None, **render_options)
        result["snapshot"] = _snapshot_proof(audio, bare, fs, play, result)
    else:
        result["snapshot"] = {"passes": None, "why": "no CC snapshot: nothing to prove"}
    sweeps = []
    first = _rows(play)[0]
    for mac in macros or ():
        sweeps.append(_sweep(zoia_twin, patch, snapshot, mac, first, tuple(sweep_ccs), render_options))
    result["macros"] = sweeps
    return (result, audio) if return_audio else result


def _snapshot_proof(with_snapshot: np.ndarray, without: np.ndarray, fs: float, play: list, measured: dict) -> dict:
    n = min(len(with_snapshot), len(without))
    a, b = with_snapshot[:n], without[:n]
    energy = float(np.sum(np.square(a)))
    diff = float(np.sum(np.square(a - b)))
    differs_db = round(10 * math.log10(diff / energy), 1) if energy > 0 and diff > 0 else -math.inf
    bare = measure(without, fs, play)
    first_with, first_without = measured["notes"][0], bare["notes"][0]
    out: dict[str, Any] = {"passes": bool(differs_db > SNAPSHOT_DIFFERS_DB), "difference_db": differs_db}
    cw, cb = first_with.get("centroid_hz"), first_without.get("centroid_hz")
    if cw and cb:
        out["centroid_octaves"] = round(math.log2(cw / cb), 2)       # how much brighter the snapshot makes it
    pw, pb = first_with.get("peak_dbfs"), first_without.get("peak_dbfs")
    if pw is not None and pb is not None:
        out["peak_db"] = round(pw - pb, 1)
    out["without"] = {k: first_without.get(k) for k in ("peak_dbfs", "centroid_hz", "attack_ms", "tail_ms")}
    return out


def _held(audio: np.ndarray, fs: float, row: dict) -> dict:
    """The measures of one held note, for a macro sweep."""
    m = measure(audio, fs, [[row["note"], row["velocity"], row["start"], row["length"]]])
    note = m["notes"][0]
    out = {k: note.get(k) for k in ("peak_dbfs", "centroid_hz", "attack_ms", "decay_to_minus_20_db_ms", "tail_ms")}
    mono = _mono(audio)
    a, off = int(row["start"] * fs), int((row["start"] + row["length"]) * fs)
    held, after = mono[a:off], mono[off:off + int(0.5 * fs)]
    rms_held = math.sqrt(float(np.mean(np.square(held)))) if len(held) else 0.0
    rms_after = math.sqrt(float(np.mean(np.square(after)))) if len(after) else 0.0
    out["after_off_db"] = round(20 * math.log10(max(rms_after, 1e-9) / rms_held), 1) if rms_held > 0 else None
    out["resonance_db"] = _resonance(held[len(held) // 4:], fs, note.get("pitch_hz") or note_hz(row["note"]))
    return out


def _resonance(x: np.ndarray, fs: float, f0: float) -> float | None:
    """How far the loudest harmonic stands over a straight line (dB against log
    harmonic number) through harmonics 1-16: a resonant filter's peak on a held note."""
    if len(x) < 2048:
        return None
    levels = [0.0] + zp.harmonics(x, fs, f0, 16)
    if len(levels) < 4:
        return None
    n = np.log2(np.arange(1, len(levels) + 1))
    fit = np.polyfit(n, levels, 1)
    return round(float(np.max(np.asarray(levels) - np.polyval(fit, n))), 1)


def _scale(name: str, values: list[float]) -> float:
    """How far a measure moved, in comparable steps: octaves for Hz and ms, 6 dB steps
    for dB."""
    finite = [v for v in values if v is not None and math.isfinite(v)]
    if len(finite) < 2:
        return 0.0
    if name.endswith("_db") or name.endswith("_dbfs"):
        return (max(finite) - min(finite)) / 6.0
    lo, hi = min(finite), max(finite)
    return math.log2(hi / lo) if lo > 0 else (1.0 if hi > lo else 0.0)


def _one_way(values: list[float]) -> bool:
    finite = [v for v in values if math.isfinite(v)]
    if len(finite) < 2:
        return all(math.isinf(v) for v in values[1:]) and len(values) > 1
    span = max(finite) - min(finite)
    tol = 0.03 * span + 1e-9
    steps = [b - a for a, b in zip(values, values[1:]) if not (math.isinf(a) and math.isinf(b))]
    return all(s >= -tol for s in steps) or all(s <= tol for s in steps)


def _sweep(zoia_twin: Any, patch: Any, snapshot: dict, mac: dict, first: dict, ccs: tuple[int, ...],
           render_options: dict) -> dict:
    name, cc = str(mac.get("name", "")), int(mac["cc"])
    row = {"note": first["note"], "velocity": first["velocity"], "start": 0.05, "length": SWEEP_HOLD_S}
    options = {k: v for k, v in render_options.items() if k not in ("seconds", "tail")}
    rows = []
    for value in ccs:
        audio, _ = zoia_twin.render(patch, notes=[[row["note"], row["velocity"], row["start"], row["length"]]],
                                    cc_snapshot={**snapshot, cc: int(value)},
                                    seconds=row["start"] + SWEEP_HOLD_S + SWEEP_TAIL_S, **options)
        rows.append(_held(audio, zoia_twin.FS, row))
    owned = next((m for word, m in MACRO_MEASURES if word in name.lower()), None)

    def series(m: str) -> list[float]:
        # a time that ran past the render is longer than any it read: infinite, for the order
        return [(math.inf if m.endswith("_ms") else math.nan) if r.get(m) is None else float(r[m]) for r in rows]
    if owned is None:
        owned = max(_HELD_MEASURES, key=lambda m: _scale(m, [v for v in series(m) if not math.isnan(v)]))
    values = series(owned)
    moved_by = _scale(owned, values)
    moved = moved_by >= (0.5 / 6 if owned.endswith("_db") or owned.endswith("_dbfs") else 0.07) or (
        any(math.isinf(v) for v in values) and not all(math.isinf(v) for v in values))
    ends = [rows[0].get("peak_dbfs"), rows[-1].get("peak_dbfs")]
    return {"name": name, "cc": cc, "measure": owned, "by_name": any(word in name.lower() for word, _ in MACRO_MEASURES),
            "values": [{"cc": c, owned: rows[i].get(owned)} for i, c in enumerate(ccs)],
            "moved": bool(moved), "one_way": bool(moved and not any(math.isnan(v) for v in values) and _one_way(values)),
            "sound_at_both_ends": all(p is not None and p > -60 for p in ends)}


# -------------------------------------------------------------------------------- judge

_NUM = r"[-+]?\d+(?:\.\d+)?"


def parse_range(want: Any) -> tuple[float | None, float | None] | None:
    """A check's range as (low, high), either None for open; None when it is a
    description for a person ('falls within each note'), not a range.

    Takes [low, high], {"min": .., "max": ..}, a number (that value), True/False, and
    text: 'under 15', 'below -70', 'over 3', 'above -12', 'at least 2', 'at most 5',
    'within 5' (-5 to 5), '250-900', '-14 to -6', 'none' (0). Words after the range
    ('(darker for dub)', 'ms') are ignored."""
    if isinstance(want, bool):
        return (1.0, 1.0) if want else (0.0, 0.0)
    if isinstance(want, (int, float)):
        return float(want), float(want)
    if isinstance(want, (list, tuple)) and len(want) == 2:
        lo, hi = (None if v is None else float(v) for v in want)
        return (min(lo, hi), max(lo, hi)) if lo is not None and hi is not None else (lo, hi)
    if isinstance(want, dict):
        lo = want.get("min", want.get("low"))
        hi = want.get("max", want.get("high"))
        if lo is None and hi is None:
            return None
        return (None if lo is None else float(lo), None if hi is None else float(hi))
    if not isinstance(want, str):
        return None
    s = want.strip().lower().replace("–", "-").replace("−", "-")
    if s in ("none", "no", "zero", "0"):
        return 0.0, 0.0
    m = re.match(rf"(?:under|below|less than|at most|max|<=?)\s*({_NUM})", s)
    if m:
        return None, float(m.group(1))
    m = re.match(rf"(?:over|above|more than|at least|min|>=?)\s*({_NUM})", s)
    if m:
        return float(m.group(1)), None
    m = re.match(rf"within\s*(?:\+-|\+/-|±)?\s*({_NUM})", s)
    if m:
        x = abs(float(m.group(1)))
        return -x, x
    m = re.match(rf"({_NUM})\s*(?:to|\.\.|-)\s*({_NUM})", s)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        return min(a, b), max(a, b)
    m = re.fullmatch(rf"({_NUM})\s*[a-z%]*", s)
    if m:
        return float(m.group(1)), float(m.group(1))
    return None


def _range_text(lo: float | None, hi: float | None) -> str:
    def g(x: float) -> str:
        return f"{x:g}"
    if lo is None:
        return f"under {g(hi)}"
    if hi is None:
        return f"over {g(lo)}"
    if lo == hi:
        return g(lo)
    if lo == -hi:
        return f"within {g(hi)}"
    return f"{g(lo)} to {g(hi)}"


def _inside(v: float, lo: float | None, hi: float | None) -> bool:
    eps = 1e-9 * max(1.0, abs(v))
    return (lo is None or v >= lo - eps) and (hi is None or v <= hi + eps)


def _resolve(name: str) -> tuple[str, float, str | None]:
    """(measure, scale, note scope) for a check's name: 'decay_s' is the ms measure /
    1000; 'cents_off@C4' is cents_off at C4 only ('@first' is the first note)."""
    base, _, scope = name.partition("@")
    base = base.strip()
    key = base.lower()
    if key in SECONDS:
        return SECONDS[key], 0.001, scope or None
    return ALIASES.get(key, base), 1.0, scope or None


def _values(measured: dict, name: str) -> list[tuple[str, float | None]] | None:
    """The values a check's name points at, with where each was read; None when the
    judge has no such measure."""
    measure_name, scale, scope = _resolve(name)
    notes = measured.get("notes") or []
    if measure_name in NOTE_MEASURES and notes:
        chosen = notes
        if scope:
            if scope.lower() == "first":
                chosen = notes[:1]
            else:
                try:
                    number = _note_number(scope) if not scope.lstrip("-").isdigit() else int(scope)
                except Exception:
                    return None
                chosen = [n for n in notes if n["note"] == number]
                if not chosen:
                    return [(f"{scope} (not in play)", None)]
        return [(f"{n['name']} at {n['start_s']:g} s", None if n.get(measure_name) is None
                 else n[measure_name] * scale) for n in chosen]
    if measure_name in measured and not isinstance(measured[measure_name], (list, dict)):
        v = measured[measure_name]
        return [("the take", None if v is None else float(v) * scale)]
    return None


def judge(measured: dict, check: dict | None = None, defaults: bool = True) -> list[str]:
    """One plain line per miss: measure()'s or audition()'s numbers against a builder's
    check (notes["check"]: ranges by name, as parse_range reads them), with
    ANY_VOICE_CHECK under it unless defaults=False. An empty list is a pass.

    A per-note measure is held at every note ('cents_off@C4' at one, '@first' at the
    first). A check that is a description for a person, not a range, is skipped. A
    range on a name the judge does not measure, or a value it could not read, is a line
    too, so a misspelt check never passes quietly. From audition() it also reports a
    snapshot that changed nothing, a macro that did not move its measure one way or
    went silent at one end, and modules over full scale inside the patch."""
    lines: list[str] = []
    rules: dict[str, Any] = {}
    if defaults:
        rules.update(ANY_VOICE_CHECK)
    rules.update(check or {})
    for name, want in rules.items():
        rng = parse_range(want)
        if rng is None:
            continue
        lo, hi = rng
        found = _values(measured, name)
        is_default = defaults and name in ANY_VOICE_CHECK and (check is None or name not in check)
        if found is None:
            if not is_default:
                lines.append(f"{name}: not judged, the judge has no measure by that name "
                             f"(it has {', '.join(MEASURE_NAMES)})")
            continue
        unread = [where for where, v in found if v is None]
        misses = [(where, v) for where, v in found if v is not None and not _inside(v, lo, hi)]
        if misses:
            said = ", ".join(f"{v:g} at {where}" if where != "the take" else f"{v:g}" for where, v in misses)
            lines.append(f"{name} is {said}; the check is {_range_text(lo, hi)}")
        if unread and not is_default:
            lines.append(f"{name}: could not be measured at {', '.join(unread)} (the check is {_range_text(lo, hi)})")
    lines += _audition_lines(measured)
    return lines


def _audition_lines(measured: dict) -> list[str]:
    lines = []
    proof = measured.get("snapshot")
    if isinstance(proof, dict) and proof.get("passes") is False:
        lines.append(f"snapshot proof: the phrase is the same with and without the CC snapshot (difference "
                     f"{proof.get('difference_db')} dB): the macros' CCs would not change the sound")
    for m in measured.get("macros") or ():
        what = f"macro {m['name']} (CC {m['cc']})"
        values = ", ".join(f"{v['cc']}: {v[m['measure']]}" for v in m["values"])
        if not m["moved"]:
            lines.append(f"{what}: {m['measure']} did not move from CC {m['values'][0]['cc']} to "
                         f"{m['values'][-1]['cc']} ({values})")
        elif not m["one_way"]:
            lines.append(f"{what}: {m['measure']} did not move one way ({values})")
        if not m["sound_at_both_ends"]:
            lines.append(f"{what}: no sound at one end of its range")
    for o in measured.get("over_full_scale") or ():
        lines.append(f"over full scale inside the patch: {o.get('module')} ({o.get('type')}) peaks at "
                     f"{o.get('peak_db')} dB")
    return lines


# ------------------------------------------------------------------------------ compare

def compare(a: Any, b: Any, fs: float, max_lag_s: float = 0.05, partials: int = 12) -> dict:
    """Two takes of the same phrase (a: the reference, a coded twin or the ZOIA twin; b:
    the take to judge, the twin or the print), lined up and read as differences b - a:
    level over time (dB, 20 ms frames), centroid over time (octaves, 50 ms frames), both
    where either take is loud, and the level of a's strongest partials in each (dB).
    Each as mean, largest and by tenth of the take. A take against itself is zero."""
    ma, mb = _mono(a), _mono(b)
    lag = analysis.align(ma, mb, fs, max_lag_s)
    if lag > 0:
        mb = mb[lag:]
    elif lag < 0:
        ma = ma[-lag:]
    n = min(len(ma), len(mb))
    ma, mb = ma[:n], mb[:n]
    out: dict[str, Any] = {"lag_ms": round(lag / fs * 1000, 2), "seconds": round(n / fs, 3)}
    out["level_db"] = _framewise(ma, mb, fs, 0.02, _frame_level, "db")
    out["centroid_octaves"] = _framewise(ma, mb, fs, 0.05, _frame_centroid, "octaves")
    out["partials"] = _partials(ma, mb, fs, partials)
    diffs = [p["difference_db"] for p in out["partials"] if p["difference_db"] is not None]
    out["partial_difference_db"] = {"mean": round(float(np.mean(diffs)), 2) if diffs else None,
                                    "largest": round(float(max(diffs, key=abs)), 2) if diffs else None}
    return out


def _frame_level(frames: np.ndarray, fs: float) -> np.ndarray:
    return 10 * np.log10(np.mean(np.square(frames), axis=1) + 1e-20)


def _frame_centroid(frames: np.ndarray, fs: float) -> np.ndarray:
    w = np.hanning(frames.shape[1])
    power = np.abs(np.fft.rfft(frames * w, axis=1)) ** 2
    freqs = np.fft.rfftfreq(frames.shape[1], 1 / fs)
    audible = (freqs >= 20) & (freqs <= 20000)
    total = power[:, audible].sum(axis=1)
    return np.where(total > 0, (power[:, audible] * freqs[audible]).sum(axis=1) / np.maximum(total, 1e-30), np.nan)


def _framewise(a: np.ndarray, b: np.ndarray, fs: float, frame_s: float, read, unit: str) -> dict:
    size = int(frame_s * fs)
    count = len(a) // size
    if count < 1:
        return {"mean": None, "largest": None, "by_tenth": []}
    fa, fb = a[:count * size].reshape(count, size), b[:count * size].reshape(count, size)
    la, lb = _frame_level(fa, fs), _frame_level(fb, fs)
    loud = np.maximum(la, lb) > max(float(la.max()), float(lb.max())) - (40 if unit == "db" else 30)
    if unit == "db":
        diff = lb - la
    else:
        ca, cb = read(fa, fs), read(fb, fs)
        loud &= np.minimum(la, lb) > max(float(la.max()), float(lb.max())) - 30
        diff = np.log2(np.maximum(cb, 1e-9) / np.maximum(ca, 1e-9))
        loud &= np.isfinite(diff)
    if not loud.any():
        return {"mean": None, "largest": None, "by_tenth": []}
    tenth = []
    for part, keep in zip(np.array_split(diff, 10), np.array_split(loud, 10)):
        tenth.append(round(float(part[keep].mean()), 2) if keep.any() else None)
    d = diff[loud]
    return {"mean": round(float(d.mean()), 2), "largest": round(float(d[np.argmax(np.abs(d))]), 2), "by_tenth": tenth}


def _partials(a: np.ndarray, b: np.ndarray, fs: float, count: int) -> list[dict]:
    """a's strongest spectral peaks (20 Hz-20 kHz, a twelfth of an octave apart), and
    each take's level there (dB, the same scale for both)."""
    if len(a) < 1024:
        return []
    nper = min(16384, len(a))
    f, pa = signal.welch(a, fs, nperseg=nper)
    _, pb = signal.welch(b, fs, nperseg=nper)
    da, db_ = 10 * np.log10(pa + 1e-30), 10 * np.log10(pb + 1e-30)
    band = (f >= 20) & (f <= min(20000.0, fs * 0.49))
    idx = np.flatnonzero(band)
    peaks, _ = signal.find_peaks(da[idx], prominence=6)
    peaks = idx[peaks]
    chosen: list[int] = []
    for p in peaks[np.argsort(da[peaks])[::-1]]:
        if all(abs(math.log2(f[p] / f[q])) > 1 / 12 for q in chosen):
            chosen.append(int(p))
        if len(chosen) == count:
            break
    out = []
    for p in sorted(chosen):
        lo, hi = max(p - 1, 0), p + 2
        level_a, level_b = float(da[lo:hi].max()), float(db_[lo:hi].max())
        out.append({"hz": round(float(f[p]), 1), "a_db": round(level_a, 1), "b_db": round(level_b, 1),
                    "difference_db": round(level_b - level_a, 2)})
    return out


# ---------------------------------------------------------------------------------- bed

def judge_bed(audio: Any, fs: float, window_s: float = BED_WINDOW_S) -> dict:
    """The sound review's bed checks on a long take (a minute is the review's length):
    level_trend_db_per_min (a straight line through the level of each second: no
    runaway, no dying away), alike_windows (pairs of window_s windows whose band levels
    over time differ by under BED_ALIKE_DB: a bed that does not move, or loops), the
    most alike pair, correlation (left against right), mono_loss_db (what summing to
    mono loses), whistles (narrow peaks over 2 kHz held for WHISTLE_S or more). misses:
    the lines judge() gives against BED_CHECK."""
    frames = _frames(audio)
    mono = frames.mean(axis=1)
    out: dict[str, Any] = {"seconds": round(len(mono) / fs, 2)}
    sec = int(fs)
    count = len(mono) // sec
    if count >= 2:
        levels = 10 * np.log10(np.mean(np.square(mono[:count * sec].reshape(count, sec)), axis=1) + 1e-20)
        slope = float(np.polyfit(np.arange(count), levels, 1)[0])
        out["level_trend_db_per_min"] = round(slope * 60, 2)
        out["level_range_db"] = round(float(levels.max() - levels.min()), 1)
    else:
        out["level_trend_db_per_min"] = None
    alike, closest = _alike(mono, fs, window_s)
    out["alike_windows"] = len(alike)
    out["alike"] = alike
    out["most_alike"] = closest
    if frames.shape[1] >= 2:
        st = analysis.stereo(frames[:, :2], fs)
        out["correlation"] = st.get("correlation")
        left, right = frames[:, 0], frames[:, 1]
        e_lr = (float(np.dot(left, left)) + float(np.dot(right, right))) / 2
        mid = (left + right) / 2
        e_mid = float(np.dot(mid, mid))
        out["mono_loss_db"] = round(-10 * math.log10(max(e_mid, 1e-30) / e_lr), 2) if e_lr > 0 else None
    else:
        out["correlation"], out["mono_loss_db"] = None, None
    whistles: list[dict] = []
    for ch in range(min(frames.shape[1], 2)):          # each side: a whistle on one side is half as loud in the sum
        for w in _whistles(frames[:, ch], fs):
            if all(abs(math.log2(w["hz"] / o["hz"])) > 1 / 12 for o in whistles):
                whistles.append(w)
    out["whistles"] = len(whistles)
    out["held_tones"] = whistles
    out["misses"] = judge(out, BED_CHECK, defaults=False)
    return out


_BED_BANDS = tuple(31.25 * 2 ** i for i in range(10))      # octave bands, 31 Hz to 16 kHz


def _alike(mono: np.ndarray, fs: float, window_s: float) -> tuple[list[dict], dict | None]:
    """Each window as its octave-band levels second by second (dB); two windows whose
    levels differ by under BED_ALIKE_DB (RMS over every band and second) are alike."""
    size = int(window_s * fs)
    count = len(mono) // size
    if count < 2:
        return [], None
    sub = max(int(fs), 1)
    per = max(size // sub, 1)
    maps = []
    for w in range(count):
        part = mono[w * size:(w + 1) * size]
        rows = []
        for s in range(per):
            seg = part[s * sub:(s + 1) * sub]
            f, p = signal.welch(seg, fs, nperseg=min(4096, len(seg)))
            rows.append([10 * math.log10(float(p[(f >= c / math.sqrt(2)) & (f < c * math.sqrt(2))].sum()) + 1e-20)
                         for c in _BED_BANDS if c * math.sqrt(2) < fs / 2])
        maps.append(np.asarray(rows))
    alike, closest = [], None
    for i in range(count):
        for j in range(i + 1, count):
            d = round(float(np.sqrt(np.mean(np.square(maps[i] - maps[j])))), 2)
            pair = {"windows_s": [round(i * window_s, 1), round(j * window_s, 1)], "difference_db": d}
            if closest is None or d < closest["difference_db"]:
                closest = pair
            if d < BED_ALIKE_DB:
                alike.append(pair)
    return alike, closest


def _whistles(mono: np.ndarray, fs: float) -> list[dict]:
    """Narrow peaks above WHISTLE_HZ standing WHISTLE_DB over the spectrum around them,
    in the same place for WHISTLE_S or more."""
    nper, hop = 4096, 2048
    if len(mono) < nper * 2:
        return []
    f, t, z = signal.stft(mono, fs, nperseg=nper, noverlap=nper - hop, boundary=None, padded=False)
    level = 20 * np.log10(np.abs(z) + 1e-12)               # (freqs, frames)
    keep = f >= WHISTLE_HZ
    if not keep.any():
        return []
    lv = level[keep]
    around = median_filter(lv, size=(31, 1), mode="nearest")
    loud = lv > lv.max(axis=0, keepdims=True) - 50
    loud &= lv > float(level.max()) - 70
    hit = (lv - around >= WHISTLE_DB) & loud
    hit = maximum_filter1d(hit.astype(np.uint8), size=3, axis=0)       # a peak wobbles a bin
    hit = maximum_filter1d(hit, size=5, axis=1).astype(bool)           # and noise hides it a frame or two
    frame_s = hop / fs
    need = int(math.ceil(WHISTLE_S / frame_s))
    longest = np.zeros(hit.shape[0], dtype=int)
    run = np.zeros(hit.shape[0], dtype=int)
    for col in hit.T:
        run = np.where(col, run + 1, 0)
        longest = np.maximum(longest, run)
    found: list[dict] = []
    fk = f[keep]
    strength = np.where(hit, lv - around, 0.0).sum(axis=1)
    for i in np.lexsort((-strength, -longest)):                        # longest first, then the strongest bin
        if longest[i] < need:
            break
        hz = float(fk[i])
        if all(abs(math.log2(hz / w["hz"])) > 1 / 12 for w in found):
            standing = (lv - around)[max(i - 1, 0):i + 2].max(axis=0)
            found.append({"hz": round(hz), "seconds": round(float(longest[i] * frame_s), 1),
                          "above_db": round(float(np.median(standing[hit[i]])), 1)})
        if len(found) == 4:
            break
    return found
