import os
from pathlib import Path

import drum_synth as d
import numpy as np
import pytest
import soundfile as sf

from creaper import project_tools, samplelib


def test_names():
    assert samplelib.bpm_from_name("Funky Drum Loop 96bpm") == 96
    assert samplelib.bpm_from_name("break_174_dnb loop") == 174
    assert samplelib.bpm_from_name("Kick 808") is None
    assert samplelib.key_from_name("Pad Am 120bpm") == "A minor"
    assert samplelib.key_from_name("Chords_F#min_loop") == "F# minor"
    assert samplelib.key_from_name("Lead C maj") == "C major"
    assert samplelib.key_from_name("Kick A") is None
    assert "kick" in samplelib.roles_from_name("XOX kick1")
    assert "open hat" in samplelib.roles_from_name("HHOPEN3")
    assert "closed hat" in samplelib.roles_from_name("rd-6 closedhat")
    assert "snare" in samplelib.roles_from_name("SNAREA12")


def test_instrument_kinds_from_library_names():
    kinds = samplelib.instrument_kinds
    assert kinds("CelloEnsSusVib") == ["strings"] and kinds("SViolinPizz") == ["strings"]
    assert kinds("FHornSus") == ["brass"] and kinds("BassoonStac") == ["woodwinds"]
    assert kinds("EGuitarFSBS-dist1 bridge 20220911", "FreePats Distorted Guitar 1") == ["guitar"]
    assert kinds("Black_Pearl_2023_repack", "AVL Drumkits/BLACK_PEARL_2023_repack") == ["drum kit"]
    assert kinds("Timpani") == ["percussion"] and kinds("Harp") == ["harp"]
    # Whole words: a harpsichord isn't a harp, a bassoon isn't a bass, an upright bass isn't a piano.
    assert kinds("Harpsichord") == ["keys"] and kinds("UprightBass") == ["bass"] and kinds("VSUpright1") == ["keys"]
    assert kinds("Bass Fat Pizzicato", "Augmented STRINGS") == ["strings", "bass"]
    assert kinds("Thorn Pad") == [] and kinds("Tubular Bells") == ["percussion"]
    assert kinds("FSS-SteelStringGuitar-20200521", "FreePats Steel-String Acoustic Guitar") == ["guitar"]   # not strings


def test_sfz_instruments_are_checked_once_per_file_version(tmp_path, monkeypatch):
    root = tmp_path / "samples"
    _sfz(root, "Cello", "c.wav")
    _sfz(root, "Broken", "gone.wav", write_sample=False)
    checks = []
    real = samplelib.playable_sfz
    monkeypatch.setattr(samplelib, "playable_sfz", lambda p: checks.append(p) or real(p))
    lib = samplelib.SampleLibrary(tmp_path / "data")
    lib.set_folders([str(root)])
    assert [i["name"] for i in lib.index()["instruments"]] == ["Cello"] and len(checks) == 2
    checks.clear()
    lib._save_index({**lib.index(), "built": "old", "partial": True})   # a rebuild without refresh
    assert [i["name"] for i in lib.index()["instruments"]] == ["Cello"] and checks == []
    lib.index(refresh=True)                      # refresh= re-checks both (a sample may have arrived)
    assert sorted(os.path.basename(c) for c in checks) == ["Broken.sfz", "Cello.sfz"]


def _sfz(folder, name, sample="s.wav", write_sample=True):
    """An .sfz instrument with one region (and, unless asked not to, its sample)."""
    folder.mkdir(parents=True, exist_ok=True)
    if write_sample:
        sf.write(str(folder / sample), np.zeros(4410, dtype="float32"), 44100)
    (folder / f"{name}.sfz").write_text(f"<region> sample={sample} key=36\n")


def test_the_index_lists_sfz_instruments_and_find_samples_offers_them(tmp_path, monkeypatch):
    from creaper import sample_tools

    root = tmp_path / "samples"
    _sfz(root / "AVL Drumkits" / "Kit", "Black_Pearl", "kick.wav")
    _sfz(root / "Orchestra", "CelloEnsSusVib", "c.wav")
    lib = samplelib.SampleLibrary(tmp_path / "data")
    lib.set_folders([str(root)])
    assert {i["name"]: i["kinds"] for i in lib.index()["instruments"]} == {
        "Black_Pearl": ["drum kit"], "CelloEnsSusVib": ["strings"]}
    assert [i["name"] for i in lib.instruments(None, "snare")] == ["Black_Pearl"]
    assert [i["name"] for i in lib.instruments("cello", None)] == ["CelloEnsSusVib"]
    assert lib.instruments(None, None) == [] and lib.instruments(None, "guitar") == []
    monkeypatch.setattr(sample_tools, "library", lib)
    out = sample_tools.find_samples(role="strings", listen=False)
    assert out["instruments"][0]["sfz_path"].endswith("CelloEnsSusVib.sfz") and "tip" not in out
    assert "build_sampled_instrument" in out["instruments_note"]


def test_instruments_named_for_the_role_come_before_ones_in_a_folder_named_for_it(tmp_path):
    root = tmp_path / "samples"
    _sfz(root / "Augmented STRINGS" / "Factory", "Bizarre Radio FM")     # a texture in a strings folder
    _sfz(root / "VSCO", "SViolinVib")
    lib = samplelib.SampleLibrary(tmp_path / "data")
    lib.set_folders([str(root)])
    assert [i["name"] for i in lib.instruments(None, "strings")] == ["SViolinVib", "Bizarre Radio FM"]


def test_an_sfz_missing_its_samples_isnt_listed(tmp_path):
    root = tmp_path / "samples"
    _sfz(root, "Broken Cello", "gone.wav", write_sample=False)
    _sfz(root, "Cello", "c.wav")
    lib = samplelib.SampleLibrary(tmp_path / "data")
    lib.set_folders([str(root)])
    assert [i["name"] for i in lib.index()["instruments"]] == ["Cello"]


