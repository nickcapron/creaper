"""MCP tools for the user's samples and loops: find them, hear what they are, place
loops in time and key, and build drum kits from samples in REAPER's own sampler."""

from __future__ import annotations

import fnmatch
import math

import os
import re
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
import soundfile as sf
from pydantic import BaseModel, Field

from . import harmony, samplelib, theory
from .server import READ_ONLY, bridge, call, confirm_with_user, tool

library = samplelib.SampleLibrary(bridge.directory)


def _check_audio(path: str) -> str:
    p = Path(path)
    if p.suffix.lower() not in samplelib.AUDIO_EXTENSIONS:
        raise ValueError(f"not an audio file creaper can use: {path}")
    if not p.is_file():
        raise ValueError(f"there's no file at {path}")
    return str(p)


@tool()
def sample_folders(
    add: Annotated[str | None, Field(description="A folder of samples to add, e.g. 'D:/Samples'")] = None,
    remove: Annotated[str | None, Field(description="A folder to stop indexing")] = None,
) -> dict:
    """Shows, adds to or removes from the list of folders creaper indexes for samples
    and loops (by default the ones it finds: Arturia's sample library, SILA's, Music,
    REAPER Media). With no arguments it only lists them. Use it when the user's
    samples live somewhere else; find_samples searches what's indexed. Returns the
    folder list."""
    folders = library.folders()
    if add:
        if str(add).startswith(("\\\\", "//")):
            confirm_with_user(f"index samples from the network location {add}")
        if not Path(add).is_dir():
            raise ValueError(f"there's no folder at {add}")
        why = samplelib.too_broad(Path(add))
        if why:
            raise ValueError(f"not added: {why}. Add the folder the samples are in, e.g. 'D:/Samples'")
        confirm_with_user(f"index the audio files in {Path(add).resolve()} as samples (their names are shown to Claude)")
        folders = library.set_folders(folders + [str(Path(add))])
    if remove:
        folders = library.set_folders([f for f in folders if os.path.normcase(f) != os.path.normcase(str(Path(remove)))])
    out = {"folders": folders}
    index = library._load_index() or {}
    if index.get("partial"):
        out["note"] = (f"the last index stopped at {samplelib.MAX_FILES} files or {samplelib.MAX_INDEX_S // 60} "
                       "minutes; it carries on with the next search")
    return out


# Folder words that name another drum, for a role search: a "Pitched" Linn kick from
# "21. Bass - Sub" scored as a perfect kick in two songs and was rejected in both.
_OTHER_ROLE_WORDS = {
    "kick": r"\b(bass|sub|808s?|toms?|snares?|claps?|hats?|cymbals?|perc)\b",
    "snare": r"\b(kicks?|bass|sub|toms?|hats?|cymbals?)\b",
    "hat": r"\b(kicks?|bass|sub|toms?|snares?|claps?)\b",
}


_DRUM_LANE = {"closed hat": "hat", "open hat": "hat", "hat": "hat", "hats": "hat", "hihat": "hat", "hi-hat": "hat",
              "hh": "hat", "rim": "snare"}
_DRUM_ROLES = {"kick", "snare", "clap", "hat", "crash", "ride", "tom", "shaker", "percussion"}


def _name_says(roles: list[str], lane: str) -> str | None:
    """How a sample's name stands to the drum lane asked for: None = it names that lane (or
    the lane isn't a drum), another drum's name, or 'nothing' (matched by ear alone). Live,
    2026-11-14: a 'Bike Lock Click' led the snares and '707 Snare' the toms."""
    if lane not in _DRUM_ROLES:
        return None
    named = {_DRUM_LANE.get(r.lower(), r.lower()) for r in roles}
    if lane in named:
        return None
    other = sorted(named & _DRUM_ROLES)
    return other[0] if other else "nothing"


def _other_role_folder(folder: str, lane: str) -> str | None:
    """The word in a sample's folder that says it's something other than lane."""
    import re

    pattern = _OTHER_ROLE_WORDS.get(lane)
    if not pattern:
        return None
    leaf = re.split(r"[\\/]", folder.rstrip("\\/"))[-1].lower()
    if re.search(rf"\b{lane}s?\b", leaf):
        return None
    m = re.search(pattern, leaf)
    return m.group(0) if m else None


@tool(annotations=READ_ONLY)
def find_samples(
    search: Annotated[str | None, Field(description="Words in the file or folder name, e.g. '808 kick', 'vinyl', 'amen'")] = None,
    role: Annotated[str | None, Field(description=(
        "kick, snare, clap, closed hat, open hat, crash, ride, tom, rim, shaker, percussion, 808, bass, pad, lead, "
        "keys, pluck, chord, arp, vocal, fx, guitar, strings, brass, woodwinds, drums, loop"))] = None,
    kind: Annotated[Literal["loop", "one-shot"] | None, Field(description="Loops (with a tempo) or single hits")] = None,
    bpm: Annotated[float | None, Field(description="Loops at (or double/half) this tempo")] = None,
    key: Annotated[str | None, Field(description="Loops in this key, e.g. 'A minor'")] = None,
    listen: Annotated[bool, Field(description="Also analyse the top results by ear (type, pitch, tempo, key)")] = True,
    max_results: Annotated[int, Field(ge=1, le=100, description="Most files to return")] = 15,
    refresh: Annotated[bool, Field(description="Re-scan the folders for new files")] = False,
    style: Annotated[str | None, Field(description=(
        "The song's genre: drum hits (role kick, snare, clap, closed/open hat) are ranked by how well they "
        "measure against its drums (weight under 90 Hz, decay, brightness, punch), best first"))] = None,
) -> dict:
    """Searches the audio files in the user's sample folders (sample_folders) by
    name, role, loop tempo and key, and (by default) listens to the top results to
    say what each actually is. With style and a drum role, the hits are ranked by fit to
    the genre's drums, and lo-fi files (8-bit, or recorded under 32 kHz) are flagged unless
    the style is lo-fi. Use it to find drum hits, loops, risers or vocals;
    place_loop puts a loop in time and key, build_drum_kit and
    build_sampled_instrument turn hits into playable instruments. It also lists the
    sampled instruments (.sfz) the folders hold, real guitars, orchestral sections and
    acoustic drum kits among them, ready for build_sampled_instrument(sfz_path). (Saved
    plugin sounds are in list_sounds.) Read-only."""
    if refresh:
        library.index(refresh=True)
    hits = library.search(search, role, kind, bpm, key)
    target, lofi_ok = None, False
    if style and role:
        from . import genres
        from .genres import palettes

        g = genres.find(style)
        lane = _DRUM_LANE.get(role.lower(), role.lower())
        target = palettes.drum_target(g, lane)   # the genre's own, its family's, or the general one
        lofi_ok = any(w in f"{g.name} {g.family} {' '.join(g.aliases)}".lower()
                      for w in ("lo-fi", "lofi", "chiptune", "boom bap", "8-bit", "vaporwave"))
    if target is not None and listen:
        # Rank by fit: listen to a wider pool first (results are remembered).
        # Every hit already listened to, plus the first ones not yet: taking only the first
        # 30 index hits offered CMI toms as synthwave kicks while better kicks sat further down.
        wide = max(max_results * 3, 30)
        cached = [f for f in hits[wide:] if (f.get("analysis") or {}).get("v") == samplelib.ANALYSIS_VERSION]
        pool = hits[:wide] + cached
        rest = [f for f in hits[wide:] if (f.get("analysis") or {}).get("v") != samplelib.ANALYSIS_VERSION]
        fresh = {}
        for f in pool:
            if (f.get("analysis") or {}).get("v") != samplelib.ANALYSIS_VERSION:
                try:
                    f["analysis"] = fresh[f["path"]] = samplelib.analyze(f["path"])
                except Exception as e:  # noqa: BLE001
                    f["analysis"] = {"error": str(e)}
        library.remember_many(fresh)
        for f in pool:
            heard = f["analysis"]
            if heard.get("kind") != "one-shot" or "sub_share" not in heard:
                f["_fit"], f["_why"] = 99.0, ["not a single hit that could be measured (a loop, silent or unreadable)"]
                continue
            fit, why = samplelib.drum_fit(heard, target)
            if f["analysis"].get("lofi") and not lofi_ok:
                fit += 2.0
                why = why + ["lo-fi file (8-bit, or recorded under 32 kHz): sounds dated for this style"]
            other = _other_role_folder(f.get("folder") or "", lane)
            if other:
                fit += 3.0
                why = why + [f"its folder says {other}"]
            named = _name_says(f.get("roles") or [], lane)
            if named:
                fit += 3.0 if named != "nothing" else 1.0
                why = why + [f"its name says {named}" if named != "nothing" else
                             f"only sounds like a {lane}: its name doesn't say what it is"]
            f["_fit"], f["_why"] = fit, why
        hits = sorted(pool, key=lambda f: f["_fit"]) + rest
    elif role:
        lane = _DRUM_LANE.get(role.lower(), role.lower())
        hits = sorted(hits, key=lambda f: {None: 0, "nothing": 1}.get(_name_says(f.get("roles") or [], lane), 2))
    shown = []
    for f in hits[:max_results]:
        entry = {"path": f["path"], "name": f["name"], "folder": f["folder"], "duration_s": f.get("duration_s"),
                 **({"roles_from_name": f["roles"]} if f.get("roles") else {}),
                 **({"bpm_from_name": f["bpm"]} if f.get("bpm") else {}),
                 **({"key_from_name": f["key"]} if f.get("key") else {})}
        if "_fit" in f:
            # score: 0 fits the genre's drums, lower is better; off: what falls outside its ranges.
            entry["fit"] = {"score": f["_fit"], "off": f["_why"]} if f["_why"] else {"score": 0.0}
        if listen:
            analysis = f.get("analysis")
            if analysis is None:
                try:
                    analysis = samplelib.analyze(f["path"])
                    library.remember(f["path"], analysis)
                except Exception as e:  # noqa: BLE001 - one unreadable file shouldn't sink the search
                    analysis = {"error": str(e)}
            entry["heard"] = analysis
        shown.append(entry)
    total = len(library.index().get("files", []))
    out = {"matches": len(hits), "shown": shown, "library_files": total}
    instruments = library.instruments(search, role)
    if instruments:
        out["instruments"] = [{"sfz_path": i["path"], "name": i["name"], "kinds": i["kinds"]} for i in instruments[:12]]
        out["instruments_note"] = ("Sampled instruments, recorded from the real thing: build_sampled_instrument(track, "
                                   "sfz_path=...) plays one (a drum kit's keys: map_drum_kit)")
    if target is not None:
        out["fit"] = "ranked by fit to the genre's drums: score 0 fits, lower is better; off says what's outside"

    if not hits and not instruments:
        out["tip"] = ("Nothing matched. Try fewer words, a role instead of a name, or sample_folders(add=...) to "
                      "index another folder.")
    return out


