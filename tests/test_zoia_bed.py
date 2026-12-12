"""The tension bed (backlog task 2.2): one held note, a cross-fed pair of delay lines,
one Tension control. The twin's Diffuser, Compressor and reverb are stand-ins, so these
tests hold what the twin can show: the patch is whole and within budget, its loop stays
under 0 dB at every macro setting, it follows the note, Tension moves it one way, it
dies away and its two sides differ. Renders are 10 s or less, except the die-away."""

import math

import numpy as np
import pytest

from creaper import zoia
from creaper import zoia_bed as zb
from creaper import zoia_design as zd
from creaper import zoia_judge as zj
from creaper import zoia_twin as zt
from creaper import zoia_voice as zv

FS = zt.FS
SOUNDS = sorted(zb.BED_SOUNDS)


def _render(patch, notes, snapshot, seconds, note=None, length=None, seed=0):
    n = notes["play"][0][0] if note is None else note
    play = [[n, 100, 0.0, seconds if length is None else length]]
    audio, report = zt.render(patch, notes=play, cc_snapshot=snapshot, seconds=seconds, seed=seed, clip=False)
    return audio, report


def _rms_db(x):
    return 10 * math.log10(max(float(np.mean(np.square(x))), 1e-20))


def _centroid(x):
    s = np.abs(np.fft.rfft(x)) ** 2
    f = np.fft.rfftfreq(len(x), 1 / FS)
    return float((s * f).sum() / s.sum())


# ------------------------------------------------------------------------- the file

@pytest.mark.parametrize("sound", SOUNDS)
def test_every_bed_is_a_32768_byte_file_that_round_trips_and_compiles_clean(sound):
    patch, report, notes = zb.design_bed(sound)
    data = zoia.build(patch)
    assert len(data) == 32768
    assert zoia.build(zoia.parse(data)) == data
    assert report.warnings == []
    assert report.cpu < 60.0
    assert notes["cpu_estimate_percent"] == round(report.cpu, 1)


@pytest.mark.parametrize("sound", SOUNDS)
def test_the_notes_keep_the_builder_contract(sound):
    spec, notes = zb.bed_spec(sound)
    for key in ("kind", "cc_snapshot", "not_built", "assumes", "play", "check", "prints"):
        assert key in notes, key
    assert notes["kind"] == "bed"
    ccs = [m["cc"] for m in spec["macros"]]
    assert ccs and all(zv.FIRST_CC <= cc <= 119 and cc not in zv.SKIP_CCS for cc in ccs)
    assert set(notes["cc_snapshot"]) == set(ccs)
    assert [m["name"] for m in spec["macros"]] == ["Tension", "Brightness", "Motion", "Air", "Dissolve"]
    names = [p["name"] for p in notes["prints"]]
    assert names == ["low", "middle", "high"]
    tension = notes["tension_cc"]
    values = [p["cc_snapshot"][tension] for p in notes["prints"]]
    assert values == sorted(values) and len(set(values)) == 3
    for p in notes["prints"]:
        assert {k: v for k, v in p["cc_snapshot"].items() if k != tension} == \
               {k: v for k, v in notes["cc_snapshot"].items() if k != tension}


def test_a_sound_outside_the_table_or_its_fields_is_refused_with_the_reason():
    with pytest.raises(zd.DesignError, match="no bed sound"):
        zb.bed_spec("lullaby")
    with pytest.raises(zd.DesignError, match="not bed fields"):
        zb.bed_spec({"wobble": 1})
    with pytest.raises(zd.DesignError, match="seed 0 is the root"):
        zb.bed_spec({"seeds": [{"semitones": 3}, {"semitones": 7}]})
    with pytest.raises(zd.DesignError, match="times_ms"):
        zb.bed_spec({"times_ms": [10.0, 300.0]})


def test_a_custom_bed_takes_dreads_fields_for_what_it_leaves_out():
    spec, notes = zb.bed_spec({"loop_filter": "bandpass", "note": 40})
    assert notes["sound"] == "custom"
    assert notes["play"][0][0] == 40


# ------------------------------------------------------------------------- the loop

def test_one_pass_of_the_loop_stays_under_0_db_at_every_tension():
    assert zb.loop_pass_db(127) == pytest.approx(zb.LOOP_TOP_DB)
    assert all(zb.loop_pass_db(cc) < 0.0 for cc in range(128))
    assert zb.loop_pass_db(0) < zb.loop_pass_db(64) < zb.loop_pass_db(127)


@pytest.mark.parametrize("sound", SOUNDS)
@pytest.mark.parametrize("every", [0, 127])
def test_every_macro_at_its_end_compiles_with_no_feedback_warning(sound, every):
    spec, _ = zb.bed_spec(sound)
    fixed = zb.spec_at(spec, every=every)
    assert fixed["macros"] == []
    _, report = zd.compile_patch(fixed)
    assert report.warnings == [], report.warnings


def test_spec_at_puts_each_knob_where_the_cc_would():
    spec, notes = zb.bed_spec("dread")
    tension = notes["tension_cc"]
    mac = next(m for m in spec["macros"] if m["cc"] == tension)
    target = next(t for t in mac["to"] if t["target"] == "feedback.level")
    low = zb.spec_at(spec, {tension: 0})
    high = zb.spec_at(spec, {tension: 127})
    level = lambda s: next(m for m in s["modules"] if m["id"] == "feedback")["params"]["level"]["knob"]
    assert level(low) == pytest.approx(target["from"]["knob"])
    assert level(high) == pytest.approx(target["to"]["knob"])