def test_an_index_from_before_instruments_is_rebuilt(tmp_path):
    root = tmp_path / "samples"
    _sfz(root, "Guitar", "g.wav")
    lib = samplelib.SampleLibrary(tmp_path / "data")
    lib.set_folders([str(root)])
    lib._save_index({"folders": [str(root)], "built": "old", "files": []})
    assert [i["name"] for i in lib.index()["instruments"]] == ["Guitar"]


def _drum_loop(bpm: float, bars: int = 2) -> np.ndarray:
    beat = 60 / bpm
    n = int(bars * 4 * beat * d.FS)
    x = np.zeros(n + d.FS)
    kick, hat, snare = d.kick(0.4), d.closed_hat(0.2) * 0.5, d.snare(0.3)
    for i in range(bars * 8):  # 8th notes
        t = int(i * beat / 2 * d.FS)
        x[t: t + len(hat)] += hat
        if i % 4 == 0:
            x[t: t + len(kick)] += kick
        if i % 4 == 2:
            x[t: t + len(snare)] += snare
    return x[:n] * 0.5


@pytest.mark.parametrize("bpm", [90, 120, 140, 174])
def test_loop_tempo(bpm):
    x = _drum_loop(bpm)
    est, _ = samplelib.estimate_bpm(x, d.FS, len(x) / d.FS)
    assert est == pytest.approx(bpm, rel=0.02)


def test_loop_key():
    t = np.arange(int(4 * d.FS)) / d.FS
    x = sum(np.sin(2 * np.pi * f * t) for f in (220.0, 261.63, 329.63)) / 3  # A minor triad
    x += 0.5 * sum(np.sin(2 * np.pi * f * t) for f in (293.66, 349.23, 440.0)) / 3 * (t > 2)  # D minor
    assert samplelib.estimate_key(x, d.FS)[0]["key"] in ("A minor", "C major", "D dorian", "A dorian")


def test_analyze_files(tmp_path):
    loop = tmp_path / "Drum Loop 120bpm.wav"
    sf.write(str(loop), _drum_loop(120), d.FS)
    kick = tmp_path / "kick1.wav"
    sf.write(str(kick), d.kick(), d.FS)
    a = samplelib.analyze(str(loop))
    assert a["kind"] == "loop" and a["bpm"] == pytest.approx(120, rel=0.02) and a["bars_at_4_4"] == pytest.approx(2, abs=0.05)
    k = samplelib.analyze(str(kick))
    assert k["kind"] == "one-shot" and k["sounds_like"] == "kick"

    lib = samplelib.SampleLibrary(tmp_path / "cfg")
    lib.set_folders([str(tmp_path)])
    idx = lib.index(refresh=True)
    assert {f["name"] for f in idx["files"]} == {"Drum Loop 120bpm", "kick1"}
    assert [f["name"] for f in lib.search(role="kick")] == ["kick1"]
    assert [f["name"] for f in lib.search(kind="loop", bpm=60)] == ["Drum Loop 120bpm"]  # half time matches


def test_program_names():
    assert project_tools._program_number("Electric Piano 1") == 5
    assert project_tools._program_number(1) == 1
    assert project_tools._program_number("marimba") == 13
    with pytest.raises(ValueError):
        project_tools._program_number("piano")  # ambiguous
    with pytest.raises(ValueError):
        project_tools._program_number(200)


def test_short_hits_analyze_without_crashing(tmp_path):
    """An envelope shorter than the smoothing window used to crash analyze (FM Perc 1.wav)."""
    import numpy as np
    import soundfile as sf
    from creaper import samplelib
    fs = 44100
    hit = np.exp(-np.arange(int(0.12 * fs)) / (0.02 * fs)) * np.random.default_rng(0).standard_normal(int(0.12 * fs))
    path = tmp_path / "perc.wav"
    sf.write(str(path), hit * 0.5, fs)
    for n in range(8, 16):
        assert samplelib.onset_envelope(np.zeros(2048 + 512 * n), fs).shape == (n,)
    assert samplelib.analyze(str(path))["kind"] == "one-shot"


def test_kit_keys_match_the_pattern_lanes():
    """build_drum_kit put the toms on other keys than add_drum_pattern plays them on."""
    from creaper import theory
    from creaper.sample_tools import GM_LANES
    for lane, note in GM_LANES.items():
        try:
            assert theory.drum_pitch(lane) == note, lane
        except ValueError:
            pass  # a lane add_drum_pattern doesn't name


def test_parallel_searches_dont_fight_over_the_index(tmp_path):
    """Claude's parallel find_samples calls failed with 'Access denied' on the shared index."""
    import json
    import threading
    from creaper.samplelib import SampleLibrary
    lib = SampleLibrary(tmp_path)
    files = [{"path": f"C:/s/{i}.wav", "name": str(i)} for i in range(40)]
    lib._save_index({"folders": [], "files": files})
    errors = []

    def worker(k):
        try:
            for i in range(k, 40, 8):
                lib.remember(f"C:/s/{i}.wav", {"kind": "one-shot", "n": i})
                lib._load_index()
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    saved = json.loads(lib.index_path.read_text(encoding="utf-8"))
    assert all(f.get("analysis", {}).get("n") == i for i, f in enumerate(saved["files"]))
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("name,key", [
    ("Pad_in_D_minor", "D minor"),     # was D major: "_" wasn't allowed before "minor"
    ("Main_B_loop_120", None),         # was B major: "in" inside "Main"
    ("Latin_A_perc", None),            # was A major: "in" inside "Latin"
    ("Rain_in_a_jar_vox", None),       # was A major: a lowercase "a" taken for a key
    ("Guitar key E", "E major"),
    ("Lead in Bb", "Bb major"),
    ("Strings_C_major_90bpm", "C major"),
])
def test_keys_from_names_dont_misfire(name, key):
    assert samplelib.key_from_name(name) == key


