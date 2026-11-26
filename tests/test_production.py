import pytest

from creaper import styles, theory
from creaper.knowledge import Knowledge
from creaper.server import Lfo, Ramp, _automation_points


def n(pitch, start, length=0.5, velocity=100, channel=1):
    return {"pitch": pitch, "start": start, "length": length, "velocity": velocity, "channel": channel}


# --------------------------------------------------------------------- MIDI

def test_quantize_full_partial_and_swing():
    notes = [n(60, 0.07), n(62, 0.48), n(64, 1.02)]
    assert [x["start"] for x in theory.quantize(notes, 0.25)] == [0.0, 0.5, 1.0]
    assert theory.quantize(notes, 0.25, strength=0.5)[0]["start"] == pytest.approx(0.035)
    swung = theory.quantize([n(60, 0.25), n(62, 0.5)], 0.25, swing=66.67)
    assert swung[0]["start"] == pytest.approx(1 / 3, abs=1e-3)  # off-beat 16th delayed
    assert swung[1]["start"] == 0.5                               # on-beat untouched


def test_humanize_stays_in_range_and_is_seedable():
    notes = [n(60, i * 0.5, velocity=126) for i in range(20)]
    a = theory.humanize(notes, timing=0.05, velocity=10, seed=1)
    assert a == theory.humanize(notes, timing=0.05, velocity=10, seed=1)
    assert all(abs(x["start"] - y["start"]) <= 0.05 + 1e-9 and 1 <= x["velocity"] <= 127 for x, y in zip(a, notes))


def test_transpose_and_range_check():
    assert [x["pitch"] for x in theory.transpose([n(60, 0), n(64, 1)], -12)] == [48, 52]
    with pytest.raises(ValueError):
        theory.transpose([n(120, 0)], 12)


def test_snap_to_scale():
    # C# and F# into C major: C# -> C (tie goes down), F# -> F (tie goes down)
    snapped = theory.snap_to_scale([n(61, 0), n(66, 1), n(64, 2)], "C", "major")
    assert [x["pitch"] for x in snapped] == [60, 65, 64]
    assert theory.snap_to_scale([n(61, 0)], "C", "major", "up")[0]["pitch"] == 62
    assert theory.snap_to_scale([n(70, 0)], "A", "minor")[0]["pitch"] == 69  # A# -> A
    with pytest.raises(ValueError):
        theory.snap_to_scale([n(60, 0)], "C", "klingon")


def test_velocity_fixed_ramp_and_scale():
    notes = [n(60, 0, velocity=50), n(60, 1, velocity=50), n(60, 2, velocity=50)]
    assert [x["velocity"] for x in theory.set_velocity(notes, value=90)] == [90, 90, 90]
    assert [x["velocity"] for x in theory.set_velocity(notes, start=40, end=120)] == [40, 80, 120]
    assert [x["velocity"] for x in theory.set_velocity(notes, scale=3)] == [127, 127, 127]


def test_strum_and_legato():
    chord = [n(64, 0, 2), n(60, 0, 2), n(67, 0, 2)]
    up = theory.strum(chord, delay=0.05)
    assert [(x["pitch"], x["start"]) for x in up] == [(60, 0.0), (64, 0.05), (67, 0.1)]
    down = theory.strum(chord, delay=0.05, direction="down")
    assert [x["pitch"] for x in down] == [67, 64, 60]
    lines = theory.legato([n(60, 0, 0.25), n(62, 1, 0.25), n(64, 2, 0.25)])
    assert [x["length"] for x in lines] == [1.0, 1.0, 0.25]


# --------------------------------------------------------------- automation

def test_ramp_points():
    pts = _automation_points(None, Ramp(start_bar=9, end_bar=17, start_value=20, end_value=80), None)
    assert [(p["bar"], p["value"], p["shape"]) for p in pts] == [(9, 20, "smooth"), (17, 80, "linear")]
    with pytest.raises(ValueError):
        _automation_points(None, Ramp(start_bar=5, end_bar=5, start_value=0, end_value=1), None)


@pytest.mark.parametrize("wave", ["sine", "triangle", "square", "saw"])
def test_lfo_points_stay_in_range_and_span(wave):
    pts = _automation_points(None, None, Lfo(start_bar=1, end_bar=3, cycles_per_bar=2, low=-6, high=0, wave=wave))
    assert min(p["value"] for p in pts) >= -6 - 1e-9 and max(p["value"] for p in pts) <= 0 + 1e-9
    assert pts[0]["bar"] == 1 and pts[-1]["bar"] == pytest.approx(3)


def test_needs_something():
    with pytest.raises(ValueError):
        _automation_points(None, None, None)


# ------------------------------------------------------------------- styles

def test_find_styles_by_name_and_alias():
    assert styles.find_style("DnB").name == "drum and bass"
    assert styles.find_style("90s r&b").name == "90s r&b"
    assert styles.find_style("rnb").name == "r&b"
    with pytest.raises(ValueError, match="no genre profile"):
        styles.find_style("sea shanty")
    for s in styles.STYLES:
        assert s.lufs[0] < s.lufs[1] and s.lra[0] < s.lra[1]


