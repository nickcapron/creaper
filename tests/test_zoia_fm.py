"""The FM voice (zoia_fm): a sine carrier with its FM input fed by a sine modulator
through a VCA. These tests play the patches on the twin (zoia_twin) and measure what a
listener would hear: the pitch, where the sidebands sit, how the brightness moves with
the index, the macros, the snapshot and voice stealing. The last test writes the same
two-operator sound in plain numpy (the "coded twin") and compares it with the render."""

import math

import numpy as np
import pytest
from scipy.signal.windows import blackmanharris

from creaper import zoia
from creaper import zoia_design as zd
from creaper import zoia_fm as fm
from creaper import zoia_judge as zj
from creaper import zoia_probe as zp
from creaper import zoia_twin as zt
from creaper import zoia_voice as zv

FS = zt.FS


def _hz(note):
    return 440.0 * 2 ** ((note - 69) / 12)


def _steady(ratio, index, **more):
    """One voice whose index and level hold while the note does: what a steady measure needs."""
    return {"ratio": ratio, "index": index, "voices": 1,
            "index_env": {"attack_ms": 1, "decay_ms": 20, "sustain": 1.0, "release_ms": 50},
            "amp_env": {"attack_ms": 2, "decay_ms": 50, "sustain": 1.0, "release_ms": 50}, **more}


def _render(sound, notes, snapshot=True, voices=None, ccs=(), **options):
    patch, report, notes_ = fm.design_fm(sound, voices=voices)
    audio, twin = zt.render(patch, notes, ccs, notes_["cc_snapshot"] if snapshot else None, **options)
    return audio[:, 0], twin, notes_


def _span(x, start, end):
    return x[int(start * FS):int(end * FS)]


def _centroid(x, note):
    return fm.centroid_over_f0(x, FS, _hz(note))


# ------------------------------------------------------------------------- the file

@pytest.mark.parametrize("name", list(fm.FM_SOUNDS))
def test_every_sound_is_a_full_size_file_that_parses_and_builds_back_the_same(name):
    patch, report, notes = fm.design_fm(name)
    data = zoia.build(patch)
    assert len(data) == 32768
    assert zoia.build(zoia.parse(data)) == data
    # the compiler takes audio into fm_in without a word
    assert report.warnings == []
    assert report.cpu < zd.CPU_WARN


def test_the_notes_keep_the_builder_contract():
    spec, notes = fm.fm_spec("fm bell", "Bell")
    for key in ("kind", "cc_snapshot", "not_built", "assumes", "play", "check"):
        assert key in notes
    assert notes["kind"] == "fm"
    assert spec["name"] == "Bell"
    assert all(0 <= v <= 127 for v in notes["cc_snapshot"].values())
    assert any("index" in line and "not yet measured" in line for line in notes["assumes"])
    assert all(len(p) == 4 for p in notes["play"])
    names = [m["name"] for m in spec["macros"]]
    assert names == ["Index", "Index decay", "Mod detune", "Attack", "Release"]
    assert [m["cc"] for m in spec["macros"]] == list(range(zv.FIRST_CC, zv.FIRST_CC + 5))
    assert set(notes["cc_snapshot"]) == {m["cc"] for m in spec["macros"]}
    # a one-shot's envelopes have no release: its fifth macro is the length
    assert [m["name"] for m in fm.fm_spec("confirm tone")[0]["macros"]][-1] == "Decay"
    # a dict in the table's fields works as well as a name
    assert fm.fm_spec(dict(fm.FM_SOUNDS["fm tine"]))[1]["kind"] == "fm"


def test_macros_skip_the_reserved_ccs_and_stop_before_120():
    spec, _ = fm.fm_spec("fm bell", first_cc=60)
    assert [m["cc"] for m in spec["macros"]] == [65, 66, 67, 68, 69]       # 60-64 are skipped
    spec, notes = fm.fm_spec("fm bell", first_cc=117)
    assert [m["cc"] for m in spec["macros"]] == [117, 118, 119]
    assert sum("no CC left" in line for line in notes["not_built"]) == 2


def test_fields_that_are_not_fm_fields_are_refused():
    with pytest.raises(zd.DesignError, match="not FM fields"):
        fm.fm_spec({"ratio": 2, "cutoff_hz": 800})
    with pytest.raises(zd.DesignError, match="ratio"):
        fm.fm_spec({"ratio": 40})
    with pytest.raises(zd.DesignError, match="no FM sound"):
        fm.fm_spec("fm gong")


# --------------------------------------------------------------------------- pitch

@pytest.mark.parametrize("ratio", [1.0, 2.0, 3.0])
@pytest.mark.parametrize("note", [36, 60, 84])
def test_the_played_pitch_is_within_2_cents_at_c2_c4_and_c6(ratio, note):
    x, _, _ = _render(_steady(ratio, 1.5), [(note, 100, 0.0, 0.6)])
    want = _hz(note)
    hz = zp.pitch_hz(_span(x, 0.1, 0.6), FS, want * 0.97, want * 1.03)
    assert abs(1200 * math.log2(hz / want)) < 2.0


