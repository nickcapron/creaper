"""Sound effects for games and apps: every region of a project becomes its own file,
named after the region (shot_01, shot_02 ...), in one render pass. One-shots come out
mono by default, trimmed so the sound starts within a millisecond of the file start,
DC-free and peak-normalised; loops (crowd beds, room tones, engine hums) are made
seamless by crossfading the sound that follows the region into its start."""

from __future__ import annotations

import fnmatch
import math
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
import soundfile as sf
from pydantic import Field
from scipy import signal

from . import analysis, export_tools  # export_tools as the module, not its names: it may still be loading (circular import)
from .server import call, confirm_with_user, tool

HEAD_FLOOR_DB = -50.0      # below the peak: where a sound "starts"
PREROLL_MS = 1.0           # kept before the start, faded in so it can't click
TAIL_FLOOR_DB = -80.0      # below the peak: a tail this quiet has died away
CUT_TAIL_DB = -50.0        # a region ending louder than this (re peak) cuts the sound off: its end is faded
# A real game's own one-shots end 49-57 dB under their peak. An end faded over 24 ms from
# 40-50 dB down isn't heard as a cut, so it is faded and reported on the file, not a problem.
# Louder than this, the sound is audibly stopped short (a game sound job, 2026-11-25, had ends at 15-39).
AUDIBLE_CUT_DB = -40.0
NOISE_WINDOW_S = 0.01      # hiss is measured as the peak of 10 ms stretches
NOISE_MARGIN_DB = 9.0      # a recorded sound ends where it sinks to this far over the hiss
NOISE_MAX_DBFS = -60.0     # a quietest stretch louder than this is sound, not a recording's hiss
NOISE_FADE_MS = 20.0       # the fade that ends a recorded sound (hiss that stops dead ticks)
HISSY_DB = 45.0            # hiss closer than this under a sound's peak is heard once it's normalised


def to_channels(audio: np.ndarray, channels: Literal["mono", "stereo"]) -> np.ndarray:
    a = np.asarray(audio, dtype=float)
    if a.ndim == 1:
        a = a[:, None]
    if channels == "mono":
        return a.mean(axis=1, keepdims=True)
    return a if a.shape[1] >= 2 else np.repeat(a, 2, axis=1)


DC_HIGHPASS_HZ = 15.0
SILENCE_DBFS = -96.0       # the floor of 24-bit audio: anything quieter counts as silence


def remove_dc(audio: np.ndarray, fs: int = 44100) -> np.ndarray:
    """Removes DC, including an offset that only lingers at the end (a low sine's
    residue): subtracting the average missed that and kept a near-silent tail. A
    gentle high-pass under the audible range does it; a causal one, since a zero-phase
    filter smears energy before the transient and spoils the head trim."""
    a = audio - audio.mean(axis=0, keepdims=True)
    if len(a) < int(0.1 * fs):
        return a
    sos = signal.butter(2, DC_HIGHPASS_HZ, btype="highpass", fs=fs, output="sos")
    return signal.sosfilt(sos, a, axis=0)


def _level_db(audio: np.ndarray) -> np.ndarray:
    return 20 * np.log10(np.abs(audio).max(axis=1) + 1e-12)