def test_very_short_samples_can_be_analysed(tmp_path):
    # A 23 ms click is shorter than the 2048-sample analysis window, which scipy refused.
    import numpy as np
    import soundfile as sf

    from creaper import perception
    fs = 44100
    click = np.zeros(1000)
    click[:40] = np.hanning(40)
    path = tmp_path / "click.wav"
    sf.write(str(path), click, fs)
    assert samplelib.onset_envelope(click, fs) is not None
    assert samplelib.analyze(str(path))
    assert perception.spectrogram_png(click, fs)[:4] == b"\x89PNG"



# ------------------------------------------------------- drums by measurement

FS44 = 44100


def _kick(fs=FS44):
    t = np.arange(int(0.6 * fs)) / fs
    body = np.sin(2 * np.pi * (50 + 80 * np.exp(-t * 40)) * t) * np.exp(-t * 6)
    click = np.random.default_rng(0).standard_normal(t.size) * np.exp(-t * 400) * 0.6
    return 0.8 * (body + click)


def _hat(fs=FS44):
    t = np.arange(int(0.15 * fs)) / fs
    return 0.5 * np.random.default_rng(1).standard_normal(t.size) * np.exp(-t * 40)


def test_hit_measures_tell_a_kick_from_a_hat():
    kick, hat = samplelib.hit_measures(_kick(), FS44), samplelib.hit_measures(_hat(), FS44)
    assert kick["sub_share"] > 0.4 and hat["sub_share"] < 0.05
    assert kick["punch_db"] > 3
    assert hat["top_hz"] > 15000