@tool(annotations=READ_ONLY)
def analyze_sample(
    path: Annotated[str, Field(description=(
        "Full path of an audio file, or of a folder to measure every audio file in it at once"))],
    only: Annotated[str | None, Field(description=(
        "A folder: only files whose name matches this pattern, e.g. 'boom*' or 'hit_*'"))] = None,
    compare_to: Annotated[str | None, Field(description=(
        "A folder: a second folder (e.g. the game's current sounds) to compare against, sound by "
        "sound: one row per name, variations averaged, with the largest gaps listed"))] = None,
) -> dict:
    """Listens to one sample: loop or one-shot, what drum it sounds like or what pitch it
    plays, a loop's tempo and length in bars and its key, and whether it starts late.
    Levels: loudest_300ms_lu is how games level a one-shot (its loudest 300 ms, K-weighted,
    LUFS: export_regions' loudness_lu sets it); level_db is only the unweighted RMS of the
    300 ms after the onset, for choosing drum samples, and reads a swelling sound far low.
    A folder (exported sound effects): each file's loudest_300ms_lu, peak, length, low end,
    brightness, attack and decay (ms to fall 20 dB), high and air share, tail level at 300
    and 800 ms, left-right alikeness and crest in one call, without the listening.
    compare_to= puts a folder beside another (a new set against the one the user likes)."""
    if Path(path).is_dir():
        if compare_to:
            return _compare_folders(Path(path), Path(compare_to), only)
        return _measure_folder(Path(path), only)
    if only or compare_to:
        raise ValueError("only= and compare_to= are for a folder")
    path = _check_audio(path)
    result = samplelib.analyze(path)
    library.remember(path, result)
    out = {"path": path, **result}
    from . import sfx_tools
    try:
        audio, fs = sf.read(path, dtype="float64", always_2d=True)
        out["loudest_300ms_lu"] = sfx_tools.loudest_300ms_lu(audio, fs)
    except RuntimeError:
        pass
    return out


MEASURE_LIMIT = 500


def _folder_files(folder: Path, only: str | None) -> list[Path]:
    if not folder.is_dir():
        raise ValueError(f"not a folder: {folder}")
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in samplelib.AUDIO_EXTENSIONS
                   and (not only or fnmatch.fnmatch(p.name.lower(), only.lower())
                        or fnmatch.fnmatch(p.stem.lower(), only.lower())))
    if not files:
        raise ValueError(f"no audio files in {folder}" + (f" matching '{only}'" if only else ""))
    return files


def _measure_folder(folder: Path, only: str | None = None) -> dict:
    from . import sfx_tools   # here: importing it at the top would register its tools early
    files = _folder_files(folder, only)
    rows, unread = [], []
    for p in files[:MEASURE_LIMIT]:
        try:
            audio, fs = sf.read(str(p), dtype="float64", always_2d=True)
        except RuntimeError:
            unread.append(p.name)
            continue
        peak = float(np.abs(audio).max()) if audio.size else 0.0
        weight = sfx_tools.low_end(audio, fs) if audio.size else {}
        rows.append({"file": p.name, "loudest_300ms_lu": sfx_tools.loudest_300ms_lu(audio, fs),
                     "peak_dbfs": round(20 * math.log10(peak), 2) if peak > 0 else None,
                     "length_s": round(len(audio) / fs, 3), "channels": audio.shape[1],
                     "sub_pct": weight.get("sub_pct"), "body_pct": weight.get("body_pct"),
                     **(sfx_tools.hit_shape(audio, fs) if audio.size else {}),
                     **(sfx_tools.texture(audio, fs) if audio.size else {})})
    out: dict = {"folder": str(folder), "measured": len(rows), "files": rows}
    if len(files) > MEASURE_LIMIT:
        out["not_measured"] = f"{len(files) - MEASURE_LIMIT} more files: measure a smaller folder"
    if unread:
        out["unreadable"] = unread
    return out


COMPARED = ("loudest_300ms_lu", "length_s", "sub_pct", "body_pct", "high_pct", "air_pct", "brightness_hz",
            "attack_ms", "decay_ms", "at_300ms_db", "at_800ms_db", "lr_alike", "crest_db")
# how big a gap is worth listing, per measure
GAP_AT = {"loudest_300ms_lu": 1.0, "length_s": 0.2, "sub_pct": 10, "body_pct": 10, "high_pct": 10, "air_pct": 4,
          "brightness_hz": 400, "attack_ms": 5, "decay_ms": 100, "at_300ms_db": 4, "at_800ms_db": 4, "lr_alike": 0.2,
          "crest_db": 3}


def _sound_name(file_name: str) -> str:
    return re.sub(r"_\d+$", "", Path(file_name).stem)


def _by_sound(rows: list[dict]) -> dict[str, dict]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(_sound_name(r["file"]), []).append(r)
    out = {}
    for name, rs in groups.items():
        avg = {"files": len(rs)}
        for k in COMPARED:
            vals = [r[k] for r in rs if isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool)]
            avg[k] = round(float(np.mean(vals)), 2) if vals else None
        out[name] = avg
    return out


def _compare_folders(folder: Path, other: Path, only: str | None) -> dict:
    """One row per sound name in both folders: this set, the other, and the difference."""
    mine = _by_sound(_measure_folder(folder, only)["files"])
    theirs = _by_sound(_measure_folder(other, only)["files"])
    sounds, gaps = {}, []
    for name in sorted(set(mine) & set(theirs)):
        row = {}
        for k in COMPARED:
            a, b = mine[name].get(k), theirs[name].get(k)
            if a is None and b is None:
                continue
            d = round(a - b, 2) if a is not None and b is not None else None
            row[k] = [a, b, d]
            if d is not None and abs(d) >= GAP_AT[k]:
                gaps.append((abs(d) / GAP_AT[k], f"{name} {k}: {a} vs {b}"))
        row["files"] = [mine[name]["files"], theirs[name]["files"]]
        sounds[name] = row
    return {"folder": str(folder), "compared_to": str(other),
            "columns": "each measure is [this folder, compared_to, difference]",
            "sounds": sounds, "largest_gaps": [g for _, g in sorted(gaps, reverse=True)[:15]],
            "only_here": sorted(set(mine) - set(theirs)), "only_there": sorted(set(theirs) - set(mine))}