# ------------------------------------------------------------------------ the sound

@pytest.mark.parametrize("where", ["bottom", "snapshot", "top"])
def test_the_bed_renders_finite_and_under_full_scale_with_every_macro_at_each_end(where):
    patch, report, notes = zb.design_bed("dread")
    ccs = [m["cc"] for m in report.macros]
    snapshot = {"bottom": {cc: 0 for cc in ccs}, "snapshot": notes["cc_snapshot"],
                "top": {cc: 127 for cc in ccs}}[where]
    audio, twin = _render(patch, notes, snapshot, 8.0)
    assert np.all(np.isfinite(audio))
    assert float(np.abs(audio).max()) < 1.0
    assert twin.over_full_scale == []
    assert float(np.abs(audio[int(4 * FS):]).max()) > 10 ** (-40 / 20)     # and it sounds


def test_the_seeds_follow_the_note_c2_and_g2_a_fifth_apart():
    """A plain bed (one sine an octave up as the second seed, no noise, nothing fed back)
    so the root is the strongest line under 150 Hz."""
    sound = {"seeds": [{"wave": "sine", "semitones": 0, "level": 1.0},
                       {"wave": "sine", "semitones": 12, "level": 0.1}],
             "fm_top": 0.0, "air": 0.0, "tension": 0.0, "dry": 0.5, "attack_ms": 50.0}
    patch, report, notes = zb.design_bed(sound)
    roots = []
    for note in ("C2", "G2"):
        audio, _ = _render(patch, notes, notes["cc_snapshot"], 6.0, note=note)
        x = audio[int(2 * FS):, 0]
        s = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
        f = np.fft.rfftfreq(len(x), 1 / FS)
        band = (f > 40) & (f < 150)
        roots.append(float(f[band][np.argmax(s[band])]))
    assert roots[0] == pytest.approx(65.41, rel=0.01)
    assert roots[1] / roots[0] == pytest.approx(2 ** (7 / 12), rel=0.01)


def test_tension_raises_the_level_or_the_brightness_one_way():
    patch, report, notes = zb.design_bed("dread")
    tension = notes["tension_cc"]
    levels, centroids = [], []
    for value in (0, 64, 127):
        snap = {**notes["cc_snapshot"], tension: value}
        audio, _ = _render(patch, notes, snap, 10.0)
        x = audio[int(5 * FS):].mean(axis=1)
        levels.append(_rms_db(x))
        centroids.append(_centroid(x))
    rising = lambda v: all(b > a for a, b in zip(v, v[1:]))
    assert rising(levels) or rising(centroids), (levels, centroids)


def test_the_bed_dies_away_60_db_within_20_s_of_note_off_at_the_top_of_tension():
    patch, report, notes = zb.design_bed("dread")
    snap = {**notes["cc_snapshot"], notes["tension_cc"]: 127}
    held = 4.0
    audio, _ = _render(patch, notes, snap, held + zb.DIE_AWAY_S, length=held)
    x = audio.mean(axis=1)
    held_db = _rms_db(x[int((held - 1.0) * FS):int(held * FS)])
    end_db = _rms_db(x[-int(1.0 * FS):])
    assert end_db < held_db - 60.0, (held_db, end_db)


def test_left_and_right_are_not_the_same_signal():
    patch, report, notes = zb.design_bed("dread")
    audio, _ = _render(patch, notes, notes["cc_snapshot"], 10.0)
    left, right = audio[int(4 * FS):, 0], audio[int(4 * FS):, 1]
    corr = float(np.corrcoef(left, right)[0, 1])
    assert corr < 0.95
    assert not np.allclose(left, right)


# -------------------------------------------------------------------- the level (task 3.2)

@pytest.mark.parametrize("sound", SOUNDS)
def test_the_check_holds_plays_peak_to_the_target_and_says_the_level_is_the_twins(sound):
    _, _, notes = zb.design_bed(sound)
    t = zj.TARGET_PEAK_DBFS
    assert notes["check"]["peak_dbfs@first"] == [t - 1.0, t + 1.0]
    assert notes["level"]["target_dbfs"] == t
    assert any(line.startswith("the level") and "twin" in line for line in notes["assumes"])


def test_a_bed_of_your_own_is_told_how_to_set_its_level():
    _, _, notes = zb.design_bed({**zb.BED_SOUNDS["dread"], "out_db": 0.0})
    assert any(line.startswith("the level") and "out_db" in line for line in notes["not_built"])


def test_radio_wash_reaches_the_target_by_18_s_and_stays_under_full_scale():
    """A bed peaks late (37-59 s into play on the presets: their out_db was set on renders of
    all 64 s, about 100 s each on the twin). 'radio wash' is within 1 dB of its peak by 17 s,
    so 18 s of it shows its level."""
    patch, _, notes = zb.design_bed("radio wash")
    audio, report = _render(patch, notes, notes["cc_snapshot"], 18.0, length=notes["play"][0][3])
    peak = 20 * math.log10(float(np.abs(audio).max()))
    assert zj.TARGET_PEAK_DBFS - 1.0 <= peak <= zj.TARGET_PEAK_DBFS + 1.0
    assert report.over_full_scale == []