def test_compare_flags_loud_and_peaky_masters():
    analysis = {
        "loudness": {"integrated_lufs": -5.0, "loudness_range_lu": 2.0},
        "levels": {"true_peak_dbtp": 0.4},
        "stereo": {"low_end_correlation_below_150hz": 0.3},
        "spectrum": {"bands": {"sub (20-60 Hz)": {"share_pct": 20}, "bass (60-250 Hz)": {"share_pct": 40}},
                     "spectral_centroid_hz": 1500},
    }
    findings = {f["area"]: f for f in styles.compare(analysis, styles.find_style("lo-fi"))}
    assert findings["integrated loudness (LUFS)"]["verdict"] == "high"
    assert findings["true peak (dBTP)"]["verdict"] == "high"
    assert findings["loudness range (LU)"]["verdict"] == "low"
    assert findings["low-end mono compatibility"]["verdict"] == "check"
    assert findings["low end (% of energy below 250 Hz)"]["verdict"] == "info"
    ok = styles.compare({"loudness": {"integrated_lufs": -12, "loudness_range_lu": 6},
                         "levels": {"true_peak_dbtp": -1.5}}, styles.find_style("lo-fi"))
    assert all(f["verdict"] == "ok" for f in ok)


# ---------------------------------------------------------------- knowledge

def test_knowledge_store(tmp_path):
    k = Knowledge(tmp_path / "knowledge.json")
    a = k.add("Prefers dark, warm pads", "preference")
    k.add("Cutoff is called 'CutOff' on the Mini V3", "plugin", "Mini V3")
    assert k.add("prefers dark, warm pads", "preference")["id"] == a["id"]  # no duplicates
    assert [x["topic"] for x in k.find("pads")] == ["preference"]
    assert k.find(subject="mini")[0]["subject"] == "Mini V3"
    assert len(Knowledge(tmp_path / "knowledge.json").find()) == 2
    k.delete(a["id"])
    assert len(k.find()) == 1
    with pytest.raises(ValueError):
        k.add("x", "gossip")


def test_tone_findings_judge_harshness_by_the_style_tone():
    tone = {"harsh_2_5k_pct_p95": 13.6, "sibilance_5_10k_pct_p95": 3.0, "mud_200_500_pct_median": 12.0,
            "crest_db_p10": 11.0, "resonances": [{"hz": 440, "note": "A4", "db_above_surroundings": 12.0}]}
    dark = {f["area"].split(":")[0]: f for f in styles.tone_findings(tone, "dark")}
    bright = {f["area"].split(":")[0]: f for f in styles.tone_findings(tone, "bright")}
    assert dark["harshness"]["verdict"] == "high" and "3 kHz" in dark["harshness"]["advice"]
    assert bright["harshness"]["verdict"] == "ok"
    assert dark["mud"]["verdict"] == "ok" and dark["liveliest seconds' crest factor (dB, p10)"]["verdict"] == "ok"
    assert dark["resonances (narrow peaks that stay put)"]["measured"] == ["440 Hz (A4) +12 dB"]
    assert styles.harsh_limit("neutral", gate=True) > styles.harsh_limit("neutral")
    squashed = styles.tone_findings({"crest_db_p10": 4.0}, "neutral")
    assert squashed[0]["verdict"] == "low"


def test_compare_fails_a_flat_song_unless_it_is_ambient():
    flat = {"loudness": {"integrated_lufs": -9, "loudness_range_lu": 1.4}}
    house = {f["area"]: f for f in styles.compare(flat, styles.find_style("house"))}
    assert house["loudness range (LU)"]["verdict"] == "fail"
    assert "same level" in house["loudness range (LU)"]["advice"]
    ambient = styles.find_style("ambient")
    assert styles.is_ambient(ambient)
    calm = {f["area"]: f for f in styles.compare(flat, ambient)}
    assert calm["loudness range (LU)"]["verdict"] != "fail"
    loop = {f["area"]: f for f in styles.compare({**flat, "duration_seconds": 8.0}, styles.find_style("house"))}
    assert loop["loudness range (LU)"]["verdict"] == "low"


def test_compare_includes_tone_over_time():
    measured = {"tone_over_time": {"harsh_2_5k_pct_p95": 30.0}}
    areas = [f["area"] for f in styles.compare(measured, styles.find_style("house"))]
    assert any(a.startswith("harshness") for a in areas)