@tool()
def place_loop(
    path: Annotated[str, Field(description="The loop's file (from find_samples)")],
    track: Annotated[str | int, Field(description="Track to put it on")],
    bar: Annotated[float, Field(ge=1, description="Bar where the loop starts, 1-based")] = 1,
    bars: Annotated[float | None, Field(gt=0, description="Repeat it to fill this many bars")] = None,
    match_tempo: Annotated[bool, Field(description="Stretch it to the project tempo (pitch kept)")] = True,
    loop_bpm: Annotated[float | None, Field(gt=0, description="The loop's own tempo, if known; else it's measured")] = None,
    to_key: Annotated[str | None, Field(description="Transpose it into this key (needs its key: from the name or by ear)")] = None,
    semitones: Annotated[float | None, Field(ge=-24, le=24, description="Or transpose by this much")] = None,
) -> dict:
    """Puts an audio loop on a track in time: stretched from its own tempo to the
    project's (pitch preserved), optionally moved into a key, and repeated to fill a
    number of bars. Use it for loops found with find_samples; insert_audio_file
    imports a file as it is, without stretching. Returns the item, the loop's and the
    project's tempo, and notes on what was changed."""
    path = _check_audio(path)
    analysis = None
    if (match_tempo and not loop_bpm) or (to_key and semitones is None):
        analysis = samplelib.analyze(path)
        library.remember(path, analysis)
    own_bpm = loop_bpm or samplelib.bpm_from_name(Path(path).name) or (analysis or {}).get("bpm")
    item = call("insert_audio_file", timeout=120.0, path=path, track=track, start_bar=bar)
    overview = call("get_project_overview")
    project_bpm = float(overview.get("tempo_bpm") or 120)
    changes: dict = {}
    notes = []
    if match_tempo:
        if own_bpm:
            rate = project_bpm / own_bpm
            if rate > 1.6:
                rate /= 2
            elif rate < 0.62:
                rate *= 2
            changes.update(playrate=round(rate, 5), preserve_pitch=True)
            notes.append(f"stretched from {own_bpm:g} to {project_bpm:g} BPM (rate {rate:.3f}, pitch kept)")
        else:
            notes.append("couldn't tell the loop's tempo, so it plays at its own speed; give loop_bpm")
    shift = semitones
    if shift is None and to_key:
        source_key = samplelib.key_from_name(Path(path).stem) or (analysis or {}).get("key")
        if source_key:
            a, b = harmony.parse_key(source_key), harmony.parse_key(to_key)
            shift = ((b.tonic - a.tonic + 6) % 12) - 6
            notes.append(f"moved from {source_key} to {to_key}")
        else:
            notes.append("couldn't tell the loop's key, so it wasn't transposed")
    if shift:
        changes["pitch_semitones"] = shift
    if bars:
        changes.update(loop=True, length_bars=bars)
    if changes:
        item = call("edit_item", item_id=item["id"], **changes)
    return {"item": item, "loop_bpm": own_bpm, "project_bpm": project_bpm, "notes": notes}


# The same keys add_drum_pattern and add_genre_groove use for these lanes (General MIDI).
GM_LANES = {"kick": 36, "kick 2": 35, "rim": 37, "snare": 38, "clap": 39, "snare 2": 40, "low tom": 45, "closed hat": 42,
            "floor tom": 43, "pedal hat": 44, "mid tom": 47, "open hat": 46, "high tom": 50, "crash": 49, "ride": 51,
            "china": 52, "ride bell": 53, "tambourine": 54, "splash": 55, "cowbell": 56, "crash 2": 57, "shaker": 70,
            "claves": 75, "conga": 63, "bongo": 60}


class Layer(BaseModel):
    path: str = Field(description="Sample file for the layer")
    gain_db: float = Field(-6.0, ge=-30, le=6, description=(
        "Its level against the lane's main sample (negative = quieter); a layer plays on every velocity"))


def velocity_bands(n: int) -> list[tuple[int, int]]:
    """MIDI velocity 1-127 split into n bands, softest first."""
    edges = [1 + round(i * 127 / n) for i in range(n + 1)]
    return [(edges[i], edges[i + 1] - 1 if i < n - 1 else 127) for i in range(n)]


# A kick whose first 10 ms sit under its body: weight with no hit (every kick measures
# sub-heavy, an acoustic one included, so the sub share can't tell them apart).
KICK_PUNCH_MIN_DB = 3.0   # the Linn "Pitched" kicks (rejected in two songs) measured just over 0


PUNCH_LAYER_MIN_DB, PUNCH_LAYER_MAX_DECAY_S, PUNCH_LAYER_GAIN_DB = 3.0, 0.35, -3.0   # a click, not a second boom
CRASH_MIN_DECAY_S = 0.6
# The crash a kit gets when it has none: one that rings a while but isn't the longest
# wash in the library, and sits under the glassy top (Night Patrol's 'breaking glass'
# AMBCRASH was picked for having the longest decay). Its own kit's family first.
CRASH_DECAY_S, CRASH_BRIGHTNESS_HZ = (1.0, 3.0), (3000, 8000)


def _crash_fit(a: dict) -> float | None:
    """How well an analysed crash fits as a kit's crash: 0 is in range, more is worse."""
    decay, bright = a.get("decay_s"), a.get("brightness_hz")
    if decay is None or decay < CRASH_MIN_DECAY_S:
        return None
    off = max(0.0, CRASH_DECAY_S[0] - decay, decay - CRASH_DECAY_S[1])
    if bright is not None:
        off += max(0.0, CRASH_BRIGHTNESS_HZ[0] - bright, bright - CRASH_BRIGHTNESS_HZ[1]) / 1000.0
    return off


def _kit_crash(samples: dict) -> dict | None:
    """The library's best crash for this kit: by _crash_fit, one from a folder the kit's
    own samples share winning a near tie (a Linn kit gets a Linn crash)."""
    kit_dirs = set()
    for given in samples.values():
        for path in (given if isinstance(given, list) else [given]):
            if isinstance(path, str):
                parts = Path(path).parent.parts
                # Its folder and the one above (a kit's family), never as far up as the drive.
                kit_dirs.update(Path(*parts[:i]) for i in range(max(3, len(parts) - 1), len(parts) + 1))
    best, best_score = None, None
    for f in library.search(role="crash"):
        a = f.get("analysis") or {}
        if a.get("v") != samplelib.ANALYSIS_VERSION or a.get("kind") != "one-shot":
            continue
        score = _crash_fit(a)
        if score is None:
            continue
        if any(d in Path(f["path"]).parents for d in kit_dirs):
            score -= 0.5
        if best is None or score < best_score:
            best, best_score = f, score
    return best


def _best_in_library(role: str, key, where=None) -> dict | None:
    """The library's best already-analysed one-shot for a role by key(analysis); stale
    or unanalysed entries are skipped so a kit builds in seconds, not minutes."""
    best, best_key = None, None
    for f in library.search(role=role):
        a = f.get("analysis") or {}
        if a.get("v") != samplelib.ANALYSIS_VERSION or a.get("kind") != "one-shot" or (where and not where(a)):
            continue
        k = key(a)
        if k is not None and (best is None or k > best_key):
            best, best_key = f, k
    return best


def fill_kit_gaps(samples: dict, layers: dict[str, list[Layer]], crash: bool = True) -> list[str]:
    """Fills in what the grooves will need and the kit as given lacks, from the library:
    a crash lane (genre grooves and add_transitions put crashes on GM 49, and a kit
    without one plays nothing there), and a punch layer under a kick with no attack. Two
    songs in a row shipped with both gaps after being warned about them. Changes samples
    and layers in place; returns what it did. crash=False: the track has a crash lane
    already, or no groove will play the kit (kit_needs_crash)."""
    done = []
    lanes = {k.strip().lower(): k for k in samples}
    if crash and "crash" not in lanes:
        crash = _kit_crash(samples)
        if crash:
            samples["crash"] = crash["path"]
            done.append(f"crash lane added from the library ({crash['name']}): grooves and add_transitions put crashes on "
                        "GM 49, and the kit had nothing there (pass fill_gaps=False to keep it without)")
    kick_lane = lanes.get("kick")
    given = samples.get(kick_lane) if kick_lane else None
    kick = (given[0] if isinstance(given, list) else given) if given else None
    if kick and not any(k.strip().lower() == "kick" for k in layers):
        try:
            heard = samplelib.analyze(kick)
        except Exception:  # noqa: BLE001
            heard = {}
        if heard.get("punch_db") is not None and heard["punch_db"] < KICK_PUNCH_MIN_DB:
            punchy = _best_in_library("kick", key=lambda a: a.get("punch_db"),
                                      where=lambda a: (a.get("punch_db") or -99) >= PUNCH_LAYER_MIN_DB
                                      and (a.get("decay_s") or 9) <= PUNCH_LAYER_MAX_DECAY_S)
            if punchy and Path(punchy["path"]).resolve() != Path(kick).resolve():
                layers[kick_lane] = [Layer(path=punchy["path"], gain_db=PUNCH_LAYER_GAIN_DB)]
                done.append(f"{punchy['name']} layered under the kick at {PUNCH_LAYER_GAIN_DB:g} dB for its attack: "
                            f"{Path(kick).stem} has none (its first 10 ms sit {-heard['punch_db']:g} dB under its body), "
                            "weight the master's limiter chokes on (pass fill_gaps=False or layers={'kick': []} to keep it bare)")
    return done


KIT_PEAK_DB = -6.0           # the loudest lane's full-velocity hit, after balancing
LANE_TRIM_LIMIT_DB = 18.0    # no lane moves further than this from its file's own level
PEAK_OVER_KICK_DB = 6.0      # no lane's peak ends further over the kick's than this (a clicky sample with a quiet
#                              body would otherwise be boosted to the top and the trim drag the whole kit 20 dB down)
KIT_LOWER_LIMIT_DB = 18.0    # the most a kit comes down so a quiet lane can still reach its balance
OTHER_LANE_DB = -6.0         # a lane the targets don't name (a hit named after its sample)
RS5K_VOLUME_MAX_DB = 6.0     # ReaSamplOmatic5000's Volume stops here (measured 2026-11-25: +6.0 at the top;
#                              this said 12, so a lane asked for +7 to +12 came out short without a word)
INSTRUMENT_PEAK_DB = -10.0   # a sampled instrument's loudest full-velocity note, after the build (a few dB under a
#                              kit's KIT_PEAK_DB: melodic parts play chords). A Synclavier banjo built as the file
#                              came sat 12 dB over the band until the model pulled it down by hand.