def test_the_pitch_does_not_drift_with_the_index():
    # through-zero FM: the carrier's average frequency is the note at any index
    for index in (0.5, 2.0, 3.9):
        x, _, _ = _render(_steady(1.0, index), [(60, 100, 0.0, 0.6)])
        hz = zp.pitch_hz(_span(x, 0.1, 0.6), FS, _hz(60) * 0.97, _hz(60) * 1.03)
        assert abs(1200 * math.log2(hz / _hz(60))) < 2.0


# ------------------------------------------------------------------------ spectrum

def _peaks(x, f0, floor_db=-45.0):
    """The spectrum's peaks over floor_db from the top, as (frequency over f0, dB). A
    Blackman-Harris window: a Hann window's side lobes (-31 dB) would read as sidebands."""
    n = 1 << 18
    mag = np.abs(np.fft.rfft(x * blackmanharris(len(x)), n))
    db = 20 * np.log10(mag / mag.max() + 1e-12)
    f = np.fft.rfftfreq(n, 1 / FS)
    top = (db[1:-1] > db[:-2]) & (db[1:-1] >= db[2:]) & (db[1:-1] > floor_db) & (f[1:-1] > 20)
    i = np.flatnonzero(top) + 1
    return [(float(f[k] / f0), float(db[k])) for k in i]


def test_sidebands_sit_at_the_carrier_plus_and_minus_multiples_of_the_modulator():
    ratio, beta = 1.37, 1.0              # an inharmonic ratio: no two sidebands land together
    x, _, _ = _render(_steady(ratio, beta * ratio), [(57, 100, 0.0, 1.2)])
    seen = _peaks(_span(x, 0.2, 1.2), _hz(57))
    assert len(seen) >= 5
    for f, _ in seen:                     # every peak is |1 + k ratio| for some whole k
        assert min(abs(abs(1 + k * ratio) - f) for k in range(-8, 9)) < 0.003 * max(f, 1), f
    # and at the levels the Bessel functions give
    want = fm.partials(ratio, beta * ratio)
    got = dict(seen)
    for f, amp in want.items():
        if amp > 0.05:
            near = min(got, key=lambda g: abs(g - f))
            assert abs(near - f) < 0.003 * f
            assert got[near] - 20 * math.log10(amp / max(want.values())) == pytest.approx(0, abs=1.0)


def test_a_ratio_under_one_goes_through_the_cv_invert_and_puts_sidebands_at_half_steps():
    spec, _ = fm.fm_spec(_steady(0.5, 1.0))
    assert any(m["type"] == "cv_invert" for m in spec["modules"])
    x, _, _ = _render(_steady(0.5, 1.0), [(57, 100, 0.0, 1.2)])
    seen = [f for f, db in _peaks(_span(x, 0.2, 1.2), _hz(57), -30)]
    for want in (0.5, 1.0, 1.5, 2.0):
        assert min(abs(f - want) for f in seen) < 0.003


# ---------------------------------------------------------------------- brightness

def test_the_centroid_falls_as_the_index_envelope_decays():
    x, _, notes = _render("fm bell", [(72, 100, 0.0, 1.5)], free_running=False)
    c = [_centroid(_span(x, t - 0.025, t + 0.025), 72) for t in (0.04, 0.3, 0.6, 0.9, 1.3)]
    assert all(a > b for a, b in zip(c, c[1:])), c
    assert c[0] > 1.8 * c[-1]


def test_the_same_index_is_as_bright_at_c3_and_c5():
    sound = _steady(2.0, 2.0)
    low = _centroid(_span(_render(sound, [(48, 100, 0.0, 0.8)])[0], 0.2, 0.8), 48)
    high = _centroid(_span(_render(sound, [(72, 100, 0.0, 0.8)])[0], 0.2, 0.8), 72)
    assert high == pytest.approx(low, rel=0.10)


def test_the_index_macro_raises_the_centroid_one_way_from_cc_0_to_127():
    sound = _steady(2.0, 1.5)
    spec, _ = fm.fm_spec(sound)
    cc = next(m["cc"] for m in spec["macros"] if m["name"] == "Index")
    c = []
    for value in (0, 32, 64, 96, 127):
        x, _, _ = _render(sound, [(60, 100, 0.1, 0.6)], snapshot=False, ccs=[(None, cc, value, 0.0)])
        c.append(_centroid(_span(x, 0.3, 0.7), 60))
    assert all(a < b for a, b in zip(c, c[1:])), c
    assert c[0] < 1.05 and c[-1] > 1.6