def test_a_low_pass_that_never_opens_is_called_out(monkeypatch):
    from creaper import server
    from creaper.server import AutomationPoint
    fx = [{"index": 1, "name": "VST3i: Prophet-5 V (Arturia)"}, {"index": 2, "name": "JS: Resonant Lowpass Filter"},
          {"index": 3, "name": "JS: RBJ Highpass/Lowpass Filters"}]
    monkeypatch.setattr(server, "call", lambda cmd, **kw: {"fx": fx} if cmd == "get_track_details" else {"written": 4})
    parked = [AutomationPoint(bar=b, value=v) for b, v in ((1, 4500), (97, 700), (113, 4500), (177, 4500))]
    out = server.write_automation(track="Lead", target="fx", fx=2, parameter="Frequency (Hz)", points=parked)
    assert "never opens past 4500 Hz" in out["warning"] and out["written"] == 4
    opened = parked + [AutomationPoint(bar=114, value=20000)]
    assert "warning" not in server.write_automation(track="Lead", target="fx", fx=2, parameter="Frequency (Hz)", points=opened)
    # Not a low pass, or not its cutoff: nothing to say.
    assert "warning" not in server.write_automation(track="Lead", target="fx", fx=1, parameter="Cutoff", points=parked)
    assert "warning" not in server.write_automation(track="Lead", target="fx", fx=2, parameter="Resonance",
                                                    points=[AutomationPoint(bar=1, value=0.4)])


def test_volume_rides_written_as_the_parts_level_are_called_out(monkeypatch):
    """Live 2026-11-17: rides written at the levels the parts were mixed at stacked on the
    faders and put every part twice as far down."""
    from creaper import server
    from creaper.server import AutomationPoint, Ramp
    fader = {"volume_db": -8.6}
    monkeypatch.setattr(server, "call", lambda cmd, **kw: fader if cmd == "describe_track" else {"points_written": 3})
    as_levels = [AutomationPoint(bar=b, value=v) for b, v in ((1, -8.6), (17, -7.1), (33, -8.6))]
    out = server.write_automation(track="Lead", target="volume", points=as_levels)
    assert "adds to the track's fader (-8.6 dB)" in out["warning"] and out["level_in_the_mix_db"] == [-17.2, -15.7]
    rides = server.write_automation(track="Lead", target="volume", ramp=Ramp(start_bar=1, end_bar=9, start_value=0, end_value=1.5))
    assert "warning" not in rides and rides["fader_db"] == -8.6 and rides["level_in_the_mix_db"] == [-8.6, -7.1]
    fader["volume_db"] = 0.0
    assert "fader_db" not in server.write_automation(track="Lead", target="volume", points=as_levels)


def test_notes_say_a_fix_is_for_its_sound_not_a_default(tmp_path, monkeypatch):
    from creaper import server
    monkeypatch.setattr(server, "knowledge", Knowledge(tmp_path / "k.json"))
    read = server.find_notes()["how_to_read"]
    assert "never as defaults for a song in another style" in read
    assert "never \"by default\"" in server.save_note.__doc__


def test_earlier_points_a_write_clears_are_named(monkeypatch):
    """Fable, 2026-11-24: level nudges written in one call across two regions wiped the shell
    swells between them without a word."""
    from creaper import server
    from creaper.server import AutomationPoint
    answer = {"points_written": 4, "points_replaced": 7,
              "earlier_points_removed": {"count": 3, "from": {"bar": 5, "beat": 1.0}, "to": {"bar": 6, "beat": 3.5}}}
    monkeypatch.setattr(server, "call", lambda cmd, **kw: answer if cmd == "write_automation" else {"volume_db": 0.0})
    pts = [AutomationPoint(bar=b, value=v) for b, v in ((1, -2), (3, -2), (9, -1), (11, -1))]
    out = server.write_automation(track="Layers", target="volume", points=pts)
    assert "cleared 3 earlier point(s) between bar 5 beat 1 and bar 6 beat 3.5" in out["cleared"]
    answer.pop("earlier_points_removed")
    assert "cleared" not in server.write_automation(track="Layers", target="volume", points=pts)


def test_a_set_of_regions_goes_in_one_call(monkeypatch):
    from creaper import server
    from creaper.server import MarkerSpec
    sent = []
    monkeypatch.setattr(server, "call", lambda cmd, **kw: sent.append(kw) or {"name": kw["name"]})
    assert server.add_marker(name="Intro", bar=1, end_bar=9) == {"name": "Intro"}
    out = server.add_marker(markers=[MarkerSpec(name=f"hit_{k}", bar=2 * k + 1, end_bar=2 * k + 2) for k in range(3)])
    assert out["added"] == 3 and [m["name"] for m in sent[1:]] == ["hit_0", "hit_1", "hit_2"]
    assert sent[2]["start_bar"] == 3 and sent[2]["end_bar"] == 4
    import pytest
    with pytest.raises(ValueError):
        server.add_marker(name="x")
    with pytest.raises(ValueError):
        server.add_marker(color="#FF0000")             # a colour with no marker isn't dropped silently
    with pytest.raises(Exception):
        MarkerSpec(name="a", bar=1, color="red")
    from creaper.bridge import BridgeError

    def third_fails(cmd, **kw):
        if kw["name"] == "c":
            raise BridgeError("no")
        return {"name": kw["name"]}
    monkeypatch.setattr(server, "call", third_fails)
    out = server.add_marker(markers=[MarkerSpec(name=n, bar=i + 1) for i, n in enumerate("abcd")])
    assert out["added"] == 2 and out["not_added"] == ["c", "d"] and out["failed"]["name"] == "c"