def instrument_level(zones: list[dict]) -> dict | None:
    """What to add to every zone's sampler so the loudest sample's full-velocity note peaks
    at INSTRUMENT_PEAK_DB: {'loudest_peak_db', 'trim_db'}; None when no sample could be
    read. One trim for the whole instrument: its zones were recorded as a set, and its
    velocity layers differ on purpose."""
    peaks = []
    for z in zones:
        for f in z.get("files") or [z.get("path")]:
            if not f:
                continue
            try:
                level = hit_level_db(str(f))
            except Exception:  # noqa: BLE001 - an unreadable file decides nothing
                level = None
            if level is not None:
                peaks.append(level[1])
    if not peaks:
        return None
    trim = max(-60.0, min(RS5K_VOLUME_MAX_DB, INSTRUMENT_PEAK_DB - max(peaks)))
    return {"loudest_peak_db": round(max(peaks), 1), "trim_db": round(trim, 1)}


SLOW_ONSET_MS = 100.0   # samples slower to speak smear a moving line (VSCO section sustains: 115-220 ms median)
TRIM_FADE_MS = 10.0     # the sampler's attack over a trimmed start, so the cut doesn't click


def onset(path: str) -> tuple[float, float] | None:
    """(start_s, attack_ms): where a sample's sound starts (-40 dB under its peak) and how
    long it takes from there to speak, within 6 dB of the loudest it gets in its first
    second (what a beat-long note reaches; a bow that keeps swelling for seconds after a
    quick start speaks at once). None when it's silent or unreadable."""
    try:
        x, fs, _ = samplelib._load(path, seconds=2.5)
    except Exception:  # noqa: BLE001 - an unreadable file decides nothing
        return None
    hop = max(1, int(fs * 0.005))
    frames = len(x) // hop
    if frames < 2:
        return None
    env = np.sqrt(np.mean(np.square(x[: frames * hop]).reshape(frames, hop), axis=1)) + 1e-12
    if env.max() <= 1e-5:
        return None
    start = int(np.flatnonzero(env >= env.max() * 0.01)[0])
    first = env[start: start + int(1.0 * fs / hop)]
    speaks = int(np.flatnonzero(first >= first.max() * 0.5)[0])
    return start * hop / fs, speaks * hop / fs * 1000


def tighten(zones: list[dict], attack_ms: float) -> dict:
    """Start each zone's samples later so its notes speak within attack_ms: the sampler's
    start offset (a share of the file) moved to attack_ms before the sample speaks
    (onset), with a short fade-in over the cut. Round robins share one offset,
    the smallest. Looped zones keep their start (their loop is placed from the file
    start). Returns {'before_ms', 'after_ms', 'trimmed', 'looped'}."""
    before, after, trimmed, looped = [], [], 0, 0
    for z in zones:
        files = z.get("files") or [z["path"]]
        found = [(f, onset(f)) for f in files]
        found = [(f, o) for f, o in found if o]
        if not found:
            continue
        before.append(max(o[1] for _, o in found))
        if z.get("loop"):
            looped += 1
            after.append(before[-1])
            continue
        cuts = []
        for f, (start, attack) in found:
            frames, rate = _frames(f)
            cut = start + max(0.0, attack - attack_ms) / 1000
            cuts.append(cut * rate / frames if frames else 0.0)
        frac = min(cuts)
        if frac * 1000 > 1e-3 and min(o[1] for _, o in found) > attack_ms:
            z["start_frac"], z["attack_ms"] = round(frac, 6), TRIM_FADE_MS
            trimmed += 1
            after.append(min(before[-1], attack_ms))
        else:
            after.append(before[-1])
    if not before:
        return {"before_ms": None, "after_ms": None, "trimmed": 0, "looped": 0}
    return {"before_ms": round(float(np.median(before))), "after_ms": round(float(np.median(after))),
            "trimmed": trimmed, "looped": looped}


def hit_level_db(path: str) -> tuple[float, float] | None:
    """A sample's hit level (dB RMS over its first 60 ms from the onset, the window
    measure_tracks reads a kit's hits with) and its peak (dBFS); None when it's silent."""
    from .mix_tools import HIT_WINDOW_S

    x, fs, _ = samplelib._load(path, seconds=5.0)
    env = np.abs(x)
    if not x.size or env.max() <= 1e-5:
        return None
    a = int(np.flatnonzero(env > env.max() * 0.1)[0])
    seg = x[a: a + int(HIT_WINDOW_S * fs)]
    rms = 10 * math.log10(float(np.mean(np.square(seg))) + 1e-20)
    return rms, 20 * math.log10(float(env.max()))


def kit_levels(pads: list[dict], setup: list[dict]) -> dict[str, dict]:
    """What to add to each lane's samplers so the kit plays balanced: each lane's loudest
    main sample measured (hit_level_db) against the kick's, moved toward measure_tracks'
    lane targets (DRUM_LANE_DB: snare -2, cymbals -8, hats -10 ...) within
    LANE_TRIM_LIMIT_DB, then the whole kit trimmed so its loudest full-velocity hit
    peaks at KIT_PEAK_DB. A kit built as the files come ships with the kick 12-15 dB over
    the hats and peaking over 0 dBFS (the Donny Benet session); this is the plain fix."""
    from .mix_tools import lane_target

    measured: dict[str, tuple[float, float]] = {}      # lane -> (hit level, peak) of its loudest main sample
    layer_peaks: dict[str, float] = {}                 # lane -> its loudest layer's peak after the layer's own gain
    lanes: list[str] = []
    for pad, cfg in zip(pads, setup):
        if cfg["lane"] not in lanes:
            lanes.append(cfg["lane"])
        try:
            got = hit_level_db(pad["path"])
        except Exception:  # noqa: BLE001 - an unreadable sample moves with the kit
            got = None
        if not got:
            continue
        if cfg["layer"]:
            layer_peaks[cfg["lane"]] = max(layer_peaks.get(cfg["lane"], -200.0), got[1] + cfg["gain_db"])
        elif cfg["lane"] not in measured or got[0] > measured[cfg["lane"]][0]:
            measured[cfg["lane"]] = got
    if not measured:
        return {}
    kick = next((lane for lane in measured if lane_target(lane) == 0), None)
    loudest = max(measured, key=lambda lane: measured[lane][0])
    reference, ref_peak = measured[kick] if kick else measured[loudest]
    out: dict[str, dict] = {}
    for lane in lanes:
        if lane in measured:
            level, peak = measured[lane]
            target = lane_target(lane)
            if target is None:
                target = OTHER_LANE_DB
            offset = max(-LANE_TRIM_LIMIT_DB, min(LANE_TRIM_LIMIT_DB, target - (level - reference)))
            offset = min(offset, ref_peak + PEAK_OVER_KICK_DB - peak)
            against: float | None = round(level - reference, 1)
        else:   # silent or unreadable: left where its file is, but moved with the kit
            level, peak, target, offset, against = None, -200.0, None, 0.0, None
        out[lane] = {"against_kick_db": against, "target_db": target, "set_db": offset,
                     "peak_db": max(peak, layer_peaks.get(lane, -200.0)) + offset}
    trim = KIT_PEAK_DB - max(v["peak_db"] for v in out.values())
    # A lane the sampler can't raise far enough (its Volume stops at +6) brings the whole kit
    # down with it, so the balance holds and the track's fader makes up the level.
    over = max(v["set_db"] + trim for v in out.values()) - RS5K_VOLUME_MAX_DB
    lowered = round(min(max(0.0, over), KIT_LOWER_LIMIT_DB), 1)
    trim -= lowered
    for v in out.values():
        wanted = v["set_db"] + trim
        v["set_db"] = round(min(RS5K_VOLUME_MAX_DB, wanted), 1)
        if wanted > RS5K_VOLUME_MAX_DB + 0.05:
            v["capped"] = True
        if lowered:
            v["kit_lowered_db"] = lowered
        v.pop("peak_db")
    return out


def kit_needs_crash(lanes: set[str]) -> bool:
    """A crash lane matters when the grooves will play the kit: it has a kick, snare or hat
    and no crash yet (counting the lanes already on the track). A game sound-effect job
    (2026-11-25) put noise and hit lanes on a sampler and was told to add a crash each time."""
    lanes = {x.strip().lower() for x in lanes}
    return "crash" not in lanes and bool(lanes & {"kick", "snare", "closed hat"})


def kit_existing_lanes(track: str | int) -> dict[str, int]:
    """The lanes an earlier build_drum_kit left on the track (samplers named '<lane> -
    <sample>', layers left out) and the key each plays, from its Note range start."""
    out: dict[str, int] = {}
    for f in call("get_track_details", track=track).get("fx", []):
        lane, sep, _ = str(f.get("name", "")).partition(" - ")
        lane = lane.strip().lower()
        if not sep or lane.endswith(" layer") or lane in out:
            continue
        rows = call("get_fx_parameters", track=track, fx=f["index"], search="Note range start", limit=3).get("parameters", [])
        row = next((r for r in rows if str(r.get("name", "")).lower() == "note range start"), None)
        if row is not None and row.get("value") is not None:
            out[lane] = int(round(float(row["value"]) * 127))
    return out


