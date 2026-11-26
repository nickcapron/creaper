"""The measurements that stand in for listening."""
import asyncio
import struct
import zlib

import numpy as np
import pytest

from creaper import perception

FS = 16000


def _speechlike(seconds=3.0, seed=0):
    """Amplitude-modulated harmonic bursts with changing formants: enough like speech
    for band envelopes to carry 'words'."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * FS)) / FS
    out = np.zeros_like(t)
    for start in np.arange(0, seconds - 0.3, 0.3):
        a, b = int(start * FS), int((start + 0.25) * FS)
        f0, formant = rng.uniform(100, 200), rng.uniform(400, 2500)
        seg_t = t[a:b] - start
        tone = sum(np.sin(2 * np.pi * f0 * k * seg_t) * np.exp(-((f0 * k - formant) / 600) ** 2) for k in range(1, 40))
        out[a:b] = tone * np.hanning(b - a)
    return out


def test_intelligibility_falls_as_noise_rises():
    clean = _speechlike()
    rng = np.random.default_rng(1)
    scores = []
    for snr in (30, 5, -5, -15):
        noise = rng.standard_normal(len(clean))
        noise *= np.sqrt(np.mean(clean ** 2) / np.mean(noise ** 2)) / 10 ** (snr / 20)
        scores.append(perception.intelligibility(clean, clean + noise, FS))
    assert perception.intelligibility(clean, clean, FS) == pytest.approx(1.0, abs=1e-6)
    assert scores == sorted(scores, reverse=True) and scores[0] > 0.9 and scores[-1] < 0.7
    assert perception.intelligibility(clean[:1000], clean[:1000], FS) is None   # too short to judge


def test_note_pitches_finds_a_detuned_note():
    fs = 44100
    t = np.arange(int(1.0 * fs)) / fs
    def tone(hz):
        return sum(np.sin(2 * np.pi * hz * k * t[: fs // 2]) / k for k in range(1, 6))
    audio = np.concatenate([tone(220.0), tone(220.0 * 2 ** (30 / 1200))])   # A3, then A3 30 cents sharp
    got = perception.note_pitches(audio, fs, [{"start": 0.0, "end": 0.5, "pitch": 57},
                                              {"start": 0.5, "end": 1.0, "pitch": 57}])
    assert abs(got[0]["cents"]) <= 3 and 26 <= got[1]["cents"] <= 34
    assert all("reading" not in g for g in got) and abs(got[1].get("glide_cents", 0)) < 30


def _harmonic_tone(hz, seconds, fs=44100, partials=5):
    t = np.arange(int(seconds * fs)) / fs
    return sum(np.sin(2 * np.pi * hz * k * t) / k for k in range(1, partials + 1))


def test_note_pitches_sets_aside_a_ringing_note_and_an_overtone():
    """The false alarms of the old check: the previous note still ringing (+500 cents on a
    part that was fine) and a tracker locked onto the 3rd harmonic."""
    fs = 44100
    ringing = np.concatenate([_harmonic_tone(220.0, 0.5), _harmonic_tone(220.0, 0.5) + 0.05 * _harmonic_tone(330.0, 0.5)])  # A3 rings over E4
    got = perception.note_pitches(ringing, fs, [{"start": 0.0, "end": 0.5, "pitch": 57},
                                                {"start": 0.5, "end": 1.0, "pitch": 64}])
    assert "reading" not in got[0] and got[1]["reading"] == "another note"
    t = np.arange(int(0.6 * fs)) / fs
    third = np.sin(2 * np.pi * 330.0 * t)                     # only A2's 3rd harmonic sounds
    got = perception.note_pitches(third, fs, [{"start": 0.0, "end": 0.6, "pitch": 45}])
    assert got[0]["reading"] == "overtone"


def test_note_pitches_reads_past_a_slow_attack_and_hears_a_glide():
    fs = 44100
    t = np.arange(int(1.0 * fs)) / fs
    swell = np.minimum(1.0, t / 0.6) * np.sin(2 * np.pi * 220.0 * t)
    swell[: int(0.3 * fs)] += 0.3 * np.random.default_rng(0).standard_normal(int(0.3 * fs))  # bow noise first
    got = perception.note_pitches(swell, fs, [{"start": 0.0, "end": 1.0, "pitch": 57}])
    assert abs(got[0]["cents"]) <= 5
    # Portamento: the note starts a whole tone low and slides up over 150 ms.
    hz = np.where(t < 0.15, 196.0 * (220.0 / 196.0) ** (t / 0.15), 220.0)
    slide = np.sin(2 * np.pi * np.cumsum(hz) / fs)
    got = perception.note_pitches(slide, fs, [{"start": 0.0, "end": 1.0, "pitch": 57}])
    assert abs(got[0]["cents"]) <= 5 and got[0]["glide_cents"] < -perception.GLIDE_CENTS


def test_spectrogram_png_is_a_valid_image():
    png = perception.spectrogram_png(_speechlike(), FS, lines=[1.0], width=300, height=100)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", png[16:24])
    assert (w, h) == (300, 100)
    idat = png[png.index(b"IDAT") + 4: png.index(b"IEND") - 8]
    assert len(zlib.decompress(idat)) == h * (1 + w * 3)


def test_show_spectrogram_returns_a_picture_to_claude(monkeypatch):
    from creaper import ear_tools, server
    audio = np.stack([_speechlike()] * 2, axis=1)
    monkeypatch.setattr(ear_tools, "_render", lambda *a: (audio, FS, {
        "track": "master", "start": {"seconds": 0.0, "bar": 1}, "end": {"seconds": 3.0, "bar": 3}}))
    monkeypatch.setattr(ear_tools, "call", lambda cmd, **kw: {"regions": [
        {"name": "Drop", "start": {"seconds": 1.5, "bar": 2}}], "markers": []})
    result = asyncio.run(server.mcp.call_tool("show_spectrogram", {}))
    blocks = result if isinstance(result, list) else getattr(result, "content", result)
    if isinstance(blocks, tuple):
        blocks = blocks[0]
    kinds = [getattr(b, "type", None) for b in blocks]
    assert "image" in kinds and "text" in kinds
    text = next(b.text for b in blocks if getattr(b, "type", None) == "text")
    assert "Drop" in text


def _tone(seconds, fs=FS):
    t = np.arange(int(seconds * fs)) / fs
    return 0.3 * np.sin(2 * np.pi * 220 * t)


def test_ending_profile_tells_a_fade_a_silence_and_a_cut_apart():
    steady = perception.ending_profile(_tone(16), FS)
    assert steady["trailing_silence_s"] == 0 and abs(steady["end_vs_loudest_db"]) < 1 and steady["abrupt"]
    faded = _tone(16) * np.concatenate([np.ones(10 * FS), np.linspace(1, 0.02, 6 * FS)])
    assert perception.ending_profile(faded, FS)["end_vs_loudest_db"] < -6
    long_fade = _tone(16) * np.concatenate([np.ones(8 * FS), np.linspace(1, 0.3, 8 * FS)])   # like REAPER's 8 s fade
    assert perception.ending_profile(long_fade, FS)["end_vs_loudest_db"] < -6
    gap = perception.ending_profile(np.concatenate([_tone(14), np.zeros(2 * FS)]), FS)
    assert 1.9 <= gap["trailing_silence_s"] <= 2.1
    t = np.arange(16 * FS) / FS
    dying = _tone(16) * np.exp(-np.maximum(0, t - 8) * 1.5)
    assert not perception.ending_profile(dying, FS)["abrupt"]


def test_check_ending_measures_one_region(monkeypatch, tmp_path):
    import soundfile as sf
    from creaper import ear_tools
    renders = tmp_path / "renders"
    renders.mkdir()
    monkeypatch.setattr(ear_tools.bridge, "directory", tmp_path)
    asked = {}

    def fake_call(cmd, **kw):
        if cmd == "get_project_overview":
            return {"length": {"seconds": 60.0}, "regions": [
                {"name": "shipment_arrived", "start": {"seconds": 0.0}, "end": {"seconds": 8.0}},
                {"name": "country_falls", "start": {"seconds": 20.0}, "end": {"seconds": 32.0}}]}
        asked.update(kw)
        f = renders / "r.wav"
        hit = _tone(12)                     # a cue that stops while still sounding: a stinger's hard end
        sf.write(str(f), np.stack([hit, hit], axis=1), FS)
        return {"files": [str(f)]}
    monkeypatch.setattr(ear_tools, "call", fake_call)
    r = ear_tools.check_ending(kind="stinger", region="Country_Falls")
    assert (asked["start_seconds"], asked["end_seconds"]) == (20.0, 32.0)
    assert r["region"] == "Country_Falls" and r["length_seconds"] == 12.0 and r["verdict"] == "fine for its use"
    with pytest.raises(ValueError, match="regions: shipment_arrived, country_falls"):
        ear_tools.check_ending(kind="stinger", region="tdi_founded")


def test_measure_tracks_reads_every_stem_from_one_render(monkeypatch, tmp_path):
    import soundfile as sf
    from creaper import ear_tools
    renders = tmp_path / "renders"
    renders.mkdir()
    monkeypatch.setattr(ear_tools.bridge, "directory", tmp_path)
    calls = []

    def fake_call(cmd, **kw):
        calls.append(cmd)
        if cmd == "get_project_overview":
            return {"tracks": [{"number": 1, "name": "Bass", "item_count": 1}, {"number": 2, "name": "Hats", "item_count": 1},
                               {"number": 3, "name": "Empty", "item_count": 0}]}
        t = np.arange(4 * FS) / FS
        low, high = 0.4 * np.sin(2 * np.pi * 60 * t), 0.1 * np.random.default_rng(0).standard_normal(len(t))
        files = []
        for n, sig in ((1, low), (2, np.convolve(high, [1, -1], mode="same"))):
            f = renders / f"stem_{n}.wav"
            sf.write(str(f), np.stack([sig, sig], axis=1), FS)
            files.append(str(f))
        return {"stems": [{"track": {"number": 1, "name": "Bass"}, "file": files[0]},
                          {"track": {"number": 2, "name": "Hats"}, "file": files[1]}], "files": files}
    monkeypatch.setattr(ear_tools, "call", fake_call)
    r = ear_tools.measure_tracks()
    assert calls.count("render_stems") == 1
    assert r["tracks"]["Bass"]["energy_pct"]["low"] > 80 and r["tracks"]["Hats"]["energy_pct"]["high"] > 50
    assert not list(renders.iterdir())   # the stems are cleaned up


def test_the_spectrogram_window_follows_the_length():
    """A 1 s sound effect gets a 12 ms window (its 10-50 ms crack shows), a song the 93 ms one."""
    from creaper import perception
    assert perception.spectrogram_window(44100, 44100) == 512
    assert perception.spectrogram_window(44100 * 5, 44100) == 2048
    assert perception.spectrogram_window(44100 * 180, 44100) == 4096
    assert perception.spectrogram_window(22050 * 180, 22050) == 2048