def noise_floor_db(audio: np.ndarray, fs: int) -> float | None:
    """The hiss under a recording (a hardware synth through an interface), dBFS: the
    level of its quietest stretches. None when those are digital silence (plugins), or
    when nothing in the audio is quiet enough to be the gaps between sounds. Measured
    2026-11-16 on microKORG prints: about -86 dBFS, 58-75 dB under the sounds, so a
    tail trim waiting for 80 dB under the peak never came, and a 0.1 s blip would have
    been exported as 1.1 s of hiss."""
    level = _level_db(audio)
    n = max(1, int(NOISE_WINDOW_S * fs))
    if len(level) < 20 * n:
        return None
    windows = level[: len(level) // n * n].reshape(-1, n).max(axis=1)
    quiet = np.sort(windows)[: max(1, len(windows) // 20)]
    floor = float(np.median(quiet))
    if floor <= SILENCE_DBFS or floor > NOISE_MAX_DBFS or floor > windows.max() - 40:
        return None
    return floor


def trim_head(audio: np.ndarray, fs: int, floor_db: float = HEAD_FLOOR_DB, preroll_ms: float = PREROLL_MS,
              noise_db: float | None = None) -> tuple[np.ndarray, float]:
    """Cuts the silence before the sound so it starts within `preroll_ms` of the file
    start (fading that sliver in). Returns the audio and how much was cut (ms). With
    `noise_db` (a recording's hiss) the sound starts where it rises clear of the hiss."""
    level = _level_db(audio)
    floor = level.max() + floor_db
    if noise_db is not None:
        floor = max(floor, noise_db + NOISE_MARGIN_DB)
    loud = np.nonzero(level > floor)[0]
    if not len(loud):
        return audio, 0.0
    start = max(0, int(loud[0] - preroll_ms / 1000 * fs))
    out = audio[start:].copy()
    ramp = int(loud[0] - start)
    if ramp > 1:
        out[:ramp] *= np.linspace(0, 1, ramp)[:, None]
    return out, start / fs * 1000


def tail_state(audio: np.ndarray, noise_db: float | None = None) -> dict:
    """Whether the sound has died away by the end (its last 10 ms well under the peak,
    or down in the recording's hiss)."""
    level = _level_db(audio)
    end = level[-max(1, len(level) // 100):].max()
    below = round(float(level.max() - end), 1)
    in_hiss = noise_db is not None and end <= noise_db + NOISE_MARGIN_DB
    cut = below < -CUT_TAIL_DB and not in_hiss
    return {"end_db_below_peak": below, "cut_off": cut, "audible": cut and below < -AUDIBLE_CUT_DB}


def trim_tail(audio: np.ndarray, floor_db: float = TAIL_FLOOR_DB, noise_db: float | None = None,
              fs: int = 44100) -> np.ndarray:
    """Drops the silence after the sound has died away: everything after the last
    moment above floor_db (re its peak) or above -96 dBFS, whichever is higher. A
    generator fading to "-100 dB" instead of true silence used to keep its tail.
    With `noise_db` (a recording's hiss) the sound ends where it sinks into the hiss,
    and its last 20 ms fade out, since hiss that stops dead is heard as a tick."""
    level = _level_db(audio)
    floor = max(level.max() + floor_db, SILENCE_DBFS)
    if noise_db is None or noise_db + NOISE_MARGIN_DB <= floor:
        loud = np.nonzero(level > floor)[0]
        return audio[: loud[-1] + 1] if len(loud) else audio
    loud = np.nonzero(level > noise_db + NOISE_MARGIN_DB)[0]
    if not len(loud):
        return audio
    out = audio[: loud[-1] + 1].copy()
    fade = min(int(NOISE_FADE_MS / 1000 * fs), len(out) // 4)
    if fade > 1:
        out[-fade:] *= (0.5 + 0.5 * np.cos(np.linspace(0, np.pi, fade)))[:, None]
    return out


SUB_HZ, BODY_HZ = 80.0, 300.0
SUB_ONLY_PCT, THIN_BODY_PCT = 90.0, 5.0


def low_end(audio: np.ndarray, fs: int) -> dict:
    """Where a one-shot's weight is: its energy below 80 Hz (sub) and at 80-300 Hz (body),
    as percentages of the whole. A boom that is 90% sub with under 5% body is a pitched
    sine: on a real game it was heard as cheap and fake, and small speakers can barely
    play it (a real game's first plugin artillery measured 96-97% / 2%; the rebuilt one
    the player liked, 80-84% / 7-16%). Its far-off blasts measure like the sine (95-97% /
    3-4%), dark on purpose, so the warning names that exception: no measure tried (tone
    against noise in the low end) told the two apart."""
    mono = np.asarray(audio, dtype=float).mean(axis=1) if np.ndim(audio) > 1 else np.asarray(audio, dtype=float)
    power = np.abs(np.fft.rfft(mono)) ** 2
    freqs = np.fft.rfftfreq(len(mono), 1 / fs)
    total = float(power.sum()) or 1e-20
    sub = 100 * float(power[freqs < SUB_HZ].sum()) / total
    body = 100 * float(power[(freqs >= SUB_HZ) & (freqs < BODY_HZ)].sum()) / total
    return {"sub_pct": round(sub, 1), "body_pct": round(body, 1),
            "pitched_sub": sub >= SUB_ONLY_PCT and body < THIN_BODY_PCT}


def hit_shape(audio: np.ndarray, fs: int) -> dict:
    """A one-shot's shape, to compare a new set against a game's own: brightness_hz (the
    spectral centroid of the whole file), attack_ms (from 30 dB under its peak to 3 dB under,
    in 1 ms steps) and decay_ms (from its peak until it stays 20 dB under: what a blueprint's
    decay means). A game sound job (2026-11-25) had only levels and low end from a folder."""
    mono = np.asarray(audio, dtype=float).mean(axis=1) if np.ndim(audio) > 1 else np.asarray(audio, dtype=float)
    n = max(1, fs // 1000)
    frames = mono[: len(mono) // n * n].reshape(-1, n)
    if not len(frames):
        return {}
    level = 10 * np.log10((frames ** 2).mean(axis=1) + 1e-20)
    top = int(np.argmax(level))
    start = int(np.flatnonzero(level[: top + 1] > level[top] - 30)[0])
    near = int(np.flatnonzero(level[start: top + 1] > level[top] - 3)[0]) + start
    loud = np.flatnonzero(level[top:] > level[top] - 20)
    spec = np.abs(np.fft.rfft(mono)) ** 2
    f = np.fft.rfftfreq(len(mono), 1 / fs)
    return {"brightness_hz": round(float((spec * f).sum() / (spec.sum() or 1e-20))),
            "attack_ms": near - start, "decay_ms": int(loud[-1]) + 1 if len(loud) else 0}


def texture(audio: np.ndarray, fs: int) -> dict:
    """What told a liked code-made battle set from one heard as 'Atari' (2026-11-26), beyond
    level and low end: high_pct and air_pct (energy above 2 kHz and 5 kHz: a hit that plays
    hundreds of times must not be hiss, nor a pure low tone), at_300ms_db and at_800ms_db (a
    50 ms window there against the loudest 50 ms: a boom that holds near its peak against a
    burst with one decay; None when the file is shorter), lr_alike (correlation of left and
    right, 1 = mono, None for mono files: the liked tails were 0.1-0.4, the rejected 0.45-0.8)
    and crest_db (peak over average)."""
    a = np.asarray(audio, dtype=float)
    a = a[:, None] if a.ndim == 1 else a
    mono = a.mean(axis=1)
    if not len(mono):
        return {}
    power = np.abs(np.fft.rfft(mono)) ** 2
    freqs = np.fft.rfftfreq(len(mono), 1 / fs)
    total = float(power.sum()) or 1e-20
    w = max(1, int(0.05 * fs))
    frames = mono[: len(mono) // w * w].reshape(-1, w)
    level = 10 * np.log10((frames ** 2).mean(axis=1) + 1e-20) if len(frames) else np.array([-200.0])
    top = float(level.max())

    def at(seconds):
        k = int(seconds * fs) // w
        return round(float(level[k]) - top, 1) if k < len(level) else None
    lr = None
    if a.shape[1] > 1 and a[:, 0].std() > 0 and a[:, 1].std() > 0:
        lr = round(float(np.corrcoef(a[:, 0], a[:, 1])[0, 1]), 2)
    rms = float(np.sqrt((mono ** 2).mean()))
    return {"high_pct": round(100 * float(power[freqs >= 2000].sum()) / total, 1),
            "air_pct": round(100 * float(power[freqs >= 5000].sum()) / total, 1),
            "at_300ms_db": at(0.3), "at_800ms_db": at(0.8), "lr_alike": lr,
            "crest_db": round(20 * math.log10(float(np.abs(mono).max()) / rms), 1) if rms > 0 else None}


COMPACT_OVER = 20          # export_regions replies (12,600 characters a call on a 61-file set) shrink past this
COMPACT_KEYS = ("file", "loudest_300ms_lu", "peak_dbfs", "limited_db", "length_s", "tail_cut_off", "pitched_sub")
LOUD_WINDOW_S = 0.3        # a one-shot's level: its loudest 300 ms
END_FADE_MS = 24.0         # the fade on a sound its region cuts off (Fable added 24 ms by hand)
HEAVY_LIMIT_DB = 6.0       # more limiting than this to reach a loudness flattens the hit
MAX_LIMIT_DB = 18.0        # and past this it stops trying: the sound is too short or spiky for the target
LIMIT_LOOKAHEAD_MS = 1.5
LIMIT_RELEASE_MS = 60.0


def loudest_300ms_lu(audio: np.ndarray, fs: int) -> float | None:
    """A one-shot's loudness as game audio levels it: the loudest 300 ms through the
    BS.1770 loudness curve (K-weighting), channels summed, in LUFS. The game's own
    sound tool levels by this; creaper's export only set peaks and analyze_sample's level_db
    is unweighted RMS from the onset, so Fable's set came out up to 3 dB off target
    (2026-11-24). This is the standard's filter (as engines' loudness meters use).
    That game's tool approximates it (a 38 Hz high-pass with Q 0.707 where
    the standard has 0.5) and reads low sounds louder: over the game's 84 files, 0.6 dB
    on average and up to 2.6 dB on booms, bolts and hits within 0.3 (Fable, 2026-11-25).
    Stereo reads 3 dB over the same sound in mono. None for silence or no audio."""
    a = np.asarray(audio, dtype=float)
    a = a[:, None] if a.ndim == 1 else a
    if a.shape[0] == 0:
        return None
    sos = analysis.k_weighting_sos(fs)
    power = sum(np.square(signal.sosfilt(sos, a[:, c])) for c in range(a.shape[1]))
    w = max(1, int(LOUD_WINDOW_S * fs))
    if len(power) <= w:
        mean = float(np.mean(power)) if len(power) else 0.0
    else:
        cs = np.concatenate([[0.0], np.cumsum(power)])
        mean = float(((cs[w:] - cs[:-w]) / w).max())
    return None if mean <= 1e-20 else round(-0.691 + 10 * math.log10(mean), 2)


def peak_limit(audio: np.ndarray, fs: int, ceiling_db: float) -> tuple[np.ndarray, float]:
    """Holds the peaks at the ceiling with a 1.5 ms look-ahead and a 60 ms release, so a
    sound can be made louder than its peak allows without clipping. Returns the audio and
    the deepest gain reduction (dB, 0 if none was needed)."""
    c = 10 ** (ceiling_db / 20)
    level = np.abs(audio).max(axis=1) if audio.ndim > 1 else np.abs(audio)
    need = np.minimum(1.0, c / np.maximum(level, 1e-12))
    if need.min() >= 1.0:
        return audio, 0.0
    la = max(1, int(LIMIT_LOOKAHEAD_MS / 1000 * fs))
    padded = np.concatenate([need, np.ones(la)])
    ahead = np.lib.stride_tricks.sliding_window_view(padded, la + 1).min(axis=1)[: len(need)]
    step = 1 - math.exp(-1 / (LIMIT_RELEASE_MS / 1000 * fs))
    g = np.empty_like(ahead)
    prev = 1.0
    for i, v in enumerate(ahead):          # down at once, back up slowly
        prev = v if v < prev else prev + (v - prev) * step
        g[i] = prev
    # smoothing over the look-ahead keeps every sample under its own limit: each value
    # averaged was the minimum of a window that included this sample
    g = np.convolve(np.concatenate([np.ones(la), g]), np.ones(la + 1) / (la + 1), mode="valid")[: len(g)]
    g = np.minimum(g, need)
    out = audio * (g[:, None] if audio.ndim > 1 else g)
    return out, round(float(-20 * math.log10(g.min())), 1)


def level_to(audio: np.ndarray, fs: int, target_lu: float, ceiling_db: float) -> tuple[np.ndarray, dict]:
    """Sets a one-shot's loudest 300 ms to target_lu with its peak held at ceiling_db,
    limiting when the target needs more than the peak allows, never more than
    MAX_LIMIT_DB. A target it can't reach is not forced: the sound is written with at
    most HEAVY_LIMIT_DB of limiting (the loudest that keeps its hit) and reported short.
    Returns the audio and what was done: gain_db, limited_db, the loudness reached."""
    now = loudest_300ms_lu(audio, fs)
    if now is None:
        return audio, {}
    peak = 20 * math.log10(float(np.abs(audio).max()))

    def gain_for(limit_db: float) -> float:   # the limiter's deepest cut is how far the raised peak passes the ceiling
        return ceiling_db + limit_db - peak

    most = gain_for(MAX_LIMIT_DB)
    gain = min(target_lu - now, most)
    for _ in range(6):                     # limiting takes some loudness back: aim again
        out, limited = peak_limit(audio * 10 ** (gain / 20), fs, ceiling_db)
        reached = loudest_300ms_lu(out, fs) or target_lu
        nxt = min(gain + target_lu - reached, most)
        if abs(reached - target_lu) < 0.05 or abs(nxt - gain) < 0.01:   # there, or held at the cap
            break
        gain = nxt
    reached = loudest_300ms_lu(out, fs)
    short = reached is not None and reached < target_lu - 0.5
    if short and gain > gain_for(HEAVY_LIMIT_DB):    # out of reach: don't crush it trying
        gain = gain_for(HEAVY_LIMIT_DB)
        out, limited = peak_limit(audio * 10 ** (gain / 20), fs, ceiling_db)
        reached = loudest_300ms_lu(out, fs)
    done = {"gain_db": round(gain, 1), "limited_db": limited, "loudest_300ms_lu": reached}
    if short and reached is not None:
        done["short_of_target_lu"] = round(target_lu - reached, 1)
    return out, done


def fade_end(audio: np.ndarray, fs: int, ms: float = END_FADE_MS) -> np.ndarray:
    n = min(int(ms / 1000 * fs), len(audio) // 4)
    if n < 2:
        return audio
    out = audio.copy()
    ramp = 0.5 + 0.5 * np.cos(np.linspace(0, np.pi, n))
    out[-n:] *= ramp[:, None] if out.ndim > 1 else ramp
    return out


def _target_for(name: str, loudness_lu: float | dict | None) -> float | None:
    """A region's loudness target: its exact name first, then the most specific pattern
    that matches (the longest), so {'hit_*': -15, 'hit_heavy': -12} gives hit_heavy -12."""
    if loudness_lu is None or isinstance(loudness_lu, (int, float)):
        return loudness_lu
    for key, lu in loudness_lu.items():
        if name.lower() == key.lower():
            return float(lu)
    hits = [(len(key), lu) for key, lu in loudness_lu.items() if _matches(name, [key])]
    return float(max(hits, key=lambda h: h[0])[1]) if hits else None


def _unmatched(names: list[str], loudness_lu: float | dict | None) -> list[str]:
    """The names or patterns in loudness_lu that no exported region matched (a typo)."""
    if not isinstance(loudness_lu, dict):
        return []
    return [key for key in loudness_lu
            if not any(n.lower() == key.lower() or _matches(n, [key]) for n in names)]


def normalize_peak(audio: np.ndarray, peak_db: float) -> tuple[np.ndarray, float]:
    peak = float(np.abs(audio).max())
    if peak <= 0:
        return audio, 0.0
    gain = 10 ** (peak_db / 20) / peak
    return audio * gain, 20 * math.log10(gain)


def make_loop(audio: np.ndarray, length: int, crossfade: int) -> np.ndarray:
    """A seamless loop `length` samples long from audio that runs `crossfade` samples
    past it: the sound after the loop point is faded into the loop's start (equal
    power), so the end flows straight back into the beginning with no fade or gap."""
    if len(audio) < length + crossfade:
        raise ValueError("the render is too short to crossfade the loop")
    loop = audio[:length].copy()
    t = np.linspace(0, np.pi / 2, crossfade)[:, None]
    loop[:crossfade] = audio[:crossfade] * np.sin(t) + audio[length:length + crossfade] * np.cos(t)
    return loop


def loop_seam_db(loop: np.ndarray) -> float:
    """The jump from the loop's last sample to its first, against the sound's typical
    sample-to-sample step (dB): about 0 or below is a natural continuation; a cut
    stands well above it (+10 dB and up is a click)."""
    jump = float(np.abs(loop[0] - loop[-1]).max())
    step = float(np.sqrt(np.mean(np.diff(loop, axis=0) ** 2))) + 1e-12
    return round(20 * math.log10(jump / step + 1e-12), 1)


def _matches(name: str, patterns: list[str] | None) -> bool:
    return any(fnmatch.fnmatch(name.lower(), p.lower()) for p in patterns or [])


@tool()
def export_regions(
    folder: Annotated[str, Field(description="Where the files go, e.g. a game's assets/audio/sfx folder")],
    regions: Annotated[list[str] | None, Field(description="Region names to export; default: every region")] = None,
    stereo: Annotated[list[str] | None, Field(description=(
        "Regions to keep stereo, by name or pattern ('crowd_*', 'organ_*', '*_room'); everything else is mono"))] = None,
    loops: Annotated[list[str] | None, Field(description=(
        "Regions that loop (by name or pattern, e.g. 'crowd_bed*', 'skate_stride'): made seamless by crossfading "
        "what follows the region into its start, so leave the sound running a little past the region's end"))] = None,
    cut_ends: Annotated[list[str] | None, Field(description=(
        "Regions meant to stop short (by name or pattern): their end is faded over 24 ms and not reported as a "
        "cut tail"))] = None,
    peak_db: Annotated[float | None, Field(le=0, description=(
        "Peak level for one-shots (loops keep their level). With loudness_lu, the ceiling the peaks are held "
        "under instead. None: keep the level the project gives (still held under -1 dBFS)"))] = -1.0,
    loudness_lu: Annotated[float | dict[str, float] | None, Field(description=(
        "Level one-shots by loudness, as games do: each file's loudest 300 ms, K-weighted (LUFS), set to this. "
        "One number for all, or by name or pattern, e.g. {'bolt_*': -14.5, 'hit_*': -15} (an exact name beats a "
        "pattern, a longer pattern a shorter); unlisted ones keep peak_db's normalising and are reported. Peaks "
        "stay under peak_db: a limiter holds them when the target needs it. A stereo file reads 3 dB louder "
        "than the same sound in mono"))] = None,
    sample_rate: Annotated[int, Field(description="e.g. 44100 or 48000")] = 44100,
    bit_depth: Annotated[Literal[16, 24, 32], Field(description="24 for game audio")] = 24,
    loop_crossfade_s: Annotated[float, Field(gt=0, le=5, description="Length of the loop seam's crossfade")] = 1.0,
    overwrite: bool = False,
) -> dict:
    """Exports each region of the project as its own file named after the region (for
    sound effects and their variations: shot_01, shot_02 ...), in one render pass.
    One-shots: mono unless listed in `stereo`, DC removed, the silence before the sound
    cut so it starts within a millisecond of the file start, trailing silence dropped,
    peak set to peak_db, and a warning when the region cuts the sound off before it
    dies away, or when a one-shot is nearly all a sine under 80 Hz (a boom with no body). Recorded sounds (a printed hardware synth) carry hiss: it's measured in
    the gaps between regions and each one-shot ends where it sinks into it, so leave a
    second of nothing between regions. Loops: seamless (crossfaded seam, no fade at
    either end), their length reported. Every one-shot reports loudest_300ms_lu, so there's
    no need to measure the files again; a region that cuts its sound off gets a 24 ms fade
    as well as the warning. 16-bit files are dithered; 24-bit aren't. Put each sound in its own region
    with a little room after it (for its tail), then call this once; for a game's set
    whose sounds differ in size, one call with loudness_lu by name (sound_design_guide
    'game sounds')."""
    overview = call("get_project_overview")
    all_regions = overview.get("regions", [])
    chosen = [r for r in all_regions if not regions or any(r["name"].lower() == n.lower() for n in regions)]
    if not chosen:
        names = ", ".join(r["name"] for r in all_regions) or "none"
        raise ValueError(f"no regions to export (regions in the project: {names})")
    missing = [n for n in regions or [] if not any(r["name"].lower() == n.lower() for r in all_regions)]
    out_dir = export_tools.check_folder(folder, call("project_paths"))
    targets = [(r, out_dir / f"{export_tools.safe_name(r['name'])}.wav") for r in chosen]
    by_file: dict[str, list[str]] = {}
    for r, dest in targets:
        by_file.setdefault(dest.name.lower(), []).append(r["name"])
    clashes = [names for names in by_file.values() if len(names) > 1]
    if clashes:  # one file would silently overwrite the other
        raise ValueError("these regions would be saved to the same file; rename one of each: "
                         + "; ".join(" / ".join(f"'{n}'" for n in names) for names in clashes))
    existing = [p.name for _, p in targets if p.exists()]
    if existing:   # always asked in the chat panel; overwrite only says replacing is wanted
        confirm_with_user(f"replace {len(existing)} existing file(s) in {out_dir} (e.g. {existing[0]})")
    start = min(r["start"]["seconds"] for r in chosen)
    end = max(r["end"]["seconds"] for r in chosen)
    extra = loop_crossfade_s + 0.5 if any(_matches(r["name"], loops) for r in chosen) else 0.5
    render = call("render_audio", timeout=900.0, track="master", start_seconds=start, end_seconds=end,
                  tail_seconds=extra)
    export_tools._check_renders(render["files"])
    try:
        audio, fs = sf.read(render["files"][0], dtype="float64", always_2d=True)
    finally:
        export_tools._cleanup(render["files"])
    if fs != sample_rate:
        g = math.gcd(int(fs), int(sample_rate))
        audio = signal.resample_poly(audio, sample_rate // g, fs // g, axis=0)
        fs = sample_rate
    noise = noise_floor_db(remove_dc(audio, fs), fs)   # a recorded synth's hiss; None for plugins
    out_dir.mkdir(parents=True, exist_ok=True)
    subtype = {16: "PCM_16", 24: "PCM_24", 32: "FLOAT"}[bit_depth]
    files, problems = [], []
    for region, dest in targets:
        a = int(round((region["start"]["seconds"] - start) * fs))
        b = int(round((region["end"]["seconds"] - start) * fs))
        is_loop = _matches(region["name"], loops)
        channels = "stereo" if _matches(region["name"], stereo) else "mono"
        entry: dict = {"file": dest.name, "channels": channels}
        if is_loop:
            xf = int(loop_crossfade_s * fs)
            part = remove_dc(to_channels(audio[a:b + xf], channels), fs)
            if b - a <= xf * 2:
                problems.append(f"{region['name']}: too short to loop with a {loop_crossfade_s:g} s crossfade")
                continue
            sound = make_loop(part, b - a, xf)
            peak = float(np.abs(sound).max())
            if peak > 10 ** (-1 / 20):
                sound = sound * (10 ** (-1 / 20) / peak)
                entry["turned_down"] = True
            entry.update(loop=True, loop_length_s=round(len(sound) / fs, 3), loop_samples=len(sound),
                         seam_db=loop_seam_db(sound))
        else:
            part = remove_dc(to_channels(audio[a:b], channels), fs)
            if not np.any(np.abs(part) > 1e-6):
                problems.append(f"{region['name']}: silent")
                continue
            tail = tail_state(part, noise)
            sound, cut_ms = trim_head(part, fs, noise_db=noise)
            sound = trim_tail(sound, noise_db=noise, fs=fs)
            if noise is not None:
                over = round(20 * math.log10(float(np.abs(sound).max()) + 1e-12) - noise, 1)
                entry["hiss_db_below_peak"] = over
                if over < HISSY_DB:
                    problems.append(f"{region['name']}: recorded quietly, its hiss is only {over:g} dB under the sound "
                                    "and will be heard once it's turned up: record it louder (a hardware synth: "
                                    "setup_hardware action='level', or a louder patch) and print again")
            if tail["cut_off"]:
                sound = fade_end(sound, fs)
            target = _target_for(region["name"], loudness_lu)
            ceiling = -1.0 if peak_db is None else peak_db
            if target is not None:
                sound, done = level_to(sound, fs, target, ceiling)
                entry.update(done)
                if done.get("short_of_target_lu"):
                    problems.append(f"{region['name']}: can't reach {target:g} LUFS under a {ceiling:g} dBFS ceiling "
                                    "without crushing it (too short or too spiky to be that loud), so it was written "
                                    f"at {done['loudest_300ms_lu']:g} with {done['limited_db']:g} dB of limiting: "
                                    "give it more body or length, or lower the target")
                elif done.get("limited_db", 0) > HEAVY_LIMIT_DB:
                    problems.append(f"{region['name']}: reaching {target:g} LU took {done['limited_db']:g} dB of "
                                    f"limiting under {ceiling:g} dBFS, which flattens its hit: a lower target, or "
                                    "a design with more body and less of a lone spike")
            elif peak_db is not None:
                sound, gain = normalize_peak(sound, peak_db)
                entry["gain_db"] = round(gain, 1)
            else:              # level kept: DC removal can lift a low sound's peak over the ceiling
                peak = float(np.abs(sound).max())
                if peak > 10 ** (ceiling / 20):
                    sound = sound * (10 ** (ceiling / 20) / peak)
                    entry["turned_down"] = True
            if target is None:
                entry["loudest_300ms_lu"] = loudest_300ms_lu(sound, fs)
            entry.update(length_s=round(len(sound) / fs, 3), head_trimmed_ms=round(cut_ms, 1))
            weight = low_end(sound, fs)
            if weight["pitched_sub"]:
                entry["pitched_sub"] = True
                problems.append(f"{region['name']}: {weight['sub_pct']:g}% of it is below 80 Hz and only "
                                f"{weight['body_pct']:g}% at 80-300 Hz, a pitched sine more than a boom: it reads "
                                "as a cheap synth tone and small speakers drop it. Unless it's a blast far off "
                                "(dark on purpose), layer it: a noise crack, a chest thump at 100-200 Hz and a "
                                "low-passed noise thud (sound_design_guide 'battle sounds')")
            if tail["cut_off"]:
                entry["end_faded_db_below_peak"] = tail["end_db_below_peak"]
            if tail["audible"] and not _matches(region["name"], cut_ends):
                entry["tail_cut_off"] = True
                problems.append(f"{region['name']}: the region ends while the sound is still {tail['end_db_below_peak']:g} "
                                f"dB under its peak (faded over its last {END_FADE_MS:g} ms): lengthen the region "
                                "so the tail can die away (or name it in cut_ends if it's meant to stop short)")
        if bit_depth == 16:
            lsb = 1 / 32768
            rng = np.random.default_rng(0)
            sound = sound + (rng.random(sound.shape) - rng.random(sound.shape)) * lsb
        clipped = int(np.count_nonzero(np.abs(sound) > 1.0))
        sf.write(str(dest), np.clip(sound, -1.0, 1.0), fs, subtype=subtype, format="WAV")
        entry["peak_dbfs"] = round(20 * math.log10(float(np.abs(sound).max()) + 1e-12), 2)
        if clipped:
            problems.append(f"{region['name']}: {clipped} samples clipped")
        files.append(entry)
    if len(files) > COMPACT_OVER:   # a whole game set: one short row per file, the problems in full
        files = [{k: e[k] for k in COMPACT_KEYS if e.get(k) is not None} for e in files]
    result: dict = {"folder": str(out_dir), "exported": len(files), "files": files,
                    "format": f"WAV {bit_depth}-bit {fs} Hz"}
    if isinstance(loudness_lu, dict):
        one_shots = [r["name"] for r in chosen if not _matches(r["name"], loops)]
        unmatched = _unmatched(one_shots, loudness_lu)
        if unmatched:
            result["loudness_unmatched"] = unmatched
            problems.append("loudness_lu names that match no region (a typo?): " + ", ".join(unmatched))
        untargeted = [n for n in one_shots if _target_for(n, loudness_lu) is None]
        if untargeted:
            how = f"normalised to a {peak_db:g} dBFS peak" if peak_db is not None else "left at the project's level"
            problems.append(f"no loudness target for {', '.join(untargeted)}, so {how}, not levelled with the "
                            "rest: add them to loudness_lu if they belong to the set")
    if noise is not None:
        result["recording_hiss_dbfs"] = round(noise, 1)
        result["note"] = ("These are recordings with hiss under them: each one-shot ends where it sinks into the "
                          "hiss, with a short fade.")
    if problems:
        result["problems"] = problems
    if missing:
        result["not_found"] = missing
    return result