def test_the_snapshot_gives_the_designed_sound_and_no_snapshot_a_duller_one():
    play = fm.fm_spec("fm bell")[1]["play"]
    with_snap, _, notes = _render("fm bell", play, free_running=False)
    without, _, _ = _render("fm bell", play, snapshot=False, free_running=False)
    t = play[1][2] + notes["check"]["centroid_over_f0@#1"]["at_s"][0]
    designed = _centroid(_span(with_snap, t - 0.025, t + 0.025), play[1][0])
    dull = _centroid(_span(without, t - 0.025, t + 0.025), play[1][0])
    lo, hi = notes["check"]["without_snapshot.centroid_over_f0@#1"]["range"][0]
    assert lo <= dull <= hi
    assert designed > 2 * dull


# ------------------------------------------------------------------- voices and levels

def test_four_notes_play_and_a_fifth_steals_the_oldest():
    sound = {**_steady(1.0, 0.3), "voices": 4}
    chord = [60, 64, 67, 71]
    x, _, _ = _render(sound, [(n, 100, 0.0, 1.2) for n in chord] + [(74, 100, 0.5, 0.7)])
    after = _span(x, 0.8, 1.2)
    n = 1 << 18
    mag = 20 * np.log10(np.abs(np.fft.rfft(after * np.hanning(len(after)), n)) + 1e-12)

    def at(note):
        i = int(round(_hz(note) * n / FS))
        return float(mag[i - 6:i + 7].max())
    loud = max(at(m) for m in chord[1:] + [74])
    assert at(60) < loud - 40                                   # the oldest note was taken
    assert all(at(m) > loud - 3 for m in chord[1:] + [74])      # the rest play on


def test_four_voices_fit_the_cpu_line_and_more_are_dropped_with_a_line():
    _, report, notes = fm.design_fm("fm bell")
    assert notes["voices"] == 4 and report.cpu < zd.CPU_WARN
    _, report, notes = fm.design_fm("fm bell", voices=8)
    assert notes["voices"] < 8 and report.cpu <= zd.CPU_WARN
    assert any("CPU" in line and f"built with {notes['voices']}" in line for line in notes["not_built"])


def test_an_index_past_a_12_db_connection_is_clamped_and_said():
    spec, notes = fm.fm_spec({"ratio": 2.0, "index": 6.0})
    assert notes["index_gain_db"] == pytest.approx(12.0, abs=0.01)
    assert any("index 6" in line and "+12 dB" in line for line in notes["not_built"])
    gains = [c[2] for c in spec["connections"] if len(c) == 3 and c[1].endswith(".fm_in")]
    assert gains and all(g == "12.00 dB" for g in gains)


@pytest.mark.parametrize("name", list(fm.FM_SOUNDS))
@pytest.mark.parametrize("free_running", [False, True])
def test_every_sound_measures_inside_its_own_check(name, free_running):
    patch, _, notes = fm.design_fm(name)
    audio, report = zt.render(patch, notes["play"], cc_snapshot=notes["cc_snapshot"], free_running=free_running,
                              clip=False)
    measured = fm.measure(audio, FS, notes["play"], notes["check"])
    assert fm.within(measured, notes["check"]) == []
    # the judge reads the same check its own way, every line of it (the snapshot's lines need audition)
    on_this_render = {k: v for k, v in notes["check"].items() if not k.startswith(zj.WITHOUT_SNAPSHOT)}
    assert zj.judge(zj.measure(audio, FS, notes["play"], check=on_this_render), on_this_render, defaults=False) == []
    if not free_running:
        assert report.over_full_scale == []            # a full chord in phase stays under full scale


# ------------------------------------------------------------------------ coded twin

def _coded_fm(s, index, note, hold, seconds, gain):
    """The same two-operator sound in plain numpy: straight attacks, decays and releases
    of 20 dB per their time, a sine modulator swinging the carrier's frequency by
    index x its own frequency."""
    t = np.arange(int(seconds * FS)) / FS * 1000.0

    def env(e):
        a, d, sus, r = max(e["attack_ms"], 1.33), e["decay_ms"], e["sustain"], e["release_ms"]
        held = np.where(t < a, t / a, sus + (1 - sus) * 10 ** (-(t - a) / d))
        at_off = np.interp(hold * 1000, t, held)
        return np.where(t < hold * 1000, held, at_off * 10 ** (-(t - hold * 1000) / r))
    f0 = _hz(note)
    ratio = s["ratio"] * 2 ** (s["mod_cents"] / 1200)
    mod = np.sin(2 * np.pi * f0 * ratio * t / 1000)
    phase = 2 * np.pi * np.cumsum(f0 * (1 + index * env(s["index_env"]) * mod)) / FS
    return gain * env(s["amp_env"]) * np.sin(phase)


