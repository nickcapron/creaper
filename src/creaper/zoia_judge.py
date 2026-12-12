"""The judge: whether a ZOIA sound came out as designed, in numbers.

creaper cannot hear, so this is where a render or a print is measured and held against
what its builder said it should measure. Everything here works on audio arrays
((samples,) or (samples, channels), floats at full scale 1.0), so a twin render
(zoia_twin) and a recording of the pedal go through the same code: the twin now, the
pedal's print after a card session.

- measure(audio, fs, play, check): per note of the test phrase its peak, cents off,
  attack, time to -20 dB, tail after note-off and centroid; for the whole take the
  silence before the first note, hum, DC, clicks at note on and off, the share of energy
  off the harmonics at the highest note, notes cut off by a later one (voice stealing),
  how far repeated notes differ (pitch, partials), the level per octave and the median
  peak; and the measures a check names with where to read them (brightness at a moment,
  a mode's frequency, its ring time).
- audition(patch, cc_snapshot, play, macros): renders on the twin and measures; adds the
  twin's over_full_scale, the snapshot proof (the phrase with and without the snapshot
  must differ) and a sweep of each macro from CC 0 to 127 under a held note.
  audition_effect does the same for a patch that processes audio.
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
SWEEP_HOLD_S = 1.0               # a sweep holds the first note of play this long, or as long as play does,
SWEEP_MAX_HOLD_S = 3.0           # up to this
SWEEP_TAIL_S = 1.5
SWEEP_REPEAT_GAP_S = 0.3         # a sweep that reads repeated hits plays the note twice, this far apart
STRIKE_S = 0.05                  # a struck note's brightness is read over this much of its start
OVERTONE_FROM = 1.5              # overtones_db: the energy from this multiple of the note up, against the note's
SNAPSHOT_DIFFERS_DB = -40.0      # with and without the snapshot, the difference must be louder than this
PROOF_MAX_S = 15.0               # the render without the snapshot stops here: enough to tell them apart
STEAL_DROP_DB = 20.0             # a note whose own tone falls this much as another starts was cut off by it
STEAL_GAP_S = 0.02               # the windows either side of the new note keep this far from it
STEAL_WINDOW_S = 0.12            # and are at least this long (longer when the notes are close in pitch)
REPEAT_SEARCH = 0.15             # a partial of one hit is looked for this far either way in the next hit
REPEAT_WINDOW_S = 0.2            # and hits are compared over their first 0.2 s, where a struck sound's partials ring
PARTIAL_FLOOR_DB = 40.0          # partials within this much of a hit's strongest are compared between hits
CENTROID_WINDOW_S = 0.05         # centroid_over_f0 at a moment: the 50 ms around it
RING_FIT_DB = (6.0, 40.0)        # ring_s: a line through a mode's level from this far under its top to this far
WIDTH_FLOOR_DB = -100.0          # width_db of a mono sound (left and right the same)
BRIGHT_SETTLED_DB = 1.5          # bright_ms: the overtones this near where the note ends have settled
BRIGHT_AUDIBLE_DB = 40.0         # bright_ms reads slices within this much of the note's loudest
BRIGHT_LATE_MIN_DB = 0.25        # and more than this
BRIGHT_LATE_SHARE = 0.1         # a fall of more than this share of it in the note's last quarter: not settled
BRIGHT_PERIODS = 8.0             # read over slices of this many periods of the note (20-100 ms)
RISE_FLOOR_DB = 50.0             # resonance_rise_db reads the harmonics within this much of the fundamental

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
TAKE_MEASURES = ("take_peak_dbfs", "first_note_peak_dbfs", "median_peak_dbfs", "silence_before_dbfs", "hum_dbfs",
                 "dc_dbfs", "click_count", "off_harmonic_db", "stolen_notes", "cents_between_repeats",
                 "partials_moved_percent", "level_per_octave_db", "over_full_scale")
# Read only where a check asks, at the places it gives: {"at_s": [...]} or {"hz": [...]}
# beside {"range": [...]}, one range per place (see judge()).
PARAM_MEASURES = {"centroid_over_f0": "at_s", "mode_hz": "hz", "ring_s": "hz"}
MEASURE_NAMES = NOTE_MEASURES + TAKE_MEASURES + tuple(PARAM_MEASURES)     # what judge() can hold a check against
WITHOUT_SNAPSHOT = "without_snapshot."      # a check name with this in front is read on audition()'s render without it

# Which measure a macro owns, by a word in its name (first match wins), and what it
# should do as the CC rises. A macro named nothing here is read by the measure it
# moved most. On a struck note (one that falls 20 dB while held) whose centroid does
# not move, the brightness measure is overtones_db over its first STRIKE_S, where the
# strike's colour is: over the whole note the fundamental's ring hides it.
MACRO_MEASURES = (
    ("filter decay", "centroid_hz"), ("index decay", "centroid_hz"), ("cutoff", "centroid_hz"),
    ("bright", "centroid_hz"), ("hardness", "centroid_hz"), ("index", "centroid_hz"), ("tone", "centroid_hz"),
    ("resonance", "resonance_db"), ("attack", "attack_ms"), ("release", "tail_ms"),
    ("damping", "decay_to_minus_20_db_ms"), ("decay", "decay_to_minus_20_db_ms"),
    ("mix", "after_off_db"), ("reverb", "after_off_db"), ("delay", "after_off_db"), ("dissolve", "after_off_db"),
    ("variation", "partials_moved_percent"),
)
_HELD_MEASURES = ("peak_dbfs", "centroid_hz", "attack_ms", "decay_to_minus_20_db_ms", "tail_ms", "after_off_db",
                  "resonance_db", "overtones_db")
_REPEAT_MEASURES = ("partials_moved_percent", "cents_between_repeats")      # a sweep plays two hits for these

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

def measure(audio: Any, fs: float, notes: Iterable, offset_s: float = 0.0, check: dict | None = None) -> dict:
    """The numbers a listener would notice, per note of the phrase and for the whole take.

    notes: the phrase that was played (a builder's notes["play"]).
    offset_s: how late the take is against the phrase (a print's latency): every note is
    read that much later.
    check: a builder's check; its PARAM_MEASURES are read where it says (below).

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

    Each note carries its index in the phrase as written ('@#3' in a check).

    For the take: take_peak_dbfs, first_note_peak_dbfs, median_peak_dbfs (of every
    note's), silence_before_dbfs (RMS before the first note), hum_dbfs (the strongest of
    50/60 Hz and their harmonics in that silence), dc_dbfs, clicks (each note on or off
    whose edge is CLICK_DB sharper than the sound around it), off_harmonic_db (at the
    highest note, the share of energy not on a harmonic: aliasing, noise, inharmonic
    partials), stolen_notes (notes whose own tone falls STEAL_DROP_DB as a later note
    starts while they are held: voice stealing; `stolen` says which),
    cents_between_repeats (the widest pitch spread among notes played more than once),
    partials_moved_percent (between hits of one note sounding alone, over their first
    REPEAT_WINDOW_S, the farthest any partial within PARTIAL_FLOOR_DB of the strongest
    moved; partials closer together than the move can pair up wrong) and level_per_octave_db (a line through the peaks of notes sounding alone
    against their pitch, when there are two pitches or more).

    With check, its PARAM_MEASURES at the places it gives, each a list in their order:
    centroid_over_f0@<note> {"at_s": [...]} (the magnitude spectrum's centroid over the
    played note's frequency in the 50 ms around each time after the note starts),
    mode_hz@<note> {"hz": [...], "range": [[lo, hi], ...]} (the strongest peak within each
    range; None when that is the range's edge: no peak inside it) and
    ring_s@<note> {"hz": [...]} (the time for the partial at each frequency to fall 60 dB,
    from a line through its level between RING_FIT_DB under its top, within the note's
    window).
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
    windows: list[tuple[int, int, int]] = []
    for r in rows:
        later = [s for s in starts if s > r["start"] + LEAD_S]
        a, b = at(r["start"] - LEAD_S), at(later[0] - LEAD_S) if later else total
        off = at(r["start"] + r["length"])
        windows.append((a, b, off))
        out: dict[str, Any] = {"note": r["note"], "name": note_name(r["note"]), "index": r["index"],
                               "start_s": round(r["start"], 4), "length_s": r["length"], "velocity": r["velocity"]}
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
    peaks = [n["peak_dbfs"] for n in per_note if n.get("peak_dbfs") is not None]
    take: dict[str, Any] = {"take_peak_dbfs": _db(np.abs(frames).max()) if total else None,
                            "first_note_peak_dbfs": per_note[0].get("peak_dbfs"),
                            "median_peak_dbfs": round(float(np.median(peaks)), 2) if peaks else None}
    take.update(_silence(frames, fs, first_a))
    take["dc_dbfs"] = _dc(frames, fs)
    clicks = _clicks(frames, fs, rows, at)
    take["click_count"] = len(clicks)
    take["clicks"] = clicks
    top_row = max(rows, key=lambda r: (r["note"], -r["start"]))
    top_note = next(n for n, r in zip(per_note, rows) if r is top_row)
    take["off_harmonic_db"] = _off_harmonic(mono, env, fs, top_row, top_note, rows, at)
    take["off_harmonic_note"] = top_note["name"]
    stolen = _stolen(mono, fs, rows, per_note, at)
    take["stolen_notes"] = len(stolen)
    take["stolen"] = stolen
    take.update(_repeats(mono, fs, rows, per_note, windows))
    take["level_per_octave_db"] = _level_per_octave(rows, per_note)
    result = {"fs": fs, "notes": per_note, **take}
    for name, want in (check or {}).items():
        if _param_check(want) and not name.startswith(WITHOUT_SNAPSHOT):
            result[name] = _param_values(mono, fs, name, want, rows, per_note, windows)
    return result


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


def _spectrum_db(x: np.ndarray, fs: float) -> tuple[np.ndarray, np.ndarray]:
    """(frequencies, amplitude in dB) of x under a Hann window, zero-padded four times."""
    size = 1 << int(math.ceil(math.log2(max(len(x), 2) * 4)))
    w = np.hanning(len(x))
    amp = 2 * np.abs(np.fft.rfft((x - x.mean()) * w, size)) / max(w.sum(), 1e-12)
    return np.fft.rfftfreq(size, 1 / fs), 20 * np.log10(amp + 1e-12)


def _peak_in(freqs: np.ndarray, db: np.ndarray, lo: float, hi: float) -> tuple[float, float, bool] | None:
    """The strongest peak between lo and hi: (Hz by a parabola through its top, dB,
    whether it sat on the edge of the span, i.e. no peak inside it)."""
    idx = np.flatnonzero((freqs >= lo) & (freqs <= hi))
    if len(idx) < 3:
        return None
    i = int(idx[np.argmax(db[idx])])
    edge = i in (int(idx[0]), int(idx[-1]))
    if 0 < i < len(db) - 1:
        y0, y1, y2 = db[i - 1], db[i], db[i + 1]
        den = y0 - 2 * y1 + y2
        shift = 0.5 * (y0 - y2) / den if den else 0.0
    else:
        shift = 0.0
    return float(freqs[i] + shift * (freqs[1] - freqs[0])), float(db[i]), edge


def _tone_level(x: np.ndarray, fs: float, f: float) -> float | None:
    """x's level (dB) at f: its strongest component within a quarter tone."""
    if len(x) < 256:
        return None
    freqs, db = _spectrum_db(x, fs)
    found = _peak_in(freqs, db, f * 2 ** (-1 / 24), f * 2 ** (1 / 24))
    return found[1] if found else None


def _stolen(mono: np.ndarray, fs: float, rows: list[dict], per_note: list[dict], at) -> list[dict]:
    """Notes whose own tone falls STEAL_DROP_DB or more as a later note (of another
    pitch) starts while they are held: the windows either side of the new note are long
    enough to tell the two pitches apart."""
    found = []
    for r, n in zip(rows, per_note):
        f = n.get("pitch_hz") or note_hz(r["note"])
        end = r["start"] + r["length"]
        for o in rows:
            if o is r or o["note"] == r["note"] or not r["start"] + LEAD_S < o["start"] < end - STEAL_GAP_S:
                continue
            t = o["start"]
            apart = abs(note_hz(o["note"]) - f)
            want = max(STEAL_WINDOW_S, 4.0 / max(apart, 1e-6))
            span = min(want, t - STEAL_GAP_S - r["start"], end - t - STEAL_GAP_S)
            if span < 0.03:
                continue
            before = mono[at(t - STEAL_GAP_S - span):at(t - STEAL_GAP_S)]
            after = mono[at(t + STEAL_GAP_S):at(t + STEAL_GAP_S + span)]
            lb, la = _tone_level(before, fs, f), _tone_level(after, fs, f)
            if lb is None or la is None or lb < -90:
                continue
            if lb - la >= STEAL_DROP_DB:
                found.append({"note": n["name"], "at_s": round(t, 3), "by": note_name(o["note"]),
                              "drop_db": round(lb - la, 1)})
                break
    return found


def _alone(r: dict, rows: list[dict]) -> bool:
    return not any(o is not r and o["start"] < r["start"] + r["length"] and o["start"] + o["length"] > r["start"]
                   for o in rows)


def _strong_partials(x: np.ndarray, fs: float, count: int = 16) -> list[float]:
    """The strongest spectral peaks of x (Hz), within PARTIAL_FLOOR_DB of the strongest
    and standing 10 dB over their surroundings."""
    if len(x) < 1024:
        return []
    freqs, db = _spectrum_db(x, fs)
    keep = (freqs >= 20) & (freqs <= min(20000.0, fs * 0.49))
    found, props = signal.find_peaks(np.where(keep, db, -240.0), prominence=10.0,
                                     height=float(db[keep].max()) - PARTIAL_FLOOR_DB)
    best = found[np.argsort(props["peak_heights"])[::-1][:count]]
    out = []
    for i in best:
        hit = _peak_in(freqs, db, freqs[max(i - 2, 0)], freqs[min(i + 2, len(freqs) - 1)])
        if hit:
            out.append(hit[0])
    return sorted(out)


def _repeats(mono: np.ndarray, fs: float, rows: list[dict], per_note: list[dict],
             windows: list[tuple[int, int, int]]) -> dict:
    """cents_between_repeats and partials_moved_percent (see measure())."""
    by_note: dict[int, list[int]] = {}
    for i, r in enumerate(rows):
        by_note.setdefault(r["note"], []).append(i)
    spread, moved = None, None
    for idx in by_note.values():
        if len(idx) < 2:
            continue
        cents = [per_note[i]["cents_off"] for i in idx if per_note[i].get("cents_off") is not None]
        if len(cents) >= 2:
            spread = max(spread or 0.0, max(cents) - min(cents))
        alone = [i for i in idx if _alone(rows[i], rows)]
        if len(alone) < 2:
            continue
        hits = []
        for i in alone:
            a, b, off = windows[i]
            s = a + int(MIN_BODY_S * fs)
            hits.append(_strong_partials(mono[s:min(off, b, s + int(REPEAT_WINDOW_S * fs))], fs))
        first = hits[0]
        for other in hits[1:]:
            for p in first:
                near = [q for q in other if abs(q / p - 1) <= REPEAT_SEARCH]
                if near:
                    q = min(near, key=lambda v: abs(v / p - 1))
                    moved = max(moved or 0.0, abs(q / p - 1) * 100)
    return {"cents_between_repeats": _round(spread, 1), "partials_moved_percent": _round(moved, 2)}


def _level_per_octave(rows: list[dict], per_note: list[dict]) -> float | None:
    points = [(math.log2(note_hz(r["note"])), n["peak_dbfs"]) for r, n in zip(rows, per_note)
              if n.get("peak_dbfs") is not None and _alone(r, rows)]
    if len({round(p[0], 6) for p in points}) < 2:
        return None
    x, y = np.array([p[0] for p in points]), np.array([p[1] for p in points])
    return round(float(np.polyfit(x, y, 1)[0]), 2)


def _param_check(want: Any) -> bool:
    """A check that gives where to read its measure: {"at_s" or "hz": [...], "range": [...]}."""
    return (isinstance(want, dict) and isinstance(want.get("range"), list)
            and any(isinstance(want.get(p), list) for p in set(PARAM_MEASURES.values())))


def _scoped(notes: list[dict], scope: str | None) -> list[dict] | None:
    """The notes a check's scope picks: every note, 'first', '#3' (the fourth of the
    phrase as written), or a note ('C4', '60'). None when the scope does not read."""
    if not scope:
        return notes
    s = scope.strip()
    if s.lower() == "first":
        return notes[:1]
    if s.startswith("#"):
        try:
            i = int(s[1:])
        except ValueError:
            return None
        return [n for n in notes if n.get("index") == i]
    try:
        number = int(s) if s.lstrip("-").isdigit() else _note_number(s)
    except Exception:
        return None
    return [n for n in notes if n["note"] == number]


def _param_values(mono: np.ndarray, fs: float, name: str, want: dict, rows: list[dict], per_note: list[dict],
                  windows: list[tuple[int, int, int]]) -> list[float | None] | None:
    """A PARAM_MEASURES check's values, one per place it gives; None when the judge has no
    such measure or the scope picks no single note."""
    base, _, scope = name.partition("@")
    param = PARAM_MEASURES.get(base.strip())
    places = want.get(param) if param else None
    if not isinstance(places, list):
        return None
    chosen = _scoped(per_note, scope or "first")
    if not chosen:
        return None
    i = per_note.index(chosen[0])
    r, (a, b, off) = rows[i], windows[i]
    total = len(mono)
    if base == "centroid_over_f0":
        from .zoia_fm import centroid_over_f0
        f0 = note_hz(r["note"])
        out = []
        for t in places:
            c = r["start"] + float(t)
            lo, hi = int(round((c - CENTROID_WINDOW_S / 2) * fs)), int(round((c + CENTROID_WINDOW_S / 2) * fs))
            value = centroid_over_f0(mono[max(lo, 0):min(hi, total)], fs, f0) if 0 <= lo < hi <= total else None
            out.append(_round(value, 3))
        return out
    body = mono[a + int(MIN_BODY_S * fs):min(off, b)]
    if base == "mode_hz":
        ranges = want["range"]
        freqs, db = _spectrum_db(body, fs) if len(body) >= 256 else (None, None)
        out = []
        for k, hz in enumerate(places):
            rng = ranges[k] if k < len(ranges) else None
            if freqs is None or not isinstance(rng, (list, tuple)) or len(rng) != 2:
                out.append(None)
                continue
            found = _peak_in(freqs, db, float(rng[0]), float(rng[1]))
            out.append(None if found is None or found[2] else round(found[0], 2))
        return out
    ranges = [parse_range(r) or (None, None) for r in (want.get("range") or [])]
    expect = [math.sqrt(r[0] * r[1]) if r[0] and r[1] else None for r in ranges] + [None] * len(places)
    return [_round(_ring_time(mono[a:b], fs, float(hz), e), 3) for hz, e in zip(places, expect)]


def _ring_time(x: np.ndarray, fs: float, hz: float, expect: float | None = None) -> float | None:
    """Seconds for the partial at hz to fall 60 dB: x through a narrow band around hz (a
    Gaussian in frequency, 1 % of hz wide or 3 Hz, and never narrower than twice the width
    of a partial that rings `expect` seconds, the middle of the check's range: so the band
    does not slow its decay, nor take in much of its neighbours), its envelope, and
    a line through its level from RING_FIT_DB[0] to RING_FIT_DB[1] under the top (or to
    the window's end)."""
    if len(x) < 1024 or hz <= 0 or hz >= fs / 2:
        return None
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / fs)
    own = 2 * math.log(1000.0) / (math.pi * expect) if expect and expect > 0 else 0.0     # 2 f / Q
    band = np.exp(-0.5 * ((f - hz) / max(0.01 * hz, 3.0, own)) ** 2)
    env = np.abs(signal.hilbert(np.fft.irfft(spec * band, len(x))))
    db = 20 * np.log10(env + 1e-20)
    top = int(db.argmax())
    after = np.arange(len(db)) > top
    start = np.flatnonzero((db < db[top] - RING_FIT_DB[0]) & after)
    if not len(start):
        return None
    a = int(start[0])
    tail = np.flatnonzero((db < db[top] - RING_FIT_DB[1]) & (np.arange(len(db)) > a))
    b = int(tail[0]) if len(tail) else len(db)
    if b - a < int(0.01 * fs):
        return None
    slope = float(np.polyfit(np.arange(a, b) / fs, db[a:b], 1)[0])
    return -60.0 / slope if slope < 0 else None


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
             sweep_ccs: Iterable[int] = SWEEP_CCS, return_audio: bool = False, check: dict | None = None,
             macro_measures: dict | None = None, **render_options: Any):
    """Play the phrase on the twin and measure it.

    Returns measure()'s numbers, plus twin (the twin's report), over_full_scale
    (modules inside the patch whose output passed full scale), snapshot (the phrase
    rendered without the CC snapshot must differ: if it does not, the CCs would not reach
    the patch) and, per macro, a sweep: the first note of play, held as long as play
    holds it (SWEEP_HOLD_S to SWEEP_MAX_HOLD_S), under each CC value in sweep_ccs (its
    centroid from half the note up), the measure the macro owns (macro_measures, then
    MACRO_MEASURES, or the one that moved most), its values, whether it moved, whether
    it moved one way (held only for a measure the macro is named for: the one that moved
    most need not be the macro's own), and whether there is sound at both ends. A
    repeat measure (Variation) plays the note twice. macros: the spec's or the compiler
    report's macro list (each with name and cc). check: a builder's check, for the
    measures it gives places for (measure()), on this render and, for names that start
    'without_snapshot.', on the render without the snapshot. macro_measures: a builder's
    {macro name: {"measure": name, "as_cc_rises": "up" or "down"}}. render_options go to
    zoia_twin.render (seed, free_running, and the like). return_audio: (result, audio)
    instead of result.
    """
    from . import zoia_twin
    fs = zoia_twin.FS
    play = [list(p) if not isinstance(p, dict) else p for p in play]
    snapshot = {int(cc): int(v) for cc, v in (cc_snapshot or {}).items()}     # a record read back from JSON has "20"
    audio, report = zoia_twin.render(patch, notes=play, cc_snapshot=snapshot or None, **render_options)
    result = measure(audio, fs, play, check=check)
    result["twin"] = report.as_dict()
    result["over_full_scale"] = list(report.over_full_scale)
    if snapshot:
        options = {k: v for k, v in render_options.items() if k not in ("seconds", "tail")}
        seconds = min(len(audio) / fs, PROOF_MAX_S)
        bare, _ = zoia_twin.render(patch, notes=play, cc_snapshot=None, seconds=seconds, **options)
        result["snapshot"], result["without_snapshot"] = _snapshot_proof(audio, bare, fs, play, result, check)
    else:
        result["snapshot"] = {"passes": None, "why": "no CC snapshot: nothing to prove"}
    sweeps = []
    first = _rows(play)[0]
    for mac in macros or ():
        sweeps.append(_sweep(zoia_twin, patch, snapshot, mac, first, tuple(sweep_ccs), render_options,
                             (macro_measures or {}).get(str(mac.get("name", "")))))
    result["macros"] = sweeps
    return (result, audio) if return_audio else result


def _snapshot_proof(with_snapshot: np.ndarray, without: np.ndarray, fs: float, play: list, measured: dict,
                    check: dict | None = None) -> tuple[dict, dict]:
    """(the proof, measure()'s numbers for the render without the snapshot)."""
    n = min(len(with_snapshot), len(without))
    a, b = with_snapshot[:n], without[:n]
    energy = float(np.sum(np.square(a)))
    diff = float(np.sum(np.square(a - b)))
    differs_db = round(10 * math.log10(diff / energy), 1) if energy > 0 and diff > 0 else -math.inf
    bare_check = {k[len(WITHOUT_SNAPSHOT):]: v for k, v in (check or {}).items() if k.startswith(WITHOUT_SNAPSHOT)}
    bare = measure(without, fs, play, check=bare_check)
    first_with, first_without = measured["notes"][0], bare["notes"][0]
    out: dict[str, Any] = {"passes": bool(differs_db > SNAPSHOT_DIFFERS_DB), "difference_db": differs_db}
    cw, cb = first_with.get("centroid_hz"), first_without.get("centroid_hz")
    if cw and cb:
        out["centroid_octaves"] = round(math.log2(cw / cb), 2)       # how much brighter the snapshot makes it
    pw, pb = first_with.get("peak_dbfs"), first_without.get("peak_dbfs")
    if pw is not None and pb is not None:
        out["peak_db"] = round(pw - pb, 1)
    out["without"] = {k: first_without.get(k) for k in ("peak_dbfs", "centroid_hz", "attack_ms", "tail_ms")}
    return out, bare


def _centroid_above(x: np.ndarray, fs: float, lo: float) -> float | None:
    """The power-weighted centroid from lo (half the note) to 20 kHz: what drifts under
    the note (through-zero FM at 1:1 leaves a slow offset) is left out."""
    if len(x) < 256 or not np.any(x):
        return None
    size = 1 << int(math.ceil(math.log2(len(x))))
    power = np.abs(np.fft.rfft((x - x.mean()) * np.hanning(len(x)), size)) ** 2
    freqs = np.fft.rfftfreq(size, 1 / fs)
    keep = (freqs >= max(lo, 20.0)) & (freqs <= min(20000.0, fs * 0.49))
    total = float(power[keep].sum())
    return float((freqs[keep] * power[keep]).sum() / total) if total > 0 else None


def _overtones_db(x: np.ndarray, fs: float, f0: float) -> float | None:
    """The energy from OVERTONE_FROM x f0 to 20 kHz against the energy within a
    semitone of f0 (dB): how much of a sound is above its note."""
    if len(x) < 256 or not np.any(x):
        return None
    size = 1 << int(math.ceil(math.log2(len(x) * 4)))
    power = np.abs(np.fft.rfft((x - x.mean()) * np.hanning(len(x)), size)) ** 2
    freqs = np.fft.rfftfreq(size, 1 / fs)
    fundamental = float(power[(freqs > f0 * 2 ** (-1 / 12)) & (freqs < f0 * 2 ** (1 / 12))].sum())
    above = float(power[(freqs >= f0 * OVERTONE_FROM) & (freqs <= min(20000.0, fs * 0.49))].sum())
    if fundamental <= 0 or above <= 0:
        return None
    return round(10 * math.log10(above / fundamental), 1)


def _held(audio: np.ndarray, fs: float, row: dict, repeat: bool = False) -> dict:
    """The measures of one held note (twice, with repeat), for a macro sweep. A note that
    falls 20 dB while held is struck: its overtones_db is read over its first STRIKE_S
    (the sweep reads it when the whole note's centroid does not move)."""
    hits = [[row["note"], row["velocity"], row["start"], row["length"]]]
    if repeat:
        hits.append([row["note"], row["velocity"], row["start"] + row["length"] + SWEEP_REPEAT_GAP_S, row["length"]])
    m = measure(audio, fs, hits)
    note = m["notes"][0]
    out = {k: note.get(k) for k in ("peak_dbfs", "attack_ms", "decay_to_minus_20_db_ms", "tail_ms")}
    out.update({k: m.get(k) for k in _REPEAT_MEASURES})
    mono = _mono(audio)
    a, off = int(row["start"] * fs), int((row["start"] + row["length"]) * fs)
    held, after = mono[a:off], mono[off:off + int(0.5 * fs)]
    rms_held = math.sqrt(float(np.mean(np.square(held)))) if len(held) else 0.0
    rms_after = math.sqrt(float(np.mean(np.square(after)))) if len(after) else 0.0
    out["after_off_db"] = round(20 * math.log10(max(rms_after, 1e-9) / rms_held), 1) if rms_held > 0 else None
    f0 = note.get("pitch_hz") or note_hz(row["note"])
    out["centroid_hz"] = _round(_centroid_above(held, fs, f0 / 2), 0)
    out["resonance_db"] = _resonance(held[len(held) // 4:], fs, f0)
    out["harmonics_db"] = _harmonic_levels(held[len(held) // 4:], fs, f0)
    out["width_db"] = _width_db(audio[a:off]) if audio.ndim == 2 else None
    decay = note.get("decay_to_minus_20_db_ms")
    out["struck"] = decay is not None and decay < row["length"] * 1000
    out["overtones_db"] = _overtones_db(held[:int(STRIKE_S * fs)] if out["struck"] else held, fs, f0)
    return out


def _bright_ms(audio: np.ndarray, fs: float, row: dict) -> float | None:
    """How long a held note's brightness takes to settle: from where its overtones_db
    (over slices of BRIGHT_PERIODS of the note, a quarter of one apart) is highest to where
    it first comes within BRIGHT_SETTLED_DB of where the note ends (ms). 0 when it never
    stood that far over its end (an envelope too fast to see); None when it is still
    falling at the note-off (longer than the note). For an index or filter envelope's
    decay, where the held note's centroid can read the timbre the decay leaves rather than
    how long it took: an FM pair at 1:1 sustains brighter or darker by the phase the decay
    leaves between them ('metal bass': centroid 51, 44, 43, 66, 93 Hz over its Index decay)."""
    mono = _mono(audio)
    f0 = note_hz(row["note"])
    a, off = int(row["start"] * fs), int((row["start"] + row["length"]) * fs)
    size = int(min(max(BRIGHT_PERIODS / f0, 0.02), 0.1) * fs)
    hop = max(size // 4, 1)
    starts = range(a, off - size + 1, hop)
    rms = [float(np.sqrt(np.mean(np.square(mono[i:i + size])))) for i in starts]
    loud = max(rms, default=0.0) * 10 ** (-BRIGHT_AUDIBLE_DB / 20)
    # read only while the note is audible: a note that dies while held (a one-shot) ends where it does
    trace = [_overtones_db(mono[i:i + size], fs, f0) if r > loud else None for i, r in zip(starts, rms)]
    last = max((i for i, v in enumerate(trace) if v is not None), default=-1)
    trace = trace[:last + 1]
    known = [(i, v) for i, v in enumerate(trace) if v is not None]
    if len(known) < 8:
        return None
    end = float(np.mean([v for _, v in known[-3:]]))
    top_i, top = max(known, key=lambda iv: iv[1])
    if top - end <= BRIGHT_SETTLED_DB:
        return 0.0
    # still falling: a line through the second half of the reading drops more over the last quarter
    # than BRIGHT_LATE_SHARE of the whole fall (a line, so a beating pair's wobble does not count)
    half = [(i, v) for i, v in known if i >= len(trace) / 2]
    if len(half) >= 4:
        slope = float(np.polyfit([i for i, _ in half], [v for _, v in half], 1)[0])
        if -slope * len(trace) / 4 > max(BRIGHT_LATE_MIN_DB, BRIGHT_LATE_SHARE * (top - end)):
            return None
    settled = next((i for i, v in known if i > top_i and v <= end + BRIGHT_SETTLED_DB), None)
    if settled is None:
        return None
    return round((settled - top_i) * hop / fs * 1000.0, 1)


def _harmonic_levels(x: np.ndarray, fs: float, f0: float) -> list[float] | None:
    """Harmonics 2-16 against the fundamental (dB), for resonance_rise_db."""
    if len(x) < 2048 or not np.any(x):
        return None
    try:
        return zp.harmonics(x, fs, f0, 16)
    except ZeroDivisionError:
        return None


def _resonance_rise(rows: list[dict]) -> None:
    """resonance_rise_db in each sweep row: the most any harmonic (one within
    RISE_FLOOR_DB of the fundamental at the sweep's first value) rose against that first
    value. A resonant filter lifts every harmonic near its cutoff more as its Q rises, so
    this goes one way where resonance_db (the highest harmonic over a line through them
    all) need not: a narrow peak can fall between two harmonics."""
    base = rows[0].get("harmonics_db") if rows else None
    for r in rows:
        now = r.get("harmonics_db")
        if base is None or now is None:
            r["resonance_rise_db"] = None
            continue
        rises = [b2 - b1 for b1, b2 in zip(base, now) if b1 > -RISE_FLOOR_DB]
        r["resonance_rise_db"] = round(max(rises), 1) if rises else None


def _width_db(frames: np.ndarray) -> float | None:
    """The side (left minus right) against the mid while a note is held, dB: how far a
    chorus or a pan has pulled the sides apart. WIDTH_FLOOR_DB for a mono sound. Read for
    a macro that names it (a chorus's mix), not among the measures a sweep picks from."""
    if frames.ndim != 2 or frames.shape[1] < 2 or not len(frames):
        return None
    mid = float(np.mean(np.square(frames[:, 0] + frames[:, 1])))
    side = float(np.mean(np.square(frames[:, 0] - frames[:, 1])))
    if mid <= 0:
        return None
    return round(max(10 * math.log10(side / mid) if side > 0 else WIDTH_FLOOR_DB, WIDTH_FLOOR_DB), 1)


def _resonance(x: np.ndarray, fs: float, f0: float) -> float | None:
    """How far the loudest harmonic stands over a straight line (dB against log
    harmonic number) through harmonics 1-16: a resonant filter's peak on a held note."""
    if len(x) < 2048 or not np.any(x):
        return None
    try:
        levels = [0.0] + zp.harmonics(x, fs, f0, 16)
    except ZeroDivisionError:            # nothing at the fundamental: a note that has died away
        return None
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


def _which_way(values: list[float]) -> str | None:
    """'up' or 'down': where the last value lies against the first."""
    first = next((v for v in values if not math.isnan(v)), None)
    last = next((v for v in reversed(values) if not math.isnan(v)), None)
    if first is None or last is None or first == last:
        return None
    return "up" if last > first else "down"


def _sweep_result(name: str, cc: int, rows: list[dict], ccs: tuple[int, ...], owned: str | None, named: bool,
                  candidates: Iterable[str], want_way: str | None = None) -> dict:
    """A sweep's verdict from the measures read at each CC value: the owned measure (or
    the candidate that moved most), whether it moved, one way (only held for a named
    measure), the way the builder said (want_way) and sound at both ends."""
    def series(m: str) -> list[float]:
        # a time that ran past the render is longer than any it read: infinite, for the order
        return [(math.inf if m.endswith("_ms") else math.nan) if r.get(m) is None else float(r[m]) for r in rows]
    if owned is None:
        owned = max(candidates, key=lambda m: _scale(m, [v for v in series(m) if not math.isnan(v)]))
    values = series(owned)
    moved_by = _scale(owned, values)
    moved = moved_by >= (0.5 / 6 if owned.endswith("_db") or owned.endswith("_dbfs") else 0.07) or (
        any(math.isinf(v) for v in values) and not all(math.isinf(v) for v in values))
    one_way = bool(moved and not any(math.isnan(v) for v in values) and _one_way(values))
    peaks = [r.get("peak_dbfs") for r in rows]
    out = {"name": name, "cc": cc, "measure": owned, "by_name": named,
           "values": [{"cc": c, owned: rows[i].get(owned)} for i, c in enumerate(ccs)],
           "moved": bool(moved), "one_way": one_way if named else None,
           "sound_at_both_ends": all(p is not None and p > -60 for p in (peaks[0], peaks[-1]))}
    if want_way:
        went = _which_way(values)
        out["as_cc_rises"] = want_way
        out["went"] = went
    return out


def _sweep(zoia_twin: Any, patch: Any, snapshot: dict, mac: dict, first: dict, ccs: tuple[int, ...],
           render_options: dict, builder: dict | None = None) -> dict:
    name, cc = str(mac.get("name", "")), int(mac["cc"])
    owned = (builder or {}).get("measure") or next((m for word, m in MACRO_MEASURES if word in name.lower()), None)
    named = owned is not None
    repeat = owned in _REPEAT_MEASURES
    hold = min(max(SWEEP_HOLD_S, first["length"]), SWEEP_MAX_HOLD_S)
    row = {"note": first["note"], "velocity": first["velocity"], "start": 0.05, "length": hold}
    hits = [[row["note"], row["velocity"], row["start"], hold]]
    seconds = row["start"] + hold + SWEEP_TAIL_S
    if repeat:
        hits.append([row["note"], row["velocity"], row["start"] + hold + SWEEP_REPEAT_GAP_S, hold])
        seconds += hold + SWEEP_REPEAT_GAP_S
    options = {k: v for k, v in render_options.items() if k not in ("seconds", "tail")}
    rows = []
    for value in ccs:
        audio, _ = zoia_twin.render(patch, notes=hits, cc_snapshot={**snapshot, cc: int(value)}, seconds=seconds,
                                    **options)
        rows.append(_held(audio, zoia_twin.FS, row, repeat))
        if owned == "bright_ms":
            rows[-1]["bright_ms"] = _bright_ms(audio, zoia_twin.FS, row)
    if owned == "resonance_rise_db":
        _resonance_rise(rows)
    want = (builder or {}).get("as_cc_rises")
    found = _sweep_result(name, cc, rows, ccs, owned, named, _HELD_MEASURES, want)
    if owned == "centroid_hz" and not found["moved"] and any(r["struck"] for r in rows):
        # a struck sound's ring (its fundamental, long after the strike) hides a brightness that is all in the
        # strike: read it there. Only then: a filter envelope's pluck shows in the whole note's centroid
        found = _sweep_result(name, cc, rows, ccs, "overtones_db", named, _HELD_MEASURES, want)
    return found


def audition_effect(patch: Any, cc_snapshot: dict | None, audio_in: Any, measure_with, macros: Iterable[dict] | None = None,
                    macro_measures: dict | None = None, inputs: dict | None = None,
                    sweep_ccs: Iterable[int] = SWEEP_CCS, return_audio: bool = False, **render_options: Any):
    """audition() for a patch that processes audio: audio_in (mono or (samples, 2) at
    48 kHz) plays into its inputs, and measure_with(dry, wet) gives the numbers (a
    builder's own measure, in its check's names). Returns those numbers, twin,
    over_full_scale, the snapshot proof (the take without the snapshot must differ) and
    a sweep per macro of the measure macro_measures gives it ({name: {"measure": ...,
    "as_cc_rises": "up" or "down"}}), or the one that moved most. inputs: {macro name:
    another input for that macro's sweep}. render_options go to zoia_twin.render; with
    no seconds, it renders the input and `tail`."""
    from . import zoia_twin
    fs = zoia_twin.FS
    snapshot = {int(cc): int(v) for cc, v in (cc_snapshot or {}).items()}
    wet, report = zoia_twin.render(patch, cc_snapshot=snapshot or None, audio_in=audio_in, **render_options)
    result = dict(measure_with(audio_in, wet))
    result["twin"] = report.as_dict()
    result["over_full_scale"] = list(report.over_full_scale)
    if snapshot:
        bare, _ = zoia_twin.render(patch, cc_snapshot=None, audio_in=audio_in, **render_options)
        n = min(len(wet), len(bare))
        energy, diff = float(np.sum(np.square(wet[:n]))), float(np.sum(np.square(wet[:n] - bare[:n])))
        differs_db = round(10 * math.log10(diff / energy), 1) if energy > 0 and diff > 0 else -math.inf
        without = measure_with(audio_in, bare)
        result["snapshot"] = {"passes": bool(differs_db > SNAPSHOT_DIFFERS_DB), "difference_db": differs_db,
                              "without": {k: without.get(k) for k in ("take_peak_dbfs", "level_change_db", "centroid_hz")}}
    else:
        result["snapshot"] = {"passes": None, "why": "no CC snapshot: nothing to prove"}
    sweeps = []
    for mac in macros or ():
        name, cc = str(mac.get("name", "")), int(mac["cc"])
        given = (macro_measures or {}).get(name) or {}
        owned = given.get("measure") or next((m for word, m in MACRO_MEASURES if word in name.lower()), None)
        dry = (inputs or {}).get(name, audio_in)
        rows = []
        for value in sweep_ccs:
            out, _ = zoia_twin.render(patch, cc_snapshot={**snapshot, cc: int(value)}, audio_in=dry, **render_options)
            m = measure_with(dry, out)
            rows.append({**m, "peak_dbfs": m.get("take_peak_dbfs")})
        numeric = [k for k, v in rows[0].items() if isinstance(v, (int, float)) and not isinstance(v, bool) and k != "fs"]
        sweeps.append(_sweep_result(name, cc, rows, tuple(sweep_ccs), owned, owned is not None, numeric,
                                    given.get("as_cc_rises")))
    result["macros"] = sweeps
    return (result, wet) if return_audio else result


# -------------------------------------------------------------------------------- judge

_NUM = r"[-+]?\d+(?:\.\d+)?"


def parse_range(want: Any) -> tuple[float | None, float | None] | None:
    """A check's range as (low, high), either None for open; None when it is a
    description for a person ('falls within each note'), not a range.

    Takes [low, high], {"min": .., "max": ..}, a number (that value), True/False, and
    text: 'under 15', 'below -70', 'over 3', 'above -12', 'at least 2', 'at most 5',
    'within 5' (-5 to 5), '250-900', '-14 to -6', 'none' (0, also 'none: why' or
    'none (why)'). Words after the range ('(darker for dub)', 'ms') are ignored."""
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
    if s in ("none", "no", "zero", "0") or re.match(r"none\s*[:(]", s):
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
    1000; 'cents_off@C4' is cents_off at C4 only ('@first' is the first note, '@#3' the
    fourth of the phrase as written)."""
    base, _, scope = name.partition("@")
    base = base.strip()
    key = base.lower()
    if key in SECONDS:
        return SECONDS[key], 0.001, scope or None
    return ALIASES.get(key, base), 1.0, scope or None


def _values(measured: dict, name: str) -> list[tuple[str, float | None]] | None:
    """The values a check's name points at, with where each was read; None when the
    judge has no such measure. A list measure (over_full_scale) is judged by its length;
    a name that starts 'without_snapshot.' is read on audition()'s render without it."""
    if name.startswith(WITHOUT_SNAPSHOT):
        bare = measured.get("without_snapshot")
        found = _values(bare, name[len(WITHOUT_SNAPSHOT):]) if isinstance(bare, dict) else None
        return None if found is None else [(f"{where}, without the snapshot", v) for where, v in found]
    measure_name, scale, scope = _resolve(name)
    notes = measured.get("notes") or []
    if measure_name in NOTE_MEASURES and notes:
        chosen = _scoped(notes, scope)
        if chosen is None:
            return None
        if not chosen:
            return [(f"{scope} (not in play)", None)]
        return [(f"{n['name']} at {n['start_s']:g} s", None if n.get(measure_name) is None
                 else n[measure_name] * scale) for n in chosen]
    if measure_name in measured and isinstance(measured[measure_name], list) and measure_name in TAKE_MEASURES:
        return [("the patch", float(len(measured[measure_name])))]
    if measure_name in measured and not isinstance(measured[measure_name], (list, dict)):
        v = measured[measure_name]
        return [("the take", None if v is None else float(v) * scale)]
    return None


def _judge_places(measured: dict, name: str, want: dict) -> list[str]:
    """The lines for a check that gives places ({"at_s" or "hz": [...], "range": [...]}),
    against the list measure() read for it."""
    target, label = measured, name
    if name.startswith(WITHOUT_SNAPSHOT):
        target, label = measured.get("without_snapshot") or {}, name
        name = name[len(WITHOUT_SNAPSHOT):]
    base = name.partition("@")[0].strip()
    param = PARAM_MEASURES.get(base)
    got = target.get(name) if isinstance(target, dict) else None
    if param is None or not isinstance(got, list):
        return [f"{label}: not judged, the judge has no measure by that name at the places given "
                f"(it reads {', '.join(f'{k} at {v}' for k, v in PARAM_MEASURES.items())})"]
    unit = "s" if param == "at_s" else "Hz"
    misses, unread = [], []
    for place, rng, v in zip(want[param], want["range"], got):
        r = parse_range(rng)
        if r is None:
            continue
        where = f"{place:g} {unit}"
        if v is None:
            unread.append(f"{where} (the check is {_range_text(*r)})")
        elif not _inside(v, *r):
            misses.append(f"{v:g} at {where} (the check is {_range_text(*r)})")
    lines = []
    if misses:
        lines.append(f"{label} is {', '.join(misses)}")
    if unread:
        lines.append(f"{label}: could not be measured at {', '.join(unread)}")
    return lines


def judge(measured: dict, check: dict | None = None, defaults: bool = True) -> list[str]:
    """One plain line per miss: measure()'s or audition()'s numbers against a builder's
    check (notes["check"]: ranges by name, as parse_range reads them), with
    ANY_VOICE_CHECK under it unless defaults=False. An empty list is a pass.

    A per-note measure is held at every note ('cents_off@C4' at one, '@first' at the
    first, '@#3' at the fourth of the phrase as written). A PARAM_MEASURES check gives
    its places and a range for each ({"at_s": [0.04, 0.9], "range": [[2, 3], [1, 1.5]]}),
    read by measure(check=). A name that starts 'without_snapshot.' is read on
    audition()'s render without the CC snapshot. A check that is a description for a
    person, not a range, is skipped; any other shape is a line. A range on a name the
    judge does not measure, or a value it could not read, is a line too, so a misspelt
    check never passes quietly. From audition() it also reports a snapshot that changed
    nothing, a macro that did not move its measure (one way, for the measure it is named
    for; the way its builder said) or went silent at one end, and modules over full
    scale inside the patch."""
    lines: list[str] = []
    rules: dict[str, Any] = {}
    if defaults:
        rules.update(ANY_VOICE_CHECK)
    rules.update(check or {})
    for name, want in rules.items():
        if _param_check(want):
            lines += _judge_places(measured, name, want)
            continue
        rng = parse_range(want)
        if rng is None:
            if isinstance(want, (dict, list, tuple)):
                lines.append(f"{name}: not judged, a check is a range, a description, or places with a range each "
                             f"({{'at_s' or 'hz': [...], 'range': [...]}})")
            continue
        lo, hi = rng
        found = _values(measured, name)
        is_default = defaults and name in ANY_VOICE_CHECK and (check is None or name not in check)
        if found is None:
            if name == "over_full_scale" and name not in measured:
                continue            # the twin's report gives it (audition does); a measure alone cannot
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
        elif m["one_way"] is False:
            lines.append(f"{what}: {m['measure']} did not move one way ({values})")
        elif m.get("as_cc_rises") and m.get("went") and m["went"] != m["as_cc_rises"]:
            lines.append(f"{what}: {m['measure']} went {m['went']} as the CC rose; its builder says "
                         f"{m['as_cc_rises']} ({values})")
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