def kit_warnings(samples: dict[str, str | list[str]], layers: dict[str, list[Layer]] | None,
                 crash: bool = True) -> list[str]:
    """What a kit as given will do wrong when the grooves play it. From the 90s pop kit:
    no crash lane (the groove's and add_transitions' crashes on GM 49 played nothing), the
    snare's clap layer was the clap lane's own sample (pop puts both on 2 and 4: the clap
    doubled), and a kick with no attack to it that the limiter choked on."""
    out = []
    lanes = {k.strip().lower(): (v if isinstance(v, list) else [v]) for k, v in samples.items()}
    if crash and "crash" not in lanes:
        out.append("no crash lane: genre grooves put a crash (GM 49) on the downbeat after each fill and "
                   "add_transitions on section starts, and here they'd play nothing. Add one: find_samples(role='crash') "
                   "then build_drum_kit on this track with samples={'crash': ...}")
    owners = {str(Path(p).resolve()).lower(): lane for lane, paths in lanes.items() for p in paths}
    for lane, given in (layers or {}).items():
        for layer in given:
            other = owners.get(str(Path(layer.path).resolve()).lower())
            if other and other != lane.strip().lower():
                out.append(f"the {lane} lane's layer is the {other} lane's own sample: a pattern with {lane} and {other} "
                           f"on the same step (pop's 2 and 4) plays it twice, louder and smeared. Drop the layer or "
                           f"the {other} lane")
    kick = lanes.get("kick")
    if kick and not any(k.strip().lower() == "kick" for k in (layers or {})):   # a layer gives it the hit
        try:
            heard = samplelib.analyze(kick[0])
        except Exception:  # noqa: BLE001 - a warning isn't worth failing the build
            heard = {}
        if heard.get("punch_db") is not None and heard["punch_db"] < KICK_PUNCH_MIN_DB:
            out.append(f"the kick has no attack (its first 10 ms sit {-heard['punch_db']:g} dB under its body): weight "
                       "without a hit, and the master's limiter chokes on it. Layer a click or a punchier kick on it "
                       "(layers=), or pick one with punch (find_samples with style= ranks them)")
    return out


# ------------------------------------------------------------- choosing a kit

# The lanes a chosen kit fills: (lane, the role to search, how many samples). A family
# must have the first three to count as a kit.
KIT_LANES = (("kick", "kick", 1), ("snare", "snare", 2), ("closed hat", "closed hat", 2), ("open hat", "open hat", 1),
             ("clap", "clap", 1), ("low tom", "tom", 1), ("crash", "crash", 1))
KIT_NEEDS = ("kick", "snare", "closed hat")
KIT_PILE = 60             # more named samples than this in one lane: a folder of hits, not one kit
# Styles a band plays: a sampled acoustic kit (.sfz) suits them better than a drum machine's hits,
# unless the style's name says machines.
KIT_ACOUSTIC_FAMILIES = {"rock", "blues", "country and folk", "jazz", "metal and punk", "funk and gospel"}
KIT_MACHINE_WORDS = ("wave", "synth", "electro", "industrial", "disco", "dance")
KIT_PILE_COST = 0.5
KIT_MISSING_COST = 0.1    # per lane (open hat, tom, crash) the family can't fill itself: a neighbour's is borrowed
KIT_FOLDER_COST = 0.15    # a whole folder as a kit: its samples may come from several machines
KIT_LISTEN_PER_LANE = 6   # samples of a family's lane analysed when not yet heard
KIT_LISTEN_MOST = 400
_KIT_STEMS = ("kick", "snare", "snr", "hat", "hh", "clap", "tom", "crash", "cymb", "ride", "rim", "drum", "perc")
_KIT_WORDS = {"bd", "sd", "oh", "ch", "low", "mid", "high", "hi", "lo", "floor", "closed", "close", "open", "long",
              "short", "soft", "hard", "loud", "one", "shot"}


def _kit_family(name: str) -> str | None:
    """What a drum sample's name says besides which drum it is: '707 Snare' -> '707',
    'BIA 2-Drums-Snare' -> 'bia 2', 'SNARE12' -> None. Samples that share it (in one
    folder) were made to be played together."""
    words = samplelib._words(name)
    drum = [w in _KIT_WORDS or any(s in w for s in _KIT_STEMS) for w in words]
    if True not in drum:
        return None
    first = drum.index(True)
    kept = words[:first] + [w for w, d in zip(words[first:], drum[first:]) if not d and len(w) > 1 and not w.isdigit()]
    return " ".join(kept) or None


def _kit_root(folder: str) -> str:
    """The folder a kit lives in: a leaf named for one drum ('02. Snare') is stepped out of."""
    parts = re.split(r"[\\/]", folder.rstrip("\\/"))
    leaf = " ".join(samplelib._words(parts[-1])) if parts else ""
    if len(parts) > 1 and any(s in leaf for s in _KIT_STEMS):
        parts = parts[:-1]
    return "\\".join(parts)


def choose_kit(style: str, choice: int = 1) -> dict:
    """A whole drum kit for a genre from the sample library: samples that belong together
    (one machine's hits in a folder, or one kit's folder), ranked by how well the kick,
    snare and hat measure against the genre's drum targets. Every sample is named for its
    lane. choice 2, 3... are the next-best kits. Live, 2026-11-14: a kit picked lane by
    lane from search results had a bike-lock click for a snare and a snare for a tom."""
    from . import genres
    from .genres import palettes

    g = genres.find(style)
    lofi_ok = any(w in f"{g.name} {g.family} {' '.join(g.aliases)}".lower()
                  for w in ("lo-fi", "lofi", "chiptune", "boom bap", "8-bit", "vaporwave"))
    families: dict[tuple[str, str | None], dict[str, list[dict]]] = {}
    for lane, role, _ in KIT_LANES:
        norm = _DRUM_LANE.get(role, role)
        for f in library.search(role=role, kind="one-shot"):
            roles = f.get("roles") or []
            if _name_says(roles, norm) is not None or _other_role_folder(f.get("folder") or "", norm):
                continue
            other = {"closed hat": "open hat", "open hat": "closed hat"}.get(lane)
            if other and (other in roles or other.split()[0] in samplelib._words(f["name"])) and lane not in roles:
                continue        # 'Open HiHat' is a hat, and not the closed one
            root, token = _kit_root(f.get("folder") or ""), _kit_family(f["name"])
            for key in ([(root, token)] if token else []) + [(root, None)]:
                families.setdefault(key, {}).setdefault(lane, []).append(f)
    whole = {k: v for k, v in families.items() if all(lane in v for lane in KIT_NEEDS)}
    if not whole:
        raise ValueError("the sample library has no folder or drum machine with a kick, a snare and a closed hat named as "
                         "such: give build_drum_kit the samples lane by lane (find_samples(role=...) lists them)")
    fresh: dict[str, dict] = {}

    def heard(f: dict) -> dict | None:
        a = f.get("analysis") or {}
        if a.get("v") != samplelib.ANALYSIS_VERSION:
            if len(fresh) >= KIT_LISTEN_MOST:
                return None
            try:
                a = f["analysis"] = fresh[f["path"]] = samplelib.analyze(f["path"])
            except Exception:  # noqa: BLE001
                return None
        return a if a.get("kind") == "one-shot" else None

    def lane_fits(lane: str, role: str, files: list[dict]) -> list[tuple[float, list[str], dict]]:
        target = None if lane == "open hat" else palettes.drum_target(g, _DRUM_LANE.get(role, role))
        out = []
        for f in files[:KIT_LISTEN_PER_LANE]:
            a = heard(f)
            if a is None:
                continue
            fit, why = samplelib.drum_fit(a, target) if target is not None and "sub_share" in a else (0.0, [])
            if a.get("lofi") and not lofi_ok:
                fit, why = fit + 2.0, why + ["lo-fi file"]
            if lane == "crash" and _crash_fit(a) is None:
                continue
            out.append((fit, why, f))
        low = lambda x: lane == "low tom" and not any(w in samplelib._words(x[2]["name"]) for w in ("low", "lo", "floor"))
        return sorted(out, key=lambda x: (x[0], low(x)))

    ranked = []
    for key, lanes in whole.items():
        fits = {lane: lane_fits(lane, role, lanes[lane]) for lane, role, _ in KIT_LANES if lane in lanes}
        if any(not fits.get(lane) for lane in KIT_NEEDS):
            continue
        score = sum(fits[lane][0][0] for lane in KIT_NEEDS)
        score += KIT_MISSING_COST * sum(1 for lane in ("open hat", "low tom", "crash") if not fits.get(lane))
        if key[1] is None:
            best = {_kit_family(fits[lane][0][2]["name"]) for lane in KIT_NEEDS}
            if len(best) == 1 and None not in best:
                continue        # the folder's best kit is one machine's: that machine is already a kit of its own
            score += KIT_FOLDER_COST + (KIT_PILE_COST if max(len(lanes[lane]) for lane in KIT_NEEDS) > KIT_PILE else 0)
        ranked.append((round(score, 2), key[1] is None, str(key), key, fits))
    library.remember_many(fresh)
    if not ranked:
        raise ValueError("none of the library's kits could be measured: give build_drum_kit the samples lane by lane")
    ranked.sort(key=lambda r: r[:3])
    score, _, _, key, fits = ranked[min(max(choice, 1), len(ranked)) - 1]

    def label(k: tuple[str, str | None]) -> str:
        parts = [x for x in re.split(r"[\\/]", k[0]) if x][-3:]
        where = " / ".join(x for i, x in enumerate(parts) if i == 0 or x != parts[i - 1])
        return f"{k[1]} ({where})" if k[1] else where

    borrowed = []
    if key[1] is not None:
        # What the machine has no sample for comes from its folder: a neighbour's tom or open hat.
        folder = families.get((key[0], None)) or {}
        for lane, role, _ in KIT_LANES:
            if lane in ("open hat", "low tom", "crash") and not fits.get(lane) and folder.get(lane):
                got = lane_fits(lane, role, folder[lane])
                if got:
                    fits[lane] = got[:1]
                    borrowed.append(f"{lane}: {got[0][2]['name']}")
        library.remember_many(fresh)

    samples: dict[str, str | list[str]] = {}
    off: dict[str, list[str]] = {}
    for lane, _, n in KIT_LANES:
        got = fits.get(lane) or []
        if not got:
            continue
        keep = [x for x in got if x[0] <= got[0][0] + 1.0][:n]
        samples[lane] = [x[2]["path"] for x in keep] if len(keep) > 1 else keep[0][2]["path"]
        if keep[0][1]:
            off[lane] = keep[0][1]
    acoustic = []
    if g.family in KIT_ACOUSTIC_FAMILIES and not any(w in g.name.lower() for w in KIT_MACHINE_WORDS):
        acoustic = [{"name": i.get("name"), "sfz_path": i.get("path")} for i in library.instruments(role="drums")[:4]]
    return {"kit": label(key), "style": g.name, "samples": samples, "fit": score,
            **({"acoustic_kits": acoustic, "acoustic_note": (
                f"{g.name} is usually played on a real kit, and the library has sampled ones: "
                "build_sampled_instrument(track, sfz_path=...) with one of acoustic_kits sounds like a band. This "
                "kit is drum-machine hits: right only for a programmed sound.")} if acoustic else {}),
            **({"off": off} if off else {}), **({"borrowed_from_its_folder": borrowed} if borrowed else {}),
            "other_kits": [label(r[3]) for r in ranked if r[3] != key][:4],
            "note": "fit 0 = kick, snare and hat all measure inside the style's drum targets; choice=2, 3... build the "
                    "other kits"}


