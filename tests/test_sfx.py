"""Sound effects: one file per region, trimmed, normalised, mono or stereo, loops seamless."""
import numpy as np
import soundfile as sf

from creaper import sfx_tools as x

FS = 44100


def hit(seconds=0.3, delay=0.05, fs=FS):
    t = np.arange(int(seconds * fs)) / fs
    body = np.sin(2 * np.pi * 180 * t) * np.exp(-t / 0.04)
    return np.concatenate([np.zeros(int(delay * fs)), body * 0.5])[:, None]


def test_head_is_trimmed_to_within_a_millisecond():
    trimmed, cut = x.trim_head(hit(delay=0.05), FS)
    assert 48 <= cut <= 50
    onset = np.nonzero(np.abs(trimmed[:, 0]) > 0.5 * 10 ** (-50 / 20))[0][0]
    assert onset <= 0.0012 * FS and abs(trimmed[0, 0]) < 1e-3


def test_tail_cut_off_is_noticed_and_silence_dropped():
    sound = hit(0.3, delay=0)
    assert not x.tail_state(np.concatenate([sound, np.zeros((FS // 2, 1))]))["cut_off"]
    assert x.tail_state(sound[: int(0.03 * FS)])["cut_off"]
    assert len(x.trim_tail(np.concatenate([sound, np.zeros((FS, 1))]))) < len(sound) + 10


def test_an_end_already_far_down_is_faded_without_a_warning():
    """A game sound job, 2026-11-25: every end 40-50 dB under the peak was reported as a cut tail, though
    its 24 ms fade isn't heard (the game's own one-shots end 49-57 dB down)."""
    t = np.arange(int(0.5 * FS)) / FS
    tone = (np.sin(2 * np.pi * 200 * t) * 10 ** (-45 / 20 * t / 0.5))[:, None]     # 45 dB down by its end
    state = x.tail_state(tone)
    assert state["cut_off"] and not state["audible"]
    loud = (np.sin(2 * np.pi * 200 * t) * 10 ** (-20 / 20 * t / 0.5))[:, None]
    assert x.tail_state(loud)["audible"]


def test_cut_ends_names_the_sounds_meant_to_stop_short(tmp_path, monkeypatch):
    renders = tmp_path / "r"
    renders.mkdir()
    total = np.zeros((int(3 * FS), 1))
    for k in (0, 1):
        total[k * FS: k * FS + int(0.6 * FS), 0] += 0.5 * np.sin(np.arange(int(0.6 * FS)) / 7)   # both cut at 0.5 s
    sf.write(str(renders / "r.wav"), total, FS, subtype="FLOAT")
    regions = [{"name": "radio_off", "start": {"seconds": 0.0}, "end": {"seconds": 0.5}},
               {"name": "hum", "start": {"seconds": 1.0}, "end": {"seconds": 1.5}}]
    monkeypatch.setattr(x, "call", lambda cmd, **kw: {"get_project_overview": {"regions": regions}, "project_paths": {},
                                                      "render_audio": {"files": [str(renders / "r.wav")]}}[cmd])
    monkeypatch.setattr(x.export_tools, "_check_renders", lambda files: None)
    r = x.export_regions(folder=str(tmp_path / "sfx"), cut_ends=["radio_*"])
    by = {f["file"]: f for f in r["files"]}
    assert not by["radio_off.wav"].get("tail_cut_off") and "end_faded_db_below_peak" in by["radio_off.wav"]
    assert by["hum.wav"]["tail_cut_off"] and any("hum" in p and "cut_ends" in p for p in r["problems"])
    assert not any("radio_off" in p for p in r["problems"])
    off, _ = sf.read(str(tmp_path / "sfx" / "radio_off.wav"))
    assert abs(off[-1]) < 1e-3                                              # still faded


def test_peak_mono_and_dc():
    stereo = np.stack([np.full(1000, 0.1), np.full(1000, 0.3)], axis=1) + np.sin(np.arange(1000) / 5)[:, None] * 0.2
    mono = x.to_channels(stereo, "mono")
    assert mono.shape == (1000, 1)
    assert abs(x.remove_dc(mono).mean()) < 1e-12
    norm, _ = x.normalize_peak(mono, -1.0)
    assert abs(20 * np.log10(np.abs(norm).max()) + 1.0) < 1e-9


def test_loops_wrap_without_a_jump():
    rng = np.random.default_rng(0)
    noise = np.convolve(rng.standard_normal(5 * FS), np.ones(30) / 30, mode="same")[:, None] * 0.3
    length, xf = 3 * FS, FS // 2
    loop = x.make_loop(noise, length, xf)
    assert len(loop) == length
    assert x.loop_seam_db(loop) < 6
    tone = np.sin(np.arange(5 * FS) * 2 * np.pi * 101.3 / FS)[:, None]
    assert x.loop_seam_db(tone[:length]) > 20                 # a raw cut mid-cycle clicks
    assert x.loop_seam_db(x.make_loop(tone, length, xf)) < 6


def test_export_regions_writes_one_file_per_region(tmp_path, monkeypatch):
    renders = tmp_path / "renders"
    renders.mkdir()
    out = tmp_path / "sfx"
    # A render from 0 s: shot_01 at 0-0.5 s, shot_02 at 1-1.5 s (cut off), crowd_bed 2-6 s (stereo loop).
    total = np.zeros((int(7.5 * FS), 2))
    total[int(0.02 * FS): int(0.02 * FS) + len(hit(0.3, 0))] += hit(0.3, 0) * 0.5
    total[int(1.0 * FS): int(1.0 * FS) + int(0.6 * FS), 0] += 0.4 * np.sin(np.arange(int(0.6 * FS)) / 7)
    rng = np.random.default_rng(1)
    total[int(2 * FS):, :] += np.convolve(rng.standard_normal(len(total) - 2 * FS), np.ones(20) / 20, mode="same")[:, None] * 0.2
    sf.write(str(renders / "r.wav"), total, FS, subtype="FLOAT")
    regions = [{"name": "shot_01", "start": {"seconds": 0.0}, "end": {"seconds": 0.5}},
               {"name": "shot_02", "start": {"seconds": 1.0}, "end": {"seconds": 1.5}},
               {"name": "crowd_bed", "start": {"seconds": 2.0}, "end": {"seconds": 6.0}}]

    def fake_call(cmd, **kw):
        if cmd == "get_project_overview":
            return {"regions": regions}
        if cmd == "project_paths":
            return {}
        assert cmd == "render_audio" and kw["start_seconds"] == 0.0 and kw["end_seconds"] == 6.0
        return {"files": [str(renders / "r.wav")]}
    monkeypatch.setattr(x, "call", fake_call)
    monkeypatch.setattr(x.export_tools, "_check_renders", lambda files: None)
    r = x.export_regions(folder=str(out), stereo=["crowd_*"], loops=["crowd_bed*"])
    by = {f["file"]: f for f in r["files"]}
    one, _ = sf.read(str(out / "shot_01.wav"), always_2d=True)
    bed, _ = sf.read(str(out / "crowd_bed.wav"), always_2d=True)
    assert one.shape[1] == 1 and bed.shape[1] == 2
    assert sf.info(str(out / "shot_01.wav")).subtype == "PCM_24"
    assert abs(by["shot_01.wav"]["peak_dbfs"] + 1.0) < 0.05 and 18 <= by["shot_01.wav"]["head_trimmed_ms"] <= 20
    assert by["crowd_bed.wav"]["loop_length_s"] == 4.0 and by["crowd_bed.wav"]["seam_db"] < 6
    assert by["shot_02.wav"].get("tail_cut_off") and any("shot_02" in p for p in r["problems"])


def test_a_lingering_offset_and_a_minus_100_db_floor_still_trim():
    """A low sine's DC residue, and a generator fading to -100 dB instead of silence,
    kept near-silent tails in exported one-shots."""
    sound = hit(0.2, delay=0)
    residue = np.concatenate([sound, np.full((FS, 1), 2e-4)])             # an offset left after the sound
    assert len(x.trim_tail(x.remove_dc(residue, FS))) < len(sound) + FS // 4
    hiss = np.concatenate([sound, 10 ** (-100 / 20) * np.random.default_rng(0).standard_normal((FS, 1))])
    assert len(x.trim_tail(hiss)) <= len(sound) + 50


def recorded(sound_at=1.0, seconds=3.0, hiss_dbfs=-90.0, level=0.1):
    """A synth recorded through an interface: a hit with hiss before, under and after it."""
    audio = 10 ** (hiss_dbfs / 20) / 3 * np.random.default_rng(3).standard_normal((int(seconds * FS), 1))
    body = hit(0.3, delay=0) * 2 * level
    audio[int(sound_at * FS): int(sound_at * FS) + len(body)] += body
    return audio


def test_a_recorded_sound_ends_where_it_sinks_into_the_hiss():
    """Live 2026-11-16, microKORG prints: hiss at -86 dBFS under sounds peaking at -28,
    so the tail never fell 80 dB and a 0.1 s blip kept a second of hiss."""
    audio = recorded()
    noise = x.noise_floor_db(audio, FS)
    assert -95 < noise < -85
    assert x.noise_floor_db(np.concatenate([hit(), np.zeros((FS, 1))]), FS) is None     # a plugin: silence, no hiss
    assert x.noise_floor_db(hit(2.0, delay=0)[: FS // 2], FS) is None                   # no gap: that's the sound
    plain = x.trim_tail(x.trim_head(audio, FS)[0])
    assert len(plain) > 1.9 * FS                                                         # what it did before
    sound, cut = x.trim_head(audio, FS, noise_db=noise)
    sound = x.trim_tail(sound, noise_db=noise, fs=FS)
    assert 995 <= cut <= 1000 and 0.15 * FS < len(sound) < 0.4 * FS
    assert abs(sound[-1, 0]) < 1e-9                                                      # faded, no tick
    assert not x.tail_state(audio, noise)["cut_off"]
    assert x.tail_state(audio[: int(1.03 * FS)], noise)["cut_off"]                       # still caught mid-sound


def test_export_regions_trims_recorded_sounds_and_names_a_hissy_one(tmp_path, monkeypatch):
    renders = tmp_path / "renders"
    renders.mkdir()
    total = recorded(sound_at=0.5, seconds=6.0)
    quiet = hit(0.3, delay=0) * 2 * 0.002                    # peaks 37 dB over the hiss
    total[int(3.5 * FS): int(3.5 * FS) + len(quiet)] += quiet
    sf.write(str(renders / "r.wav"), np.repeat(total, 2, axis=1), FS, subtype="FLOAT")
    regions = [{"name": "blip", "start": {"seconds": 0.0}, "end": {"seconds": 2.5}},
               {"name": "faint", "start": {"seconds": 3.0}, "end": {"seconds": 5.5}}]
    monkeypatch.setattr(x, "call", lambda cmd, **kw: {"get_project_overview": {"regions": regions}, "project_paths": {},
                                                      "render_audio": {"files": [str(renders / "r.wav")]}}[cmd])
    monkeypatch.setattr(x.export_tools, "_check_renders", lambda files: None)
    r = x.export_regions(folder=str(tmp_path / "sfx"))
    by = {f["file"]: f for f in r["files"]}
    assert -95 < r["recording_hiss_dbfs"] < -85
    assert by["blip.wav"]["length_s"] < 0.4 and 495 <= by["blip.wav"]["head_trimmed_ms"] <= 500
    assert by["blip.wav"]["hiss_db_below_peak"] > 60 and not by["blip.wav"].get("tail_cut_off")
    assert [p for p in r["problems"] if p.startswith("faint: recorded quietly")]
    assert not any(p.startswith("blip") for p in r["problems"])


def test_regions_that_would_share_a_file_are_refused(tmp_path, monkeypatch):
    # "shot/01" and "shot 01" both become "shot 01.wav": one silently overwrote the other.
    import pytest

    regions = [{"name": "shot/01", "start": {"seconds": 0.0}, "end": {"seconds": 0.5}},
               {"name": "shot 01", "start": {"seconds": 1.0}, "end": {"seconds": 1.5}}]
    monkeypatch.setattr(x, "call", lambda cmd, **kw: {"regions": regions})
    with pytest.raises(ValueError, match="same file"):
        x.export_regions(folder=str(tmp_path))


def test_a_boom_that_is_only_a_low_sine_is_named_and_a_layered_one_is_not():
    t = np.arange(int(1.0 * FS)) / FS
    freq = 45 + 35 * np.exp(-t / 0.05)                     # a sine falling 80 Hz into 45 Hz
    sine_boom = np.sin(2 * np.pi * np.cumsum(freq) / FS) * np.exp(-t / 0.3)
    assert x.low_end(sine_boom[:, None], FS)["pitched_sub"]
    rng = np.random.default_rng(3)
    from scipy import signal
    thud = signal.sosfilt(signal.butter(4, 220, "low", fs=FS, output="sos"), rng.standard_normal(len(t))) * np.exp(-t / 0.2)
    crack = signal.sosfilt(signal.butter(2, 1500, "high", fs=FS, output="sos"), rng.standard_normal(len(t))) * np.exp(-t / 0.004)
    layered = sine_boom + 8 * thud / np.abs(thud).max() * 0.5 + crack * 0.5
    weight = x.low_end(layered, FS)
    assert not weight["pitched_sub"] and weight["body_pct"] >= 5


def test_the_meter_reads_a_full_scale_1khz_sine_at_minus_3_lufs():
    t = np.arange(FS) / FS
    assert abs(x.loudest_300ms_lu(np.sin(2 * np.pi * 1000 * t), FS) + 3.01) < 0.1
    assert x.loudest_300ms_lu(np.zeros(FS), FS) is None
    assert x.loudest_300ms_lu(np.zeros((0, 2)), FS) is None          # an empty file from a failed render


def test_a_sharp_hit_is_brought_to_its_loudness_with_its_peak_held():
    # a click on a quiet body: louder than the peak allows, so the limiter has to work
    t = np.arange(int(0.5 * FS)) / FS
    sound = 0.2 * np.sin(2 * np.pi * 180 * t) * np.exp(-t / 0.25)
    sound[100:110] += 0.9
    out, done = x.level_to(sound, FS, -10.0, -1.0)
    assert abs(done["loudest_300ms_lu"] + 10.0) < 0.1 and "short_of_target_lu" not in done
    assert np.abs(out).max() <= 10 ** (-1 / 20) + 1e-9
    assert done["limited_db"] > 3
    _, done = x.level_to(sound, FS, -30.0, -1.0)
    assert done["limited_db"] == 0 and abs(done["loudest_300ms_lu"] + 30) < 0.1
    _, done = x.level_to(hit(0.3, 0)[:, 0], FS, -6.0, -1.0)      # a 40 ms blip can't be that loud
    assert done["short_of_target_lu"] > 3 and done["limited_db"] <= x.HEAVY_LIMIT_DB + 0.1   # not crushed trying
    click = np.zeros(FS // 2)
    click[:30] = 0.5
    out, done = x.level_to(click, FS, -14.5, -1.0)                  # Fable's 30-sample click: was 27.5 dB of limiting
    assert done["limited_db"] <= x.HEAVY_LIMIT_DB + 0.1 and done["short_of_target_lu"] > 5
    assert np.abs(out).max() <= 10 ** (-1 / 20) + 1e-9


def test_a_loudness_target_goes_to_the_exact_name_then_the_longest_pattern():
    targets = {"bolt_*": -14.5, "bolt_01": -12, "hit_*": -15, "hit_heavy*": -11}
    assert x._target_for("bolt_01", targets) == -12 and x._target_for("bolt_02", targets) == -14.5
    assert x._target_for("hit_heavy_2", targets) == -11 and x._target_for("hit_1", targets) == -15
    assert x._target_for("boom", targets) is None and x._target_for("boom", -10) == -10
    assert x._unmatched(["bolt_01", "hit_1"], {"bolts_*": -14, "hit_*": -15}) == ["bolts_*"]


def test_export_regions_levels_by_loudness_and_fades_a_cut_tail(tmp_path, monkeypatch):
    renders = tmp_path / "renders"
    renders.mkdir()
    total = np.zeros((int(3 * FS), 1))
    total[: len(hit(0.3, 0))] += hit(0.3, 0)
    total[FS: FS + int(0.6 * FS), 0] += 0.97 * np.sin(np.arange(int(0.6 * FS)) / 7) + 0.03   # cut off at 1.5 s
    sf.write(str(renders / "r.wav"), total, FS, subtype="FLOAT")
    regions = [{"name": "bolt_1", "start": {"seconds": 0.0}, "end": {"seconds": 0.5}},
               {"name": "hum", "start": {"seconds": 1.0}, "end": {"seconds": 1.5}}]
    monkeypatch.setattr(x, "call", lambda cmd, **kw: {"get_project_overview": {"regions": regions}, "project_paths": {},
                                                      "render_audio": {"files": [str(renders / "r.wav")]}}[cmd])
    monkeypatch.setattr(x.export_tools, "_check_renders", lambda files: None)
    r = x.export_regions(folder=str(tmp_path / "sfx"), loudness_lu={"bolt_*": -18.0, "bolts_*": -18.0})
    assert r["loudness_unmatched"] == ["bolts_*"]                            # a typo is named
    assert any("no loudness target for hum" in p for p in r["problems"])     # and the one it left out
    by = {f["file"]: f for f in r["files"]}
    bolt, _ = sf.read(str(tmp_path / "sfx" / "bolt_1.wav"))
    assert abs(x.loudest_300ms_lu(bolt, FS) + 18.0) < 0.1 and abs(by["bolt_1.wav"]["loudest_300ms_lu"] + 18) < 0.1
    hum, _ = sf.read(str(tmp_path / "sfx" / "hum.wav"))
    assert by["hum.wav"]["tail_cut_off"] and abs(hum[-1]) < 1e-3          # faded, not cut dead
    assert abs(by["hum.wav"]["peak_dbfs"] + 1.0) < 0.05 and "loudest_300ms_lu" in by["hum.wav"]
    kept = x.export_regions(folder=str(tmp_path / "kept"), peak_db=None)     # a low hum with DC, level kept
    assert all(f["peak_dbfs"] <= -1.0 for f in kept["files"])


def test_a_kept_level_is_still_held_under_the_ceiling():
    low = np.sin(2 * np.pi * 40 * np.arange(FS) / FS) * 0.98 + 0.05
    out = x.remove_dc(low[:, None], FS)
    assert np.abs(out).max() > 10 ** (-1 / 20)        # what Fable met: DC removal lifted the peak


def test_analyze_sample_measures_a_folder_in_one_call(tmp_path):
    from creaper import sample_tools
    for n, g in (("a.wav", 0.5), ("b.wav", 0.1)):
        sf.write(str(tmp_path / n), hit(0.4, 0)[:, 0] * g, FS)
    (tmp_path / "notes.txt").write_text("x")
    r = sample_tools.analyze_sample(str(tmp_path))
    by = {f["file"]: f for f in r["files"]}
    assert r["measured"] == 2 and set(by) == {"a.wav", "b.wav"}
    assert abs(by["a.wav"]["loudest_300ms_lu"] - by["b.wav"]["loudest_300ms_lu"] - 20 * np.log10(5)) < 0.05


def test_a_hits_shape_is_its_brightness_attack_and_decay():
    t = np.arange(int(0.6 * FS)) / FS
    ramp = np.minimum(1, t / 0.01)                                       # 10 ms attack
    tone = np.sin(2 * np.pi * 1000 * t) * ramp * 10 ** (-20 / 20 * np.maximum(0, t - 0.01) / 0.2)   # -20 dB 200 ms after
    got = x.hit_shape(tone[:, None], FS)
    assert 900 < got["brightness_hz"] < 1100 and 5 <= got["attack_ms"] <= 10 and 190 <= got["decay_ms"] <= 215


# ---- what told a liked code-made set from one heard as "Atari" (2026-11-26)

def test_texture_measures_highs_tail_width_and_crest():
    rng = np.random.default_rng(1)
    t = np.arange(int(1.0 * FS)) / FS
    hiss = rng.standard_normal(len(t)) * np.exp(-t / 0.15)
    wide = np.stack([hiss, rng.standard_normal(len(t)) * np.exp(-t / 0.15)], axis=1)
    got = x.texture(wide, FS)
    assert got["high_pct"] > 80 and got["air_pct"] > 50 and abs(got["lr_alike"]) < 0.1
    assert got["at_300ms_db"] < got["at_800ms_db"] + 30 and got["at_800ms_db"] < -40   # one decay: deep by 0.8 s
    plateau = np.sin(2 * np.pi * 60 * t) * np.minimum(1, np.exp(-(t - 0.5) / 0.3))     # holds to 0.5 s, then rolls
    held = x.texture(plateau[:, None], FS)
    assert held["at_300ms_db"] > -1.5 and held["high_pct"] < 1 and held["lr_alike"] is None
    assert x.texture(np.stack([plateau, plateau], axis=1), FS)["lr_alike"] == 1.0
    short = x.texture(plateau[: int(0.5 * FS), None], FS)
    assert short["at_800ms_db"] is None


def test_a_folder_is_compared_with_the_set_the_user_likes_sound_by_sound(tmp_path):
    from creaper import sample_tools
    new, old = tmp_path / "new", tmp_path / "old"
    new.mkdir(), old.mkdir()
    for k in ("", "_2"):
        sf.write(str(new / f"boom{k}.wav"), hit(0.6, 0)[:, 0] * 0.5, FS)
        sf.write(str(old / f"boom{k}.wav"), hit(0.6, 0)[:, 0] * 0.05, FS)       # 20 dB quieter
    sf.write(str(new / "zap.wav"), hit(0.3, 0)[:, 0], FS)
    sf.write(str(old / "hit_dirt.wav"), hit(0.3, 0)[:, 0], FS)
    r = sample_tools.analyze_sample(str(new), compare_to=str(old))
    a, b, d = r["sounds"]["boom"]["loudest_300ms_lu"]
    assert abs(d - 20) < 0.1 and r["sounds"]["boom"]["files"] == [2, 2]
    assert r["largest_gaps"][0].startswith("boom loudest_300ms_lu")
    assert r["only_here"] == ["zap"] and r["only_there"] == ["hit_dirt"]
    only = sample_tools.analyze_sample(str(new), only="boom*")
    assert [f["file"] for f in only["files"]] == ["boom.wav", "boom_2.wav"] and "air_pct" in only["files"][0]


def test_a_big_set_comes_back_one_short_row_per_file(tmp_path, monkeypatch):
    renders = tmp_path / "r"
    renders.mkdir()
    n = x.COMPACT_OVER + 2
    total = np.zeros((int(n * FS), 1))
    regions = []
    for k in range(n):
        total[k * FS: k * FS + int(0.3 * FS), 0] += hit(0.3, 0)[:, 0]
        regions.append({"name": f"hit_{k}", "start": {"seconds": float(k)}, "end": {"seconds": k + 0.8}})
    sf.write(str(renders / "r.wav"), total, FS, subtype="FLOAT")
    monkeypatch.setattr(x, "call", lambda cmd, **kw: {"get_project_overview": {"regions": regions}, "project_paths": {},
                                                      "render_audio": {"files": [str(renders / "r.wav")]}}[cmd])
    monkeypatch.setattr(x.export_tools, "_check_renders", lambda files: None)
    r = x.export_regions(folder=str(tmp_path / "sfx"), loudness_lu=-16)
    assert r["exported"] == n and set(r["files"][0]) <= set(x.COMPACT_KEYS) and "loudest_300ms_lu" in r["files"][0]


def test_two_files_are_drawn_one_above_the_other(tmp_path):
    from creaper import ear_tools, perception
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    sf.write(str(a), hit(0.3, 0)[:, 0], FS)
    sf.write(str(b), hit(0.6, 0)[:, 0] * 0.1, FS)
    legend, img = ear_tools.show_spectrogram(path=str(a), beside=str(b))
    assert legend["top"] == str(a) and legend["bottom"] == str(b) and legend["width_is"].startswith("0.60")
    png = perception.spectrogram_pair_png((hit(0.3, 0), FS), (hit(0.6, 0), FS))
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and img.data[:4] == b"\x89PNG"
    one, _ = ear_tools.show_spectrogram(path=str(a))
    assert "bottom" not in one