def test_lofi_files_are_flagged(tmp_path):
    import soundfile as sf
    from scipy import signal
    sf.write(str(tmp_path / "clean.wav"), _hat(), FS44, subtype="PCM_24")
    sf.write(str(tmp_path / "eight.wav"), _hat(), FS44, subtype="PCM_U8")
    low_rate = signal.resample_poly(_hat(), 1, 2)  # an old sampler's 22 kHz file
    sf.write(str(tmp_path / "dull.wav"), low_rate, FS44 // 2, subtype="PCM_16")
    sf.write(str(tmp_path / "kick.wav"), _kick(), FS44, subtype="PCM_24")
    assert not samplelib.analyze(str(tmp_path / "kick.wav")).get("lofi")  # a kick has no top end anyway
    clean, eight, dull_ = (samplelib.analyze(str(tmp_path / n)) for n in ("clean.wav", "eight.wav", "dull.wav"))
    assert not clean.get("lofi") and clean["bit_depth"] == 24 and clean["v"] == samplelib.ANALYSIS_VERSION
    assert eight["lofi"] and eight["bit_depth"] == 8
    assert dull_["lofi"]


def test_drum_fit_scores_against_a_genre_target():
    from creaper import genres
    from creaper.genres import palettes
    house_kick = palettes.palette(genres.find("house")).drums["kick"]
    good = {"sub_share": 0.9, "decay_s": 0.3, "punch_db": 5}
    thin = {"sub_share": 0.05, "decay_s": 0.3, "punch_db": 5}
    assert samplelib.drum_fit(good, house_kick) == (0.0, [])
    score, why = samplelib.drum_fit(thin, house_kick)
    assert score > 2 and "sub share" in why[0]
    # A waveform with no tail to read ranked as a perfect kick: now it costs.
    score, why = samplelib.drum_fit({"sub_share": 0.9, "decay_s": None, "punch_db": 5}, house_kick)
    assert score == samplelib.UNMEASURED_DECAY_COST and "decay unmeasured" in why[0]


def test_every_genre_ranks_its_drums_and_synth_waveforms_stay_out(tmp_path, monkeypatch):
    """Pop had no palette, so a 90s pop kick search went unranked and the top results were
    Arturia wavetable cycles that 'sound like' a kick, then a sub-only LinnDrum hit."""
    import soundfile as sf
    from creaper import genres, server  # noqa: F401
    from creaper import sample_tools
    from creaper.genres import palettes
    for g in genres.GENRES:
        for lane in ("kick", "snare", "clap", "hat"):
            assert palettes.drum_target(g, lane) is not None, (g.name, lane)
    assert palettes.drum_target(genres.find("house"), "kick") is palettes.PALETTES["house"].drums["kick"]
    assert palettes.drum_target(genres.find("pop"), "kick") is palettes.FAMILY_DRUMS["pop"]["kick"]
    assert palettes.drum_target(genres.find("pop"), "tom") is None
    hits, waves = tmp_path / "hits", tmp_path / "Factory" / "Wavetables"
    hits.mkdir(), waves.mkdir(parents=True)
    sf.write(str(waves / "BD Smash.wav"), _kick()[: FS44 // 8], FS44, subtype="PCM_24")   # a kick's first cycles
    sf.write(str(hits / "deep kick.wav"), _kick(), FS44, subtype="PCM_24")
    lib = samplelib.SampleLibrary(tmp_path / "cfg")
    lib.set_folders([str(tmp_path)])
    monkeypatch.setattr(sample_tools, "library", lib)
    out = sample_tools.find_samples(role="kick", style="pop")
    assert [s["name"] for s in out["shown"]] == ["deep kick"] and "fit" in out["shown"][0]
    assert [s["name"] for s in sample_tools.find_samples(search="BD")["shown"]] == ["BD Smash"]   # by name, still there


def test_find_samples_ranks_kicks_for_the_style(tmp_path, monkeypatch):
    import soundfile as sf
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    folder = tmp_path / "kicks"
    folder.mkdir()
    sf.write(str(folder / "a thin kick.wav"), _hat(), FS44, subtype="PCM_24")   # named kick, sounds like a click
    sf.write(str(folder / "b deep kick.wav"), _kick(), FS44, subtype="PCM_24")
    lib = samplelib.SampleLibrary(tmp_path / "cfg")
    lib.set_folders([str(folder)])
    monkeypatch.setattr(sample_tools, "library", lib)
    out = sample_tools.find_samples(role="kick", style="house")
    assert [s["name"] for s in out["shown"]][0].startswith("b deep kick")
    assert out["shown"][0]["fit"]["score"] <= out["shown"][1]["fit"]["score"]


def test_velocity_bands_cover_every_velocity_once():
    from creaper import server  # noqa: F401
    from creaper.sample_tools import velocity_bands
    assert velocity_bands(1) == [(1, 127)]
    for n in (2, 3, 4):
        bands = velocity_bands(n)
        assert bands[0][0] == 1 and bands[-1][1] == 127
        assert all(b[0] == a[1] + 1 for a, b in zip(bands, bands[1:]))


def test_build_drum_kit_with_alternatives_and_layers(tmp_path, monkeypatch):
    import soundfile as sf
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    loud, soft, click = tmp_path / "snare loud.wav", tmp_path / "snare soft.wav", tmp_path / "click.wav"
    sf.write(str(loud), _hat() * 1.0, FS44)
    sf.write(str(soft), _hat() * 0.2, FS44)
    sf.write(str(click), _hat(), FS44)
    kick = tmp_path / "kick.wav"
    sf.write(str(kick), _kick(), FS44)
    calls = []

    def fake_call(cmd, **kw):
        calls.append((cmd, kw))
        if cmd == "get_project_overview":
            return {"tracks": [{"name": "Drums"}]}
        if cmd == "build_sampler_kit":
            return {"track": {"name": "Drums"}, "pads": [{"fx": i + 1, "note": p["note"]} for i, p in enumerate(kw["pads"])]}
        return {}
    monkeypatch.setattr(sample_tools, "call", fake_call)
    out = sample_tools.build_drum_kit(track="Drums", samples={"kick": str(kick), "snare": [str(loud), str(soft)]},
                                      layers={"kick": [sample_tools.Layer(path=str(click), gain_db=-9)]}, trim_silence=False,
                                      fill_gaps=False)     # not the user's library's crash
    pads = next(kw for cmd, kw in calls if cmd == "build_sampler_kit")["pads"]
    assert [p["note"] for p in pads] == [36, 36, 38, 38]          # the layer shares the kick's key
    sets = [kw for cmd, kw in calls if cmd == "set_fx_parameters"]
    by_fx = {kw["fx"]: {c["parameter"]: c["display_value"] for c in kw["changes"]} for kw in sets}
    # Balanced at build time: the snare's hits measure 6.9 dB under the kick's and belong 2 under, so it
    # comes up 4.9 dB; then the kit is trimmed so its loudest full-velocity hit (that snare) peaks at -6.
    kick_db = by_fx[1]["Volume"]
    assert kick_db == pytest.approx(-10.9, abs=0.2)
    assert by_fx[2] == {"Volume": pytest.approx(kick_db - 9, abs=0.01)}            # the kick's click layer, 9 under its lane
    assert by_fx[3] == {"Minimum velocity": 1, "Maximum velocity": 64, "Volume": pytest.approx(-6.0, abs=0.2)}
    assert by_fx[4] == {"Minimum velocity": 65, "Maximum velocity": 127, "Volume": by_fx[3]["Volume"]}
    assert out["levels"]["snare"].startswith("-6.0 dB (hits -7 dB against the kick, target -2)")
    assert out["kit"]["snare"]["samples"] == ["snare soft (velocity 1-64)", "snare loud (velocity 65-127)"]
    assert len(out["warnings"]) == 1 and out["warnings"][0].startswith("no crash lane")
    calls.clear()
    plain = sample_tools.build_drum_kit(track="Drums", samples={"kick": str(kick), "snare": [str(loud), str(soft)]},
                                        layers={"kick": [sample_tools.Layer(path=str(click), gain_db=-9)]},
                                        trim_silence=False, balance=False)
    sets = {kw["fx"]: {c["parameter"]: c["display_value"] for c in kw["changes"]} for cmd, kw in calls if cmd == "set_fx_parameters"}
    assert sets[2] == {"Volume": -9} and 1 not in sets and "levels" not in plain   # as the files come
    with pytest.raises(ValueError, match="layers for lanes that have no sample"):
        sample_tools.build_drum_kit(track="Drums", samples={"kick": str(kick)},
                                    layers={"clap": [sample_tools.Layer(path=str(click))]}, trim_silence=False)



def test_one_long_ringing_kick_is_a_hit_not_a_loop(tmp_path):
    """AVL's Black Pearl kick: 1.6 s with a resonant tail, read as a 123 BPM loop in A
    phrygian, so no drum search could rank it. Eight real hits are still a loop."""
    import soundfile as sf
    t = np.arange(int(1.7 * FS44)) / FS44
    ring = 0.9 * np.sin(2 * np.pi * (48 + 90 * np.exp(-t * 30)) * t) * np.exp(-t * 2.5)
    ring += np.random.default_rng(2).standard_normal(t.size) * np.exp(-t * 300) * 0.5
    one, many = tmp_path / "22-Kick-1.wav", tmp_path / "kicks loop.wav"
    sf.write(str(one), ring, FS44)
    sf.write(str(many), np.tile(_kick()[: FS44 // 2], 8), FS44)
    hit, loop = samplelib.analyze(str(one)), samplelib.analyze(str(many))
    assert hit["kind"] == "one-shot" and hit["sounds_like"] == "kick" and "bpm" not in hit
    assert loop["kind"] == "loop" and loop["bpm"]
    hits = samplelib.onset_times(samplelib.onset_envelope(np.tile(_kick()[: FS44 // 2], 8), FS44), FS44)
    assert 7 <= len(hits) <= 8 and all(0.45 < b - a < 0.55 for a, b in zip(hits, hits[1:]))   # the first can hide in the window


def test_kit_warnings_name_what_the_grooves_will_do_wrong(tmp_path):
    """The 90s pop kit: no crash lane (every crash silent), the snare's clap layer was the
    clap lane's sample (doubled on 2 and 4), a sub-only kick the limiter choked on."""
    import soundfile as sf
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    t = np.arange(int(0.6 * FS44)) / FS44
    thud, clap, snare, crash = (tmp_path / n for n in ("BD pitched.wav", "clap.wav", "snare.wav", "crash.wav"))
    sf.write(str(thud), 0.8 * np.sin(2 * np.pi * 45 * t) * np.exp(-t * 5) * (1 - np.exp(-t * 60)), FS44)   # swells in
    for p in (clap, snare, crash):
        sf.write(str(p), _hat(), FS44)
    warnings = sample_tools.kit_warnings({"kick": str(thud), "snare": str(snare), "clap": str(clap)},
                                        {"snare": [sample_tools.Layer(path=str(clap), gain_db=-7)]})
    assert [w.split(":")[0] for w in warnings] == [
        "no crash lane", "the snare lane's layer is the clap lane's own sample", "the kick has no attack (its first 10 ms sit 7.1 dB under its body)"]
    sf.write(str(thud), _kick(), FS44)
    assert sample_tools.kit_warnings({"kick": str(thud), "crash": str(crash)}, {"kick": [sample_tools.Layer(path=str(clap))]}) == []


def test_a_loop_named_kick_cant_outrank_real_kicks(tmp_path, monkeypatch):
    import soundfile as sf
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    folder = tmp_path / "kicks"
    folder.mkdir()
    sf.write(str(folder / "a kick loop.wav"), np.tile(_kick()[: FS44 // 2], 8), FS44, subtype="PCM_24")
    sf.write(str(folder / "b deep kick.wav"), _kick(), FS44, subtype="PCM_24")
    lib = samplelib.SampleLibrary(tmp_path / "cfg")
    lib.set_folders([str(folder)])
    monkeypatch.setattr(sample_tools, "library", lib)
    shown = sample_tools.find_samples(role="kick", style="house")["shown"]
    assert shown[0]["name"].startswith("b deep kick")


def test_vocal_phrases_carry_their_tempo_and_key():
    assert samplelib.bpm_from_name("Vox_Hook_124_Am") == 124
    assert samplelib.key_from_name("Vox_Hook_124_Am") == "A minor"
    assert samplelib.bpm_from_name("acapella 98 F#m") == 98
    assert samplelib.bpm_from_name("Vocal Chop 03") is None          # a take number, not a tempo
    assert samplelib.bpm_from_name("Female Vox C4 sustain") is None


def test_a_kit_without_a_crash_or_a_kick_attack_is_filled_from_the_library(tmp_path, monkeypatch):
    """Two songs in a row kept SILA's sub-only LinnDrum kick and no crash lane after being
    warned: now the library fills both, and says so, unless asked not to."""
    import soundfile as sf
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    t = np.arange(int(0.4 * FS44)) / FS44
    soft_kick = tmp_path / "BD_sub.wav"
    sf.write(str(soft_kick), 0.8 * np.sin(2 * np.pi * 50 * t) * (1 - np.exp(-t * 60)) * np.exp(-t * 6), FS44)
    punchy, crash, dull = tmp_path / "909 kick.wav", tmp_path / "crash.wav", tmp_path / "boom.wav"
    for p in (punchy, crash, dull):
        sf.write(str(p), _kick(), FS44)
    v = samplelib.ANALYSIS_VERSION
    shelf = {"kick": [{"path": str(dull), "name": "boom", "analysis": {"v": v, "kind": "one-shot", "punch_db": 1.0, "decay_s": 0.2}},
                      {"path": str(punchy), "name": "909 kick", "analysis": {"v": v, "kind": "one-shot", "punch_db": 7.5, "decay_s": 0.2}},
                      {"path": str(soft_kick), "name": "BD_sub", "analysis": {"v": v, "kind": "one-shot", "punch_db": 9.0, "decay_s": 0.9}}],
             "crash": [{"path": str(crash), "name": "crash", "analysis": {"v": v, "kind": "one-shot", "decay_s": 1.8}},
                       {"path": str(dull), "name": "stale", "analysis": {"v": "old", "kind": "one-shot", "decay_s": 3.0}}]}
    monkeypatch.setattr(sample_tools, "library", type("L", (), {"search": lambda self, text=None, role=None, **k: shelf.get(role, [])})())
    calls = []

    def fake_call(cmd, **kw):
        calls.append((cmd, kw))
        if cmd == "get_project_overview":
            return {"tracks": [{"name": "Drums"}]}
        if cmd == "build_sampler_kit":
            return {"track": {"name": "Drums"}, "pads": [{"fx": i + 1, "note": p["note"]} for i, p in enumerate(kw["pads"])]}
        return {}
    monkeypatch.setattr(sample_tools, "call", fake_call)
    out = sample_tools.build_drum_kit(track="Drums", samples={"kick": str(soft_kick), "snare": str(dull)}, trim_silence=False)
    pads = next(kw for cmd, kw in calls if cmd == "build_sampler_kit")["pads"]
    assert [p["note"] for p in pads] == [36, 36, 38, 49]                  # the kick, its punch layer, snare, crash
    assert pads[1]["name"] == "kick layer - 909 kick"                      # the punchiest short kick, not the sub itself
    assert "crash" in out["kit"] and "warnings" not in out
    assert len(out["added"]) == 2 and "crash lane added" in out["added"][0] and "909 kick layered under the kick" in out["added"][1]
    calls.clear()
    bare = sample_tools.build_drum_kit(track="Drums", samples={"kick": str(soft_kick), "snare": str(dull)}, trim_silence=False,
                                       fill_gaps=False)
    assert "added" not in bare and len(bare["warnings"]) == 2
    calls.clear()
    kept = sample_tools.build_drum_kit(track="Drums", samples={"kick": str(soft_kick), "snare": str(dull)}, layers={"kick": []},
                                       trim_silence=False)
    assert len(kept["added"]) == 1 and "crash" in kept["added"][0]         # layers={'kick': []} keeps the kick bare


def test_kit_levels_balance_the_lanes_and_trim_the_kit(tmp_path):
    import soundfile as sf
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    kick, hat, crash, cowbell = (tmp_path / n for n in ("kick.wav", "hat.wav", "crash.wav", "cow.wav"))
    sf.write(str(kick), _kick(), FS44)
    sf.write(str(hat), _hat() * 0.1, FS44)             # a hat 20 dB too quiet
    sf.write(str(crash), np.tile(_hat(), 4), FS44)
    sf.write(str(cowbell), _hat(), FS44)
    pads = [{"note": 36, "path": str(kick)}, {"note": 42, "path": str(hat)}, {"note": 49, "path": str(crash)},
            {"note": 56, "path": str(cowbell)}]
    setup = [{"lane": lane, "layer": False, "gain_db": 0.0} for lane in ("kick", "closed hat", "crash", "cowbell")]
    levels = sample_tools.kit_levels(pads, setup)
    against = {lane: v["against_kick_db"] + v["set_db"] - levels["kick"]["set_db"] for lane, v in levels.items()}
    assert against["closed hat"] == pytest.approx(-10, abs=0.1) and against["crash"] == pytest.approx(-8, abs=0.1)
    assert against["cowbell"] == pytest.approx(-8, abs=0.1)        # named in the targets (perc family)
    peaks = {"kick": sample_tools.hit_level_db(str(kick))[1], "closed hat": sample_tools.hit_level_db(str(hat))[1],
             "crash": sample_tools.hit_level_db(str(crash))[1], "cowbell": sample_tools.hit_level_db(str(cowbell))[1]}
    # the quiet hat needs more than the sampler's +6, so the kit comes down by the rest and stays balanced
    lowered = levels["kick"].get("kit_lowered_db", 0.0)
    assert lowered > 0 and not any(v.get("capped") for v in levels.values())
    assert max(peaks[lane] + v["set_db"] for lane, v in levels.items()) == pytest.approx(sample_tools.KIT_PEAK_DB - lowered,
                                                                                        abs=0.01)
    # A clicky sample with a quiet body (a sharp peak, little RMS) is not boosted past the kick's peak by more
    # than PEAK_OVER_KICK_DB, so the trim doesn't drag the whole kit down (a rig kit lost 22 dB that way).
    clicky = tmp_path / "click snare.wav"
    spike = _hat() * 0.02
    spike[0] = 0.99
    sf.write(str(clicky), spike, FS44)
    with_click = sample_tools.kit_levels(pads + [{"note": 38, "path": str(clicky)}],
                                         setup + [{"lane": "snare", "layer": False, "gain_db": 0.0}])
    kick_peak, click_peak = sample_tools.hit_level_db(str(kick))[1], sample_tools.hit_level_db(str(clicky))[1]
    assert with_click["snare"]["set_db"] - with_click["kick"]["set_db"] == pytest.approx(
        kick_peak + sample_tools.PEAK_OVER_KICK_DB - click_peak, abs=0.1)
    assert with_click["kick"]["set_db"] >= -12.5
    # A layer counts toward the kit's peak: a quiet kick with a full-scale punch layer under it.
    quiet_kick = tmp_path / "quiet kick.wav"
    sf.write(str(quiet_kick), _kick() * 0.1, FS44)
    layered = sample_tools.kit_levels(
        [{"note": 36, "path": str(quiet_kick)}, {"note": 36, "path": str(kick)}, {"note": 42, "path": str(hat)}],
        [{"lane": "kick", "layer": False, "gain_db": 0.0}, {"lane": "kick", "layer": True, "gain_db": -3.0},
         {"lane": "closed hat", "layer": False, "gain_db": 0.0}])
    assert sample_tools.hit_level_db(str(kick))[1] - 3 + layered["kick"]["set_db"] == pytest.approx(sample_tools.KIT_PEAK_DB, abs=0.01)
    # The sampler's Volume stops at +6 dB (measured 2026-11-25). A kit with one lane too quiet comes down
    # to keep the balance (above); a whole kit so quiet that even 18 dB down won't do is capped and says so.
    faint, faint_kick = tmp_path / "faint hat.wav", tmp_path / "faint kick.wav"
    sf.write(str(faint), _hat() * 0.0005, FS44)
    sf.write(str(faint_kick), _kick() * 0.01, FS44)
    capped = sample_tools.kit_levels(
        [{"note": 36, "path": str(faint_kick)}, {"note": 42, "path": str(faint)}],
        [{"lane": "kick", "layer": False, "gain_db": 0.0}, {"lane": "closed hat", "layer": False, "gain_db": 0.0}])
    assert capped["closed hat"]["set_db"] == sample_tools.RS5K_VOLUME_MAX_DB and capped["closed hat"]["capped"]
    # A silent file (or one whose first seconds are) is moved with the kit, not left at 0 dB.
    silent = tmp_path / "silent.wav"
    sf.write(str(silent), np.zeros(FS44), FS44)
    moved = sample_tools.kit_levels(pads + [{"note": 60, "path": str(silent)}],
                                    setup + [{"lane": "gong", "layer": False, "gain_db": 0.0}])
    assert moved["gong"]["set_db"] == moved["kick"]["set_db"] and moved["gong"]["against_kick_db"] is None
    # No kick: the loudest lane is the reference; a lane the targets don't know sits 6 under.
    other = sample_tools.kit_levels(pads[1:] + [{"note": 60, "path": str(cowbell)}],
                                    setup[1:] + [{"lane": "gong", "layer": False, "gain_db": 0.0}])
    assert other["gong"]["target_db"] == sample_tools.OTHER_LANE_DB and "kick" not in other
    assert sample_tools.kit_levels([], []) == {}


def test_a_kick_from_a_bass_folder_or_with_no_punch_is_marked_down():
    """Night Patrol's Linn 'Pitched' kick came from '21. Bass - Sub' and scored as a
    perfect synthwave kick (punch floor 0); it was rejected in two songs."""
    from creaper import genres, sample_tools
    from creaper.genres import palettes
    kick = palettes.palette(genres.find("synthwave")).drums["kick"]
    score, why = samplelib.drum_fit({"sub_share": 0.9, "decay_s": 0.3, "punch_db": 0.5}, kick)
    assert score > 0 and any("punch" in w for w in why)
    assert sample_tools._other_role_folder(r"D:\Samples\LinnDrum\21. Bass - Sub", "kick") == "bass"
    assert sample_tools._other_role_folder(r"D:\Samples\LinnDrum\01. Kicks", "kick") is None
    assert sample_tools._other_role_folder(r"D:\Samples\CMI\Toms", "kick") == "toms"


def test_the_kit_crash_is_chosen_by_tone_not_the_longest_wash(monkeypatch):
    from pathlib import Path
    from creaper import sample_tools, samplelib
    root = Path("/lib")   # native paths: a D:\ path is one folder name on Linux and macOS
    v = samplelib.ANALYSIS_VERSION
    lib = [
        {"path": str(root / "Samples" / "Ambient" / "AMBCRASH.wav"), "name": "AMBCRASH",
         "analysis": {"v": v, "kind": "one-shot", "decay_s": 6.0, "brightness_hz": 11000}},
        {"path": str(root / "Samples" / "Acoustic" / "Crash 16.wav"), "name": "Crash 16",
         "analysis": {"v": v, "kind": "one-shot", "decay_s": 2.2, "brightness_hz": 6200}},
        {"path": str(root / "SILA" / "LinnDrum" / "Crash_Lindrum.wav"), "name": "Crash_Lindrum",
         "analysis": {"v": v, "kind": "one-shot", "decay_s": 1.8, "brightness_hz": 6800}},
    ]
    monkeypatch.setattr(sample_tools.library, "search", lambda role=None, **kw: lib)
    assert sample_tools._kit_crash({"kick": str(root / "Samples" / "Acoustic" / "Kick.wav")})["name"] == "Crash 16"
    assert sample_tools._kit_crash({"kick": str(root / "SILA" / "LinnDrum" / "BD_Lindrum.wav")})["name"] == "Crash_Lindrum"
    assert sample_tools._kit_crash({})["name"] != "AMBCRASH"


def test_a_kit_built_again_replaces_the_lanes_it_names(tmp_path, monkeypatch):
    """Live, 2026-11-14: a kit rebuilt twice left three kits' samplers on the track, so
    every snare hit played four samples and the mix came out piercing."""
    import soundfile as sf
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    snare = tmp_path / "707 Snare.wav"
    sf.write(str(snare), _hat(), FS44)
    calls = []
    there = [{"index": 1, "name": "kick - 707 Kick"}, {"index": 2, "name": "snare - Bike Lock Click"},
             {"index": 3, "name": "snare layer - Clap"}, {"index": 4, "name": "VST: ReaEQ (Cockos)"},
             {"index": 5, "name": "Snare - 8-Bit Snare"}]

    def fake_call(cmd, **kw):
        calls.append((cmd, kw))
        if cmd == "get_project_overview":
            return {"tracks": [{"name": "Drums"}]}
        if cmd == "get_track_details":
            return {"fx": there}
        if cmd == "build_sampler_kit":
            return {"track": {"name": "Drums"}, "pads": [{"fx": 9, "note": p["note"]} for p in kw["pads"]]}
        return {}
    monkeypatch.setattr(sample_tools, "call", fake_call)
    out = sample_tools.build_drum_kit(track="Drums", samples={"snare": str(snare)}, trim_silence=False, fill_gaps=False)
    removed = [kw["fx"] for cmd, kw in calls if cmd == "remove_fx"]
    assert removed == [5, 3, 2]                                  # last first; the kick and the EQ stay
    assert out["replaced"] == ["snare - Bike Lock Click", "snare layer - Clap", "Snare - 8-Bit Snare"]
    order = [cmd for cmd, _ in calls]
    assert order.index("remove_fx") < order.index("build_sampler_kit")


def test_a_second_build_keeps_clear_of_the_lanes_already_there(tmp_path, monkeypatch):
    """A game sound job, 2026-11-25: a second call's own lane went on C4, where the first call's own
    lane already was, and a kit of sound-effect hits was told each time to add a crash."""
    import soundfile as sf
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    hit = tmp_path / "hit.wav"
    sf.write(str(hit), _hat(), FS44)
    keys = {1: 60, 2: 61, 3: 36, 4: 49}
    there = [{"index": 1, "name": "noise - White"}, {"index": 2, "name": "bolt - Crack"}]
    sent = {}

    def fake_call(cmd, **kw):
        if cmd == "get_project_overview":
            return {"tracks": [{"name": "SFX"}]}
        if cmd == "get_track_details":
            return {"fx": there}
        if cmd == "get_fx_parameters":
            return {"parameters": [{"name": "Note range start", "value": round(keys[kw["fx"]] / 127, 4)}]}
        if cmd == "build_sampler_kit":
            sent["pads"] = kw["pads"]
            return {"track": {"name": "SFX"}, "pads": [{"fx": 9, "note": p["note"]} for p in kw["pads"]]}
        return {}
    monkeypatch.setattr(sample_tools, "call", fake_call)
    monkeypatch.setattr(sample_tools, "_kit_crash", lambda s: (_ for _ in ()).throw(AssertionError("no crash wanted")))
    out = sample_tools.build_drum_kit(track="SFX", samples={"thud": str(hit), "bolt": str(hit)}, trim_silence=False)
    notes = {p["name"].split(" - ")[0]: p["note"] for p in sent["pads"]}
    assert notes == {"thud": 62, "bolt": 61}            # around noise's 60; bolt rebuilt on its own key
    assert "crash" not in out["kit"] and not any("crash" in w for w in out.get("warnings", []))
    # a drum kit that has its crash already isn't given another
    there[:] = [{"index": 3, "name": "kick - 707 Kick"}, {"index": 4, "name": "crash - 707 Crash"}]
    out = sample_tools.build_drum_kit(track="SFX", samples={"snare": str(hit)}, trim_silence=False)
    assert "crash" not in out["kit"] and not any("crash lane" in w for w in out.get("warnings", []))


def test_a_sample_named_for_the_drum_comes_before_one_that_only_sounds_like_it():
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    assert sample_tools._name_says(["snare"], "snare") is None
    assert sample_tools._name_says([], "snare") == "nothing"       # 'Bike Lock Click', heard as a snare
    assert sample_tools._name_says(["snare"], "tom") == "snare"    # '707 Snare', heard as a tom
    assert sample_tools._name_says(["closed hat"], "hat") is None
    assert sample_tools._name_says([], "pad") is None              # not a drum lane: names aren't judged


class _KitLibrary:
    """A sample library as the kit chooser sees it: files with what was heard in them."""
    def __init__(self, tmp_path):
        import soundfile as sf
        from creaper import samplelib
        self.files = []

        def add(name, folder, roles, found_as=None, **heard):
            path = tmp_path / folder / f"{name}.wav"
            path.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(path), _kick() if "kick" in roles else _hat(), FS44)
            self.files.append({"path": str(path), "name": name, "folder": str(path.parent), "roles": roles,
                               "found_as": found_as or roles,
                               "analysis": {"v": samplelib.ANALYSIS_VERSION, "kind": "one-shot", "sub_share": 0.0,
                                            "decay_s": 0.2, "brightness_hz": 3000, "punch_db": 6.0, **heard}})
        m = "Machines"
        add("707 Kick", m, ["kick"], sub_share=0.9)
        add("707 Snare", m, ["snare"], found_as=["snare", "tom"])           # heard as a tom too
        add("707 Closed Hihat", m, ["closed hat"], decay_s=0.05, brightness_hz=6000)
        add("707 Open Hihat", m, ["open hat"], found_as=["open hat", "closed hat"], decay_s=0.6, brightness_hz=6000)
        add("909 Kick", m, ["kick"], sub_share=0.9, punch_db=-1.0)          # no attack: a worse fit
        add("909 Snare", m, ["snare"])
        add("909 Closed Hihat", m, ["closed hat"], decay_s=0.05, brightness_hz=6000)
        add("606 High Tom", m, ["tom"])
        add("606 Low Tom", m, ["tom"])
        add("Bike Lock Click", "Foley", [], found_as=["snare"])           # only sounds like a snare
        add("Lonely Kick", "Odd", ["kick"], sub_share=0.9)                  # a folder with no snare or hat

    def search(self, text=None, role=None, kind=None, *a, **k):
        return [f for f in self.files if role is None or role in f["found_as"]]

    def remember_many(self, analyses):
        pass

    def instruments(self, text=None, role=None):
        return [{"name": "Black Pearl", "path": "C:/kits/black pearl.sfz"}]


def test_a_kit_is_chosen_whole_for_the_genre(tmp_path, monkeypatch):
    """Paper Satellites, 2026-11-14: a kit picked lane by lane from search results had a
    bike-lock click for a snare, a snare for a tom, and took three tries."""
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    monkeypatch.setattr(sample_tools, "library", _KitLibrary(tmp_path))
    kit = sample_tools.choose_kit("new wave")
    names = {lane: [Path(x).stem for x in (v if isinstance(v, list) else [v])] for lane, v in kit["samples"].items()}
    assert kit["kit"].startswith("707 (") and kit["fit"] <= 0.2
    assert names["kick"] == ["707 Kick"] and names["snare"] == ["707 Snare"]
    assert names["closed hat"] == ["707 Closed Hihat"] and names["open hat"] == ["707 Open Hihat"]
    assert names["low tom"] == ["606 Low Tom"]                              # borrowed from its folder, the low one
    assert kit["borrowed_from_its_folder"] == ["low tom: 606 Low Tom"]
    assert "acoustic_kits" not in kit                                       # new wave is machines, whatever its family
    second = sample_tools.choose_kit("new wave", choice=2)
    assert second["kit"].startswith("909 (") and second["fit"] > kit["fit"]
    assert kit["other_kits"][0].startswith("909 (")
    rock = sample_tools.choose_kit("rock")
    assert rock["acoustic_kits"] == [{"name": "Black Pearl", "sfz_path": "C:/kits/black pearl.sfz"}]
    assert "build_sampled_instrument" in rock["acoustic_note"]


def test_build_drum_kit_with_a_style_builds_the_chosen_kit(tmp_path, monkeypatch):
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    monkeypatch.setattr(sample_tools, "library", _KitLibrary(tmp_path))
    calls = []

    def fake_call(cmd, **kw):
        calls.append((cmd, kw))
        if cmd == "build_sampler_kit":
            return {"track": {"name": "Drums"}, "pads": [{"fx": i + 1, "note": p["note"]} for i, p in enumerate(kw["pads"])]}
        return {}
    monkeypatch.setattr(sample_tools, "call", fake_call)
    out = sample_tools.build_drum_kit(track="Drums", style="new wave", trim_silence=False)
    pads = next(kw for cmd, kw in calls if cmd == "build_sampler_kit")["pads"]
    assert [p["name"] for p in pads] == ["kick - 707 Kick", "snare - 707 Snare", "closed hat - 707 Closed Hihat",
                                         "open hat - 707 Open Hihat", "low tom - 606 Low Tom"]
    assert out["chosen"]["kit"].startswith("707 (") and out["chosen"]["other_kits"]
    with pytest.raises(ValueError, match="style"):
        sample_tools.build_drum_kit(track="Drums")


def test_what_a_drum_samples_name_says_besides_its_drum():
    from creaper import server  # noqa: F401
    from creaper import sample_tools
    assert sample_tools._kit_family("707 Snare") == "707"
    assert sample_tools._kit_family("BIA 2-Drums-Snare") == "bia 2"
    assert sample_tools._kit_family("SNAREA12") is None and sample_tools._kit_family("HHCLOSE1") is None
    assert sample_tools._kit_root(r"C:\Packs\Hits\02. Snare") == r"C:\Packs\Hits"
    assert sample_tools._kit_root(r"C:\Arturia\Emulator II V\Factory") == r"C:\Arturia\Emulator II V\Factory"