def _remove_lanes(track: str | int, lanes: set[str]) -> list[str]:
    """Removes the samplers an earlier build_drum_kit left on the track for these lanes
    (named '<lane> - <sample>' or '<lane> layer - <sample>'), and says which. Live,
    2026-11-14: a kit rebuilt twice played four samples on every snare hit."""
    wanted = {lane.strip().lower() for lane in lanes}
    old = []
    for f in call("get_track_details", track=track).get("fx", []):
        lane, sep, _ = str(f.get("name", "")).partition(" - ")
        lane = lane.strip().lower()
        if sep and (lane in wanted or (lane.endswith(" layer") and lane[:-6] in wanted)):
            old.append(f)
    for f in sorted(old, key=lambda f: f["index"], reverse=True):   # last first: the others keep their numbers
        call("remove_fx", track=track, fx=f["index"])
    return [f["name"] for f in old]


@tool()
def build_drum_kit(
    track: Annotated[str | int, Field(description="An empty track, or one without another instrument")],
    samples: Annotated[dict[str, str | list[str]] | None, Field(description=(
        "Leave out (with style) and creaper picks a matched kit from the library. Or: drum lane -> sample file, or a list of 2-4 alternatives for the lane (velocity splits: the quietest "
        "sample on the softest hits, so a humanised part alternates between them and accents hit harder), e.g. "
        "{'kick': 'C:/.../kick1.wav', 'snare': ['.../snare a.wav', '.../snare b.wav'], 'closed hat': '...'}. "
        "Lanes: kick, snare, clap, rim, closed hat, pedal hat, open hat, low/mid/high tom, crash, ride, "
        "tambourine, cowbell, shaker, or any other name (placed from C4 up)"))] = None,
    layers: Annotated[dict[str, list[Layer]] | None, Field(description=(
        "Extra samples that play with every hit of a lane, at their own level: a click or a sub under the kick, "
        "a clap on the snare, e.g. {'kick': [{'path': '.../click.wav', 'gain_db': -8}]}"))] = None,
    trim_silence: Annotated[bool, Field(description="Report samples that start late (silence at the start)")] = True,
    velocity_db: Annotated[float, Field(ge=-40, le=0, description="Level at the softest velocity: -18 lets ghost notes and accents work, 0 ignores velocity")] = -18.0,
    release_s: Annotated[float | None, Field(gt=0, le=10, description="Cut each hit this long after its note ends (for samples with long tails, e.g. 0.2 kicks, 0.45 taiko); default: play the whole sample")] = None,
    fill_gaps: Annotated[bool, Field(description=(
        "Fill what the grooves need and the kit lacks, from the library: a crash lane when none is given, and a "
        "punch layer under a kick that has no attack. The result says what was added"))] = True,
    balance: Annotated[bool, Field(description=(
        "Set each lane's level from its sample's measured hit level so the kit comes out balanced (snare 2 dB "
        "under the kick, hats 10, cymbals 8: the targets measure_tracks judges a kit by) and trimmed to peak at "
        "-6 dBFS. False leaves every sampler at 0 dB, as the files are"))] = True,
    style: Annotated[str | None, Field(description=(
        "Without samples: the song's genre. creaper picks a whole kit that belongs together (one drum machine's "
        "hits, or one kit's folder) and fits the genre's drums; the result names it and the next-best kits"))] = None,
    choice: Annotated[int, Field(ge=1, le=20, description="With style: 1 = the best-fitting kit, 2 = the next, ...")] = 1,
) -> dict:
    """Builds a drum kit from sample files in REAPER's own sampler (ReaSamplOmatic5000
    on the General MIDI keys), so drum patterns and genre grooves land on the right
    sounds and every sample can be swapped by name later. A lane can have alternatives
    split by velocity (no machine-gun repeats, real dynamics) and layers that play with
    each hit (weight and snap a single sample lacks). Works with any samples, including
    the ones other instruments ship with. The quick way: style=<genre> without samples,
    and creaper picks a kit whose samples belong together and fit the genre (choice=2
    for the next one). By hand, find_samples(role=..., style=...) lists samples per lane. A missing crash lane and a kick with no attack are filled from
    the library (fill_gaps). Building again on the same track replaces the lanes named
    this time (their old samplers are removed, the result lists them under 'replaced')
    and keeps the others, so one lane can be swapped by building just that lane."""
    chosen = None
    if samples is None:
        if not style:
            raise ValueError("give samples (lane -> file), or style and creaper picks a matched kit for that genre")
        chosen = choose_kit(style, choice)
        samples = chosen["samples"]
    samples = dict(samples)
    layers = {k: list(v) for k, v in (layers or {}).items()}
    new_track = isinstance(track, str) and not any(t["name"] == track for t in call("get_project_overview").get("tracks", []))
    # Lanes kept from an earlier build keep their keys, and this call's lanes go around them
    # (a game sound job, 2026-11-25: a second call's own lane went on C4, where the first call's was).
    existing = {} if new_track else kit_existing_lanes(track)
    rebuilt = {k.strip().lower() for k in samples}
    added = fill_kit_gaps(samples, layers, crash=kit_needs_crash(set(existing) | rebuilt)) if fill_gaps else []
    pads, used = [], {n for lane, n in existing.items() if lane not in rebuilt}
    held = {n for lane, n in existing.items() if lane in rebuilt}     # a rebuilt lane's own key, kept for it
    extra = 60
    setup: list[dict] = []  # per pad: velocity band and level, set once the samplers exist
    for lane, given in samples.items():
        paths = [_check_audio(x) for x in (given if isinstance(given, list) else [given])]
        if not paths or len(paths) > 8:
            raise ValueError(f"give the '{lane}' lane 1 to 8 samples")
        key = lane.strip().lower()
        note = GM_LANES.get(key)
        if note is None:
            try:
                note = theory.drum_pitch(key)
            except ValueError:
                note = existing.get(key)        # a lane of its own, rebuilt, keeps its key
        if note is None or note in used:
            while extra in used or extra in held:
                extra += 1
            note = extra
        used.add(note)
        if len(paths) > 1:
            # Softest sample on the lowest velocities: alternatives double as velocity layers.
            levels = {}
            for x in paths:
                try:
                    levels[x] = samplelib.analyze(x).get("level_db")
                    if levels[x] is None:
                        clip, fs, _ = samplelib._load(x, seconds=1.0)
                        levels[x] = 10 * math.log10(float(np.mean(np.square(clip[: int(0.3 * fs)]))) + 1e-20)
                except Exception:  # noqa: BLE001
                    levels[x] = 0.0
            paths.sort(key=lambda x: levels[x])
        for x, (lo, hi) in zip(paths, velocity_bands(len(paths)) if len(paths) > 1 else [(1, 127)]):
            pads.append({"note": note, "path": x, "name": f"{lane} - {Path(x).stem}"})
            setup.append({"lane": lane, "min_vel": lo, "max_vel": hi, "gain_db": 0.0, "layer": False})
        for layer in (layers or {}).get(lane, []):
            lp = _check_audio(layer.path)
            pads.append({"note": note, "path": lp, "name": f"{lane} layer - {Path(lp).stem}"})
            setup.append({"lane": lane, "min_vel": 1, "max_vel": 127, "gain_db": layer.gain_db, "layer": True})
    unknown = set(layers or {}) - set(samples)
    if unknown:
        raise ValueError(f"layers for lanes that have no sample: {', '.join(sorted(unknown))}")
    levels = kit_levels(pads, setup) if balance else {}
    for cfg in setup:
        cfg["gain_db"] = round(cfg["gain_db"] + levels.get(cfg["lane"], {}).get("set_db", 0.0), 1)
    replaced: list[str] = []
    if new_track:
        call("create_track", name=track)
    else:
        replaced = _remove_lanes(track, {cfg["lane"] for cfg in setup})
    result = call("build_sampler_kit", timeout=120.0, track=track, pads=pads, velocity_db=velocity_db, release_s=release_s)
    for pad, cfg in zip(result.get("pads", []), setup):
        changes = []
        if (cfg["min_vel"], cfg["max_vel"]) != (1, 127):
            changes += [{"parameter": "Minimum velocity", "display_value": cfg["min_vel"]},
                        {"parameter": "Maximum velocity", "display_value": cfg["max_vel"]}]
        if cfg["gain_db"]:
            changes.append({"parameter": "Volume", "display_value": cfg["gain_db"]})
        if changes:
            call("set_fx_parameters", track=track, fx=pad["fx"], changes=changes)
    kit: dict = {}
    for p, cfg in zip(pads, setup):
        entry = kit.setdefault(cfg["lane"], {"key": f"{theory.midi_to_note(p['note'])} ({p['note']})", "samples": []})
        entry["samples"].append(Path(p["path"]).stem + (
            f" (layer, {cfg['gain_db']:+g} dB)" if cfg["layer"] else
            f" (velocity {cfg['min_vel']}-{cfg['max_vel']})" if (cfg["min_vel"], cfg["max_vel"]) != (1, 127) else ""))
    out = {"track": result.get("track"), "kit": kit,
           "note": "Lanes sit on General MIDI keys, so add_drum_pattern and add_genre_groove find them without a drum map."}
    if levels:
        out["levels"] = {lane: f"{v['set_db']:+.1f} dB" + (
            f" (hits {v['against_kick_db']:+.0f} dB against the kick, target {v['target_db']:+.0f})"
            if v["against_kick_db"] is not None else " (unmeasured: moved with the kit)")
            + (f" at the sampler's +{RS5K_VOLUME_MAX_DB:g} dB ceiling, so still under its target" if v.get("capped") else "")
            for lane, v in levels.items()}
        lowered = max((v.get("kit_lowered_db", 0.0) for v in levels.values()), default=0.0)
        if lowered:
            out["kit_lowered_db"] = lowered
            out["fader_note"] = (f"a lane needed more than the sampler's +{RS5K_VOLUME_MAX_DB:g} dB, so the whole kit is "
                                 f"{lowered:g} dB under -6 dBFS to keep the balance: raise the track's volume {lowered:g} dB")
        out["levels_note"] = ("each sampler's Volume set from its sample's measured hit level, the kit trimmed to peak "
                              "near -6 dBFS; the drum bus needs no EQ or gain to balance the lanes, so leave the "
                              "samplers alone unless measure_tracks' hit levels say otherwise")
    if any(len(v["samples"]) > 1 for v in kit.values()):
        out["tip"] = ("lanes with alternatives switch sample by velocity: give the part a feel (apply_feel) or "
                      "varied velocities so they alternate")
    if chosen:
        out["chosen"] = {k: chosen[k] for k in ("kit", "style", "fit", "off", "borrowed_from_its_folder", "other_kits",
                                                "note", "acoustic_kits", "acoustic_note") if k in chosen}
    if added:
        out["added"] = added
    if replaced:
        out["replaced"] = replaced
    warnings = kit_warnings(samples, layers, crash=kit_needs_crash(set(existing) | {k.strip().lower() for k in samples}))
    if warnings:
        out["warnings"] = warnings
    if trim_silence:
        late = []
        for p in pads:
            try:
                a = samplelib.analyze(p["path"])
            except Exception:  # noqa: BLE001
                continue
            if a.get("starts_late_ms", 0) >= 8:
                late.append(f"{p['name']} starts {a['starts_late_ms']:.0f} ms late")
        if late:
            out["timing"] = late + ["Trim the sample start in ReaSamplOmatic5000 (or pick another sample)."]
    return out