def test_the_coded_twin_of_fm_bell_matches_the_render():
    _, s = fm._sound("fm bell")
    note, hold, seconds = 72, 1.0, 3.0
    x, _, notes = _render("fm bell", [(note, 100, 0.0, hold)], seconds=seconds, free_running=False)
    spec, _ = fm.fm_spec("fm bell")
    index_macro = next(m for m in spec["macros"] if m["name"] == "Index")
    knob = notes["cc_snapshot"][index_macro["cc"]] / 127
    index = 10 ** (notes["index_gain_db"] / 20) * knob * (1 - s["velocity_to_index"] + s["velocity_to_index"] * 100 / 127)
    # each of four voices at -12.04 dB, then the output's trim to the level target
    y = _coded_fm(s, index, note, hold, seconds, 10 ** ((-12.04 + notes["level"]["output_gain_db"]) / 20))
    assert notes["voices"] == 4

    frame = int(0.02 * FS)
    level = lambda a: np.array([20 * np.log10(np.sqrt(np.mean(a[i:i + frame] ** 2)) + 1e-12)     # noqa: E731
                                for i in range(0, len(a) - frame, frame)])
    lt, lc = level(x), level(y)
    live = lc > lc.max() - 50
    level_diff = np.abs(lt[live] - lc[live])
    cent = [(_centroid(_span(x, t - 0.025, t + 0.025), note), _centroid(_span(y, t - 0.025, t + 0.025), note))
            for t in (0.04, 0.2, 0.5, 0.9, 1.5, 2.5)]
    cent_diff = [abs(a - b) / b * 100 for a, b in cent]
    print(f"\ncoded twin vs twin, fm bell C5: level differs by {level_diff.mean():.2f} dB on average, "
          f"{level_diff.max():.2f} dB at most; centroid by {np.mean(cent_diff):.1f} % on average, "
          f"{max(cent_diff):.1f} % at most ({', '.join(f'{a:.2f}/{b:.2f}' for a, b in cent)})")
    assert level_diff.max() < 1.0
    assert max(cent_diff) < 5.0


# ------------------------------------------------------------ task 3.2: level and Index decay

@pytest.mark.parametrize("name", list(fm.FM_SOUNDS))
def test_the_first_note_of_play_peaks_at_the_target_and_the_chord_under_minus_3_dbfs(name):
    """Within 1 dB of zoia_judge.TARGET_PEAK_DBFS, or of the lower target the notes give and
    say: an n-note chord of sines peaks up to n times one note, so the target comes down to
    keep it under -3 dBFS."""
    patch, report, notes = fm.design_fm(name)
    target = notes["level"]["target_dbfs"]
    if target < zj.TARGET_PEAK_DBFS - 0.01:
        assert any(line.startswith("the level target") for line in notes["not_built"])
    audio, twin = zt.render(patch, notes["play"], cc_snapshot=notes["cc_snapshot"], clip=False)
    assert abs(zj.level_db(audio, FS, notes["play"]) - target) <= 1.0
    assert 20 * math.log10(float(np.abs(audio).max())) < zv.CHORD_CEILING_DBFS
    assert twin.over_full_scale == []


@pytest.mark.parametrize("name", list(fm.FM_SOUNDS))
def test_index_decay_lengthens_the_brightness_one_way(name):
    """Read by bright_ms, not the held note's centroid: at 1:1 the timbre the decay leaves
    depends on the phase it leaves the pair at ('metal bass' read 51, 44, 43, 66, 93 Hz), and
    a low index barely moves the centroid ('glass pad': 137 to 139 Hz)."""
    patch, report, notes = fm.design_fm(name)
    assert notes["macro_measures"]["Index decay"]["measure"] == "bright_ms"
    cc = next(m["cc"] for m in report.macros if m["name"] == "Index decay")
    first = notes["play"][0]
    hold = min(max(zj.SWEEP_HOLD_S, first[3]), zj.SWEEP_MAX_HOLD_S)
    row = {"note": first[0], "velocity": first[1], "start": 0.05, "length": hold}
    read = []
    for value in zj.SWEEP_CCS:
        audio, _ = zt.render(patch, [[first[0], first[1], 0.05, hold]], cc_snapshot={**notes["cc_snapshot"], cc: value},
                             seconds=hold + 0.5)
        ms = zj._bright_ms(audio, FS, row)
        read.append(math.inf if ms is None else ms)
    assert read[-1] > read[0] and all(b >= a for a, b in zip(read, read[1:])), read


def test_a_held_note_lasts_long_enough_for_the_index_envelope_to_rise_and_fall():
    s = fm.FM_SOUNDS["glass pad"]
    _, notes = fm.fm_spec("glass pad")
    env = s["index_env"]
    assert notes["play"][0][3] >= min((env["attack_ms"] + env["decay_ms"]) / 1000, fm.HOLD_MAX_S)