# ------------------------------------------------------- sampled instruments

NOTE_IN_NAME = re.compile(r"(?<![A-Za-z])([A-Ga-g])([#b]?)(-?\d)(?![0-9])")


def note_from_name(name: str) -> int | None:
    """The note a sample's file name claims (the last one in it): 'CS_Violas_Sus_F_CL2_F#3_D' -> F#3."""
    found = NOTE_IN_NAME.findall(Path(name).stem.replace("-", "_"))
    if not found:
        return None
    letter, accidental, octave = found[-1]
    try:
        return theory.note_to_midi(f"{letter.upper()}{accidental}{octave}")
    except ValueError:
        return None


def measure_root(path: str) -> float | None:
    """The pitch a sample actually plays (MIDI, with cents), measured on its steady part."""
    x, fs, _ = samplelib._load(path, seconds=12.0)
    if not len(x):
        return None
    level = np.abs(x)
    sounding = np.nonzero(level > level.max() * 0.05)[0]
    if not len(sounding):
        return None
    a, b = sounding[0], sounding[-1]
    span = b - a
    readings = []
    for k in range(5):
        start = a + int(span * (0.15 + 0.1 * k))
        seg = x[start: start + int(0.2 * fs)]
        hz, clarity = samplelib.vocal_pitch(seg, fs, fmin=28.0, fmax=2200.0)
        if hz and clarity >= 0.8:
            readings.append(69 + 12 * np.log2(hz / 440))
    if not readings:
        return None
    root = float(np.median(readings))
    # A reading an octave low has no odd harmonics (1x, 3x, 5x of it): then it's an octave up.
    seg = x[a + int(span * 0.2): a + int(span * 0.2) + int(min(1.0, span / fs * 0.6) * fs)]
    if len(seg) > fs // 10:
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
        freqs = np.fft.rfftfreq(len(seg), 1 / fs)
        f0 = 440 * 2 ** ((root - 69) / 12)

        def peak(h: float) -> float:
            band = (freqs > h * 0.97) & (freqs < h * 1.03)
            return float(spec[band].max()) if band.any() else 0.0
        odd, even = max(peak(f0), peak(3 * f0), peak(5 * f0)), max(peak(2 * f0), peak(4 * f0), peak(6 * f0))
        if even > 0 and odd < even * 0.03:
            root += 12
    return round(root, 2)


def plan_zones(roots: list[tuple[str, float]], reach: int = 6, low: int | None = None,
               high: int | None = None) -> list[dict]:
    """Key ranges for samples with known roots: split halfway between neighbours, the
    outer ones reaching `reach` semitones beyond their roots (or to low/high)."""
    ordered = sorted(roots, key=lambda r: r[1])
    zones = []
    for i, (path, root) in enumerate(ordered):
        lo = (round(root) - reach if low is None else low) if i == 0 else zones[-1]["hi"] + 1
        if i + 1 < len(ordered):
            hi = int((round(root) + round(ordered[i + 1][1])) // 2)
        else:
            hi = round(root) + reach if high is None else high
        zones.append({"path": path, "root": root, "lo": max(0, int(lo)), "hi": min(127, int(hi))})
    return [z for z in zones if z["lo"] <= z["hi"]]


def _frames(path: str) -> tuple[int, int]:
    info = sf.info(path)
    return info.frames, info.samplerate


def layered_zones(roots: list[tuple[str, float]], names: dict[str, tuple[str, int | None, int | None]],
                  reach: int, low: int | None, high: int | None) -> list[dict]:
    """Zones for samples whose names mark velocity layers (pp, mf, ff, soft, v2...) and
    round robins (rr1, rr2...): the key ranges from one sample of each pitch, each of a
    pitch's layers its share of the velocities, a zone's round robins in one sampler,
    which picks among them by velocity (RS5k's round-robin setting changed nothing in a
    REAPER 7.58 render, 2026-11-12)."""
    by_base: dict[str, list[tuple[str, float, int | None, int | None]]] = {}
    for path, root in roots:
        base, rank, rr = names[path]
        by_base.setdefault(base, []).append((path, root, rank, rr))
    reps = [(base, takes[0][1]) for base, takes in by_base.items()]
    out = []
    for zone in plan_zones(reps, reach, low, high):
        takes = by_base[zone["path"]]
        layers: dict[int | None, list] = {}
        for t in takes:
            layers.setdefault(t[2], []).append(t)
        # Split among the layers this pitch has, so a note recorded soft only still plays loud.
        ranges = velocity_ranges_for([r for r in layers if r is not None])
        for rank, group in layers.items():
            group.sort(key=lambda t: t[3] or 0)
            z = {"path": group[0][0], "root": group[0][1], "lo": zone["lo"], "hi": zone["hi"]}
            if rank is not None and len(ranges) > 1:
                z["lovel"], z["hivel"] = ranges[rank]
            if len(group) > 1:
                z["files"] = [t[0] for t in group]
            out.append(z)
    return out


def velocity_ranges_for(ranks: list[int]) -> dict[int, tuple[int, int]]:
    from .sfz import velocity_ranges

    return velocity_ranges(ranks) if ranks else {}


@tool()
def build_sampled_instrument(
    track: Annotated[str, Field(description="Track to put it on (created if there's none by that name)")],
    samples: Annotated[list[str] | None, Field(max_length=96, description=(
        "Pitched samples of one instrument and articulation, e.g. a multisample set from find_samples "
        "(cello sustains at several pitches); one sample works too, over a smaller range. Names marking "
        "velocity layers (pp, mf, ff, soft, loud, v1-v4) and round robins (rr1, rr2) are layered"))] = None,
    sfz_path: Annotated[str | None, Field(description=(
        "Or an .sfz instrument file of the user's: its key and velocity zones, round robins and loops"))] = None,
    reach: Annotated[int, Field(ge=1, le=12, description="Semitones the lowest and highest samples stretch beyond their pitch (past ~6 they sound unnatural)")] = 6,
    low_note: Annotated[str | int | None, Field(description="Or the lowest note to cover, e.g. 'C2'")] = None,
    high_note: Annotated[str | int | None, Field(description="And the highest, e.g. 'G5'")] = None,
    release_s: Annotated[float, Field(ge=0.01, le=10, description="Release after note-off (strings ~0.3, pizzicato/plucks ~0.15, pads ~1)")] = 0.3,
    velocity_db: Annotated[float, Field(ge=-40, le=0, description="Level at the softest velocity: -18 is expressive, 0 ignores velocity")] = -18.0,
    tighten_attack_ms: Annotated[float | None, Field(ge=5, le=200, description=(
        "Trim each sample's slow onset so notes speak within this many ms. Bowed and blown sustains swell in "
        "over 135-215 ms, which smears notes of a beat or less and sounds fake on a moving line: 40-60 for a "
        "solo line or countermelody, leave unset for held chords and pads"))] = None,
) -> dict:
    """Builds a playable instrument from pitched sample files (strings, brass,
    pizzicato, choir, a sampled synth...): each sample covers a stretch of keys and
    follows the keyboard, tuned from the pitch it actually plays (measured by ear,
    with cents; sample file names are sometimes an octave off), with velocity
    response, note-offs and a release. Better than build_drum_kit for melodic parts,
    which plays each sample on one key at its own pitch. An .sfz file (sfz_path) gives
    its own zones; samples' names give velocity layers and round robins; WAV loop points
    (the smpl chunk) keep sustains going while a note is held. A section sample (Ens,
    Section, Tutti) is many players: for a solo line prefer a solo sample, and either way
    write the phrase's notes to touch the next (legato) with release_s ~0.2; gaps between
    bowed notes and slow swells were heard as 'kinda fake'."""
    from . import sfz

    if sfz_path:
        zones = sfz.load(sfz_path, _frames)
        return _build(track, zones, release_s, velocity_db, [], source=Path(sfz_path).name,
                      tighten_attack_ms=tighten_attack_ms)
    if not samples:
        raise ValueError("give the samples, or an .sfz file (sfz_path)")
    roots, report = [], []
    names = {}
    for path in (_check_audio(p) for p in samples):
        names[path] = sfz.name_layers(Path(path).name)
        measured = measure_root(path)
        named = note_from_name(path)
        entry: dict = {"sample": Path(path).name}
        if measured is None and named is None:
            entry["skipped"] = "no clear pitch, and none in its name"
        else:
            root = measured if measured is not None else float(named)
            entry["plays"] = theory.midi_to_note(round(root))
            if measured is not None:
                entry["cents_off"] = int(round((measured - round(measured)) * 100))
            else:
                entry["note"] = "pitch taken from the file name (couldn't measure it)"
            if measured is not None and named is not None and round(measured) != named:
                diff = round(measured) - named
                entry["name_says"] = theory.midi_to_note(named) + (
                    " (an octave off)" if abs(diff) == 12 else f" ({diff:+d} semitones off)")
            roots.append((path, root))
        report.append(entry)
    if not roots:
        raise ValueError("none of those samples has a pitch to build an instrument from")
    low = theory.note_to_midi(low_note) if low_note is not None else None
    high = theory.note_to_midi(high_note) if high_note is not None else None
    if any(rank is not None or rr is not None for _, rank, rr in names.values()):
        zones = layered_zones(roots, names, reach, low, high)
    else:
        zones = plan_zones(roots, reach, low, high)
    for z in zones:
        if z["path"].lower().endswith(".wav"):
            found = sfz.wav_loop(z["path"])
            if found and "start" in found:
                z.update(sfz.loop_fields((found["start"], found["end"]), *_frames(z["path"])))
    return _build(track, zones, release_s, velocity_db, report, tighten_attack_ms=tighten_attack_ms)


def _build(track: str, zones: list[dict], release_s: float, velocity_db: float, report: list[dict],
           source: str | None = None, tighten_attack_ms: float | None = None) -> dict:
    attack = tighten(zones, tighten_attack_ms if tighten_attack_ms is not None else 1e9)
    overview = call("get_project_overview")
    if not any(t["name"] == track for t in overview.get("tracks", [])):
        call("create_track", name=track)
    for z in zones:
        z["name"] = f"{Path(z['path']).stem[:24]} {theory.midi_to_note(z['lo'])}-{theory.midi_to_note(z['hi'])}" + (
            f" v{z['lovel']}-{z['hivel']}" if "lovel" in z else "")
    level = instrument_level(zones)
    gain_db = level["trim_db"] if level and abs(level["trim_db"]) >= 0.5 else None
    result = call("build_sampled_instrument", timeout=180.0, track=track, zones=zones,
                  release_s=release_s, velocity_db=velocity_db, gain_db=gain_db)
    if gain_db is not None and result.get("gain_db") is None:
        # An older bridge ignores gain_db: set each zone's Volume from here instead.
        for zone in result.get("zones") or []:
            call("set_fx_parameters", track=track, fx=zone["fx"],
                 changes=[{"parameter": "Volume", "display_value": gain_db}])
    if attack["trimmed"] and result.get("trimmed") is None:
        # An older bridge ignores the start offsets: set them from here.
        for z, zone in zip(zones, result.get("zones") or []):
            if "start_frac" in z:
                call("set_fx_parameters", track=track, fx=zone["fx"],
                     changes=[{"parameter": "Sample start offset", "value": z["start_frac"]},
                              {"parameter": "Attack", "display_value": z["attack_ms"]}])
    stretched = [z for z in zones if max(round(z["root"]) - z["lo"], z["hi"] - round(z["root"])) > 6]
    lo, hi = min(z["lo"] for z in zones), max(z["hi"] for z in zones)

    def describe(z: dict) -> dict:
        d = {"keys": f"{theory.midi_to_note(z['lo'])}-{theory.midi_to_note(z['hi'])}",
             "root": theory.midi_to_note(round(z["root"])), "sample": Path(z["path"]).name}
        if "lovel" in z:
            d["velocity"] = f"{z['lovel']}-{z['hivel']}"
        if z.get("files"):
            d["round_robin"] = len(z["files"])
        if z.get("loop"):
            d["loops"] = True
        return d

    out = {"track": result["track"], "plays": f"{theory.midi_to_note(lo)} to {theory.midi_to_note(hi)}",
           "zones": [describe(z) for z in zones][:48]}
    if len(zones) > 48:
        out["zones_shown"] = f"48 of {len(zones)}"
    if level:
        out["level"] = (f"the loudest sample peaks at {level['loudest_peak_db']:g} dBFS; the samplers are set "
                        f"{level['trim_db']:+g} dB so a full-velocity note peaks near {INSTRUMENT_PEAK_DB:g} dBFS "
                        "(auto_mix balances it against the band from there)")
    if source:
        out["sfz"] = source
    if attack["before_ms"] is not None:
        if tighten_attack_ms is not None:
            out["attack"] = (f"notes speak in about {attack['after_ms']} ms (the samples took {attack['before_ms']}); "
                             f"{attack['trimmed']} of {len(zones)} zones trimmed"
                             + (f", {attack['looped']} looped zones kept their start" if attack["looped"] else ""))
        elif attack["before_ms"] > SLOW_ONSET_MS:
            out["attack"] = (f"these samples take about {attack['before_ms']} ms to speak: right for held chords and "
                             "pads, but a moving line of beat-long notes smears and sounds fake. For a line, delete "
                             "the track and build again with tighten_attack_ms=50")
    if report:
        out["samples"] = report
    layers = sorted({(z["lovel"], z["hivel"]) for z in zones if "lovel" in z})
    if layers:
        out["velocity_layers"] = len(layers)
    if stretched:
        out["note"] = ("some zones stretch a sample more than 6 semitones, which can sound unnatural: "
                       + ", ".join(Path(z["path"]).name for z in stretched) + ". More samples in between help.")
    return out
