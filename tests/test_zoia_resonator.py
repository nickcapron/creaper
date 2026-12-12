"""The resonator bank (zoia_resonator): noise and a sine strike a bank of SV band-pass
filters. These tests play its patches on the twin (zoia_twin) and measure what a print
should show: modes where the design puts them, ring times of 2.2 x Q / f, hits that
differ where they should and nowhere else, levels in range, and the CPU budget.

The twin is not the pedal: every level here rests on its band-pass having gain Q at the
centre (probe task 2.4 settles it). A coded twin, decaying sines at the design's modes,
is checked against a render of 'bar' at the end."""

import math

import numpy as np
import pytest
from scipy.signal import hilbert

from creaper import zoia
from creaper import zoia_design as zd
from creaper import zoia_judge as zj
from creaper import zoia_resonator as zr
from creaper import zoia_twin as zt
from creaper import zoia_voice as zv

FS = zt.FS
SOUNDS = list(zr.RESONATOR_SOUNDS)


def _hz(note):
    return 440.0 * 2 ** ((note - 69) / 12)


def _peak_hz(x, want, width=0.03):
    """The strongest partial within width of want (a Hann window and a parabola through
    the peak), and whether it sat on the window's edge (no peak found)."""
    n = 1 << 19
    s = np.abs(np.fft.rfft(x * np.hanning(len(x)), n))
    lo, hi = int(want * (1 - width) * n / FS), int(want * (1 + width) * n / FS) + 1
    i = lo + int(s[lo:hi].argmax())
    ls = np.log(s[i - 1:i + 2] + 1e-20)
    shift = 0.5 * (ls[0] - ls[2]) / (ls[0] - 2 * ls[1] + ls[2])
    return (i + shift) * FS / n, i in (lo, hi - 1)


def _ring_seconds(x, hz, q=1000.0):
    """Time to fall 60 dB for the partial at hz: the signal through a narrow band around
    it (a Gaussian in frequency, 1 % wide or twice the mode's own width f / Q, so the band
    doesn't slow the decay), its envelope, a straight line through the dB from 6 to 40 dB
    under the peak."""
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / FS)
    band = np.exp(-0.5 * ((f - hz) / max(0.01 * hz, 2.0 * hz / q, 3.0)) ** 2)
    env = np.abs(hilbert(np.fft.irfft(spec * band, len(x))))
    db = 20 * np.log10(env + 1e-20)
    top = int(db.argmax())
    after = np.arange(len(db)) > top
    a = int(np.where((db < db[top] - 6) & after)[0][0])
    tail = np.where((db < db[top] - 40) & (np.arange(len(db)) > a))[0]
    b = int(tail[0]) if len(tail) else len(db)
    t = np.arange(a, b) / FS
    slope = np.polyfit(t, db[a:b], 1)[0]
    return -60.0 / slope


def _cc(report, name):
    return next(m["cc"] for m in report.macros if m["name"] == name)


def _held(sound, note, seconds=4.0, snapshot_changes=None, seed=0):
    patch, report, notes = zr.design_resonator(sound)
    names = {m["name"] for m in report.macros}
    if (snapshot_changes or {}).get("Variation") == 0 and "Variation" not in names:
        # a tuned sound has no Variation macro (its variation is fixed at the design): no variation
        # is the same sound designed without it
        patch, report, notes = zr.design_resonator({**zr.RESONATOR_SOUNDS[sound], "vary": 0.0})
    snap = {**notes["cc_snapshot"], **{_cc(report, k): v for k, v in (snapshot_changes or {}).items() if k in names}}
    audio, twin = zt.render(patch, [(note, 100, 0.0, seconds)], cc_snapshot=snap, seconds=seconds, seed=seed)
    return audio[:, 0], twin, notes


# ------------------------------------------------------------------------------ the file


@pytest.mark.parametrize("sound", SOUNDS)
def test_every_sound_is_a_32768_byte_file_that_round_trips_and_compiles_clean(sound):
    patch, report, notes = zr.design_resonator(sound)
    data = zoia.build(patch)
    assert len(data) == zoia.PATCH_BYTES
    assert zoia.build(zoia.parse(data)) == data
    assert report.warnings == []
    assert 4 <= len(notes["modes"]) <= 12


@pytest.mark.parametrize("sound", SOUNDS)
def test_the_notes_keep_the_builder_contract(sound):
    spec, notes = zr.resonator_spec(sound, "Test", midi_channel=3, first_cc=59)
    for key in ("kind", "cc_snapshot", "not_built", "assumes", "play", "check"):
        assert key in notes
    assert notes["kind"] == "resonator"
    assert spec["name"] == "Test" and spec["midi_channel"] == 3
    ccs = [m["cc"] for m in spec["macros"]]
    assert ccs == sorted(ccs) and ccs[0] >= 59 and max(ccs) <= 119
    assert not set(ccs) & zv.SKIP_CCS                           # 60-64 skipped from 59
    assert set(notes["cc_snapshot"]) == set(ccs)
    assert all(0 <= v <= 127 for v in notes["cc_snapshot"].values())
    assert {m["name"] for m in spec["macros"]} >= {"Damping", "Hardness", "Brightness"}
    for note, velocity, start, length in notes["play"]:
        assert 0 <= note <= 127 and 1 <= velocity <= 127 and start >= 0 and length > 0
    lo, hi = notes["check"]["peak_dbfs" if notes["check"]["peak_dbfs_of"] == "each hit" else "median_peak_dbfs"]
    assert lo < hi
    assert any("inharmonicity" in line for line in notes["not_built"])
    assert any("probe task 2.4" in line.lower() and "every level" in line for line in notes["assumes"])
    # the same functions take a dict in the table's fields
    patch, report, dict_notes = zr.design_resonator(dict(zr.RESONATOR_SOUNDS[sound]), "Dict")
    assert dict_notes["modes"] == zr.design_resonator(sound)[2]["modes"]


def test_a_sound_outside_the_table_or_its_fields_is_refused_with_the_reason():
    with pytest.raises(zd.DesignError, match="no resonator sound"):
        zr.resonator_spec("cowbell")
    with pytest.raises(zd.DesignError, match="not resonator fields"):
        zr.resonator_spec({"ratios": [1, 2, 3, 4], "inharmonicity": 0.3})
    with pytest.raises(zd.DesignError, match="4-12"):
        zr.resonator_spec({"ratios": [1, 2, 3]})
    with pytest.raises(zd.DesignError, match="start at 1"):
        zr.resonator_spec({"ratios": [0.5, 1, 2, 3]})
    with pytest.raises(zd.DesignError, match="fundamental"):
        zr.resonator_spec({"tuned": True, "moved": [0, 2]})
    # a custom dict fills in what it leaves out
    spec, notes = zr.resonator_spec({"ratios": [1, 1.5, 2.2, 3.1, 4.4], "q": 120, "tuned": False, "tone": 0})
    assert len(notes["modes"]) == 5 and notes["modes"][1]["level"] == pytest.approx(0.5)


def test_twelve_modes_mono_are_under_20_percent_cpu():
    patch, report, notes = zr.design_resonator("struck metal")
    assert len(notes["modes"]) == 12 and notes["voices"] == 1
    assert report.cpu < 20.0
    assert notes["cpu_estimate_percent"] == round(report.cpu, 1)


# ------------------------------------------------------------------------ pitch and ring


@pytest.mark.parametrize("sound", SOUNDS)
def test_each_modes_peak_is_within_3_percent_of_its_design_at_two_notes(sound):
    notes = zr.design_resonator(sound)[2]
    for note in (notes["play"][0][0], notes["play"][2][0]):
        x, twin, _ = _held(sound, note, seconds=1.6, snapshot_changes={"Variation": 0})
        for mode in notes["modes"]:
            want = _hz(note) * mode["ratio"]
            got, on_edge = _peak_hz(x[int(0.02 * FS):], want)
            assert not on_edge, f"{sound} mode {mode['mode']} at note {note}: no peak near {want:.1f} Hz"
            assert abs(got / want - 1) < 0.03, f"{sound} mode {mode['mode']}: {got:.1f} Hz for {want:.1f}"


@pytest.mark.parametrize("sound", ["bar", "kalimba", "clank"])
def test_each_modes_ring_time_is_within_25_percent_of_2_2_q_over_f(sound):
    notes = zr.design_resonator(sound)[2]
    note = notes["play"][0][0]
    x, twin, _ = _held(sound, note, snapshot_changes={"Variation": 0})
    for mode in notes["modes"]:
        hz = _hz(note) * mode["ratio"]
        want = 2.2 * mode["q"] / hz
        got = _ring_seconds(x, hz, mode["q"])
        assert abs(got / want - 1) < 0.25, f"{sound} mode {mode['mode']}: rings {got:.3f} s, the formula {want:.3f} s"


def test_ring_seconds_is_the_formula():
    assert zr.ring_seconds(300, 1000) == pytest.approx(2.2 * 300 / 1000, rel=0.01)


@pytest.mark.parametrize("sound", ["bar", "kalimba"])
def test_two_hits_differ_by_5_to_10_percent_in_the_moved_modes_and_under_5_cents_in_the_fundamental(sound):
    patch, report, notes = zr.design_resonator(sound)
    note = notes["play"][0][0]
    hits = [(note, 100, i * 1.2, 1.0) for i in range(6)]
    audio, _ = zt.render(patch, hits, cc_snapshot=notes["cc_snapshot"])
    moved = {i for i in range(len(notes["modes"])) if f"vmul{i}" in {m["id"] for m in report.modules}}
    assert 2 <= len(moved) <= 3
    for mode in notes["modes"]:
        want = _hz(note) * mode["ratio"]
        width = 0.12 if mode["mode"] in moved else 0.03
        got = [_peak_hz(audio[int((h * 1.2 + 0.02) * FS):int((h * 1.2 + 1.0) * FS), 0], want, width)[0]
               for h in range(6)]
        apart = max(abs(a / b - 1) for a in got for b in got)
        if mode["mode"] in moved:
            assert 0.05 <= apart <= 0.10, f"mode {mode['mode']}: hits {apart * 100:.1f} % apart"
        else:
            cents = 1200 * math.log2(max(got) / min(got))
            assert cents < 5, f"mode {mode['mode']} moved {cents:.2f} cents"


def test_damping_shortens_the_ring_one_way():
    note = 72
    hz = _hz(note)
    rings = []
    for value in (0, 40, 80, 127):
        x, _, _ = _held("bar", note, seconds=4.0, snapshot_changes={"Damping": value, "Variation": 0})
        rings.append(_ring_seconds(x, hz))
    assert all(a > b for a, b in zip(rings, rings[1:])), rings
    assert rings[0] / rings[-1] > 10           # Q doubled at one end, a tenth at the other


def test_hardness_and_brightness_brighten_one_way():
    """The top mode against the fundamental, in the output's spectrum."""
    notes = zr.design_resonator("bar")[2]
    f0, top = _hz(72), _hz(72) * notes["modes"][-1]["ratio"]

    def tilt(x):
        s = np.abs(np.fft.rfft(x[int(0.02 * FS):] * np.hanning(len(x) - int(0.02 * FS))))
        f = np.fft.rfftfreq(len(x) - int(0.02 * FS), 1 / FS)
        near = lambda hz: s[np.abs(f - hz) < 0.01 * hz].max()      # noqa: E731
        return 20 * math.log10(near(top) / near(f0))
    for macro in ("Hardness", "Brightness"):
        t = [tilt(_held("bar", 72, seconds=0.5, snapshot_changes={macro: v, "Variation": 0})[0]) for v in (0, 64, 127)]
        assert t[0] < t[1] < t[2], (macro, t)


# ---------------------------------------------------------------------------- levels


@pytest.mark.parametrize("sound", SOUNDS)
def test_one_hit_of_play_peaks_between_minus_14_and_minus_6_dbfs_with_nothing_over_full_scale(sound):
    patch, report, notes = zr.design_resonator(sound)
    tuned = notes["check"]["peak_dbfs_of"] == "each hit"
    lo, hi = notes["check"]["peak_dbfs" if tuned else "median_peak_dbfs"]
    peaks = []
    for seed in range(4 if tuned else 8):
        audio, twin = zt.render(patch, notes["play"], cc_snapshot=notes["cc_snapshot"], seed=seed)
        assert twin.over_full_scale == [] and twin.clipped_samples == 0
        for note, _, start, length in notes["play"]:
            peaks.append(20 * math.log10(np.abs(audio[int(start * FS):int((start + length) * FS), 0]).max()))
    if tuned:
        assert all(lo <= p <= hi for p in peaks), peaks
    else:
        assert lo <= float(np.median(peaks)) <= hi, peaks
        assert max(peaks) < -1.0


@pytest.mark.parametrize("sound, seeds", [("kalimba", (0, 1, 2)), ("bar", (0, 1, 2)), ("struck metal", (0,)), ("clank", (0,))])
def test_the_judge_reads_every_line_of_the_check_and_a_render_of_play_meets_it(sound, seeds):
    """In zoia_judge's names, so zoia_patch's preview judges all of it. A noise-struck mode
    can sit under its neighbour's skirt in one hit, so the untuned sounds are held at one
    seed: the tuned ones, whose fundamental the sine strikes the same each time, at three."""
    patch, report, notes = zr.design_resonator(sound)
    for seed in seeds:
        audio, twin = zt.render(patch, notes["play"], cc_snapshot=notes["cc_snapshot"], seed=seed, clip=False)
        measured = {**zj.measure(audio, FS, notes["play"], check=notes["check"]), "over_full_scale": twin.over_full_scale}
        assert zj.judge(measured, notes["check"]) == [], (sound, seed)


def test_the_macros_at_their_ends_put_nothing_over_full_scale():
    patch, report, notes = zr.design_resonator("bar")
    loud = {**notes["cc_snapshot"], **{_cc(report, n): 127 for n in ("Hardness", "Brightness")},
            _cc(report, "Damping"): 0}
    audio, twin = zt.render(patch, notes["play"], cc_snapshot=loud)
    assert twin.over_full_scale == []


@pytest.mark.parametrize("sound", SOUNDS)
def test_modes_past_20_khz_are_a_not_built_line_with_the_top_safe_note(sound):
    notes = zr.design_resonator(sound)[2]
    top = notes["top_note"]
    ratio = max(m["ratio"] for m in notes["modes"])
    vary = zr.RESONATOR_SOUNDS[sound]["vary"]
    assert _hz(top) * ratio * (1 + 2 * vary) <= 20000 < _hz(top + 1) * ratio * (1 + 2 * vary)
    assert any("play up to" in line and f"({top})" in line for line in notes["not_built"])
    assert all(n[0] <= top for n in notes["play"])


# -------------------------------------------------------------------- the coded twin


def _coded_bar(notes, note, seconds=4.0):
    """'bar' written as code: one decaying sine per mode at the design's frequency, falling
    60 dB in 2.2 x Q / f, at the design's level. What the patch should sound like if the
    translation worked."""
    t = np.arange(int(seconds * FS)) / FS
    x = np.zeros_like(t)
    rng = np.random.default_rng(1)
    for mode in notes["modes"]:
        hz = _hz(note) * mode["ratio"]
        x += mode["level"] * np.exp(-math.pi * hz * t / mode["q"]) * np.sin(2 * math.pi * hz * t + rng.random() * 6.28)
    return x


def test_the_coded_twin_and_the_render_of_bar_agree_on_mode_frequencies_and_ring_times():
    notes = zr.design_resonator("bar")[2]
    note = notes["play"][0][0]
    coded = _coded_bar(notes, note)
    x, _, _ = _held("bar", note, snapshot_changes={"Variation": 0})
    rows = []
    for mode in notes["modes"]:
        hz = _hz(note) * mode["ratio"]
        f_code, f_twin = _peak_hz(coded, hz)[0], _peak_hz(x[int(0.02 * FS):], hz)[0]
        r_code, r_twin = _ring_seconds(coded, hz, mode["q"]), _ring_seconds(x, hz, mode["q"])
        rows.append((mode["mode"], hz, f_code, f_twin, r_code, r_twin))
        assert abs(f_twin / f_code - 1) < 0.03
        assert abs(r_twin / r_code - 1) < 0.25
    print("\nmode  design Hz  coded Hz   twin Hz   coded ring s  twin ring s")
    for m, hz, fc, ft, rc, rt in rows:
        print(f"{m:>4}  {hz:9.2f}  {fc:8.2f}  {ft:8.2f}  {rc:12.3f}  {rt:11.3f}")


# ------------------------------------------------------------ task 3.2: macros and level

def test_a_tuned_sound_keeps_its_variation_with_no_macro_and_says_why():
    """Its moved modes ring 55-110 dB under the fundamental: the macro moved nothing audible."""
    for sound in ("kalimba", "bar"):
        patch, report, notes = zr.design_resonator(sound)
        assert "Variation" not in {m["name"] for m in report.macros}
        assert any(line.startswith("Variation as a macro") for line in notes["not_built"])
        assert any(m["id"].startswith("vmul") for m in report.modules)


def test_an_untuned_sound_keeps_its_variation_macro():
    _, report, _ = zr.design_resonator("clank")
    assert "Variation" in {m["name"] for m in report.macros}


@pytest.mark.parametrize("sound", SOUNDS)
def test_hardness_brightens_one_way_from_the_bottom_of_its_range_to_the_top(sound):
    """The judge's reading of a struck note (overtones_db over its first STRIKE_S). Its top
    half was dead on every preset and dipped at the top on 'struck metal'."""
    patch, report, notes = zr.design_resonator(sound)
    cc = _cc(report, "Hardness")
    first = notes["play"][0]
    row = {"note": first[0], "velocity": 100, "start": 0.05, "length": min(max(1.0, first[3]), 3.0)}
    read = []
    for value in zj.SWEEP_CCS:
        audio, _ = zt.render(patch, [[first[0], 100, 0.05, row["length"]]], cc_snapshot={**notes["cc_snapshot"], cc: value},
                             seconds=row["length"] + 0.5)
        read.append(zj._held(audio, FS, row)["overtones_db"])
    span = read[-1] - read[0]
    assert span > 6.0, read
    assert all(b >= a - 0.03 * span for a, b in zip(read, read[1:])), read


@pytest.mark.parametrize("sound", SOUNDS)
def test_the_first_hit_of_play_peaks_at_the_target_with_nothing_over_full_scale(sound):
    patch, report, notes = zr.design_resonator(sound)
    audio, twin = zt.render(patch, notes["play"], cc_snapshot=notes["cc_snapshot"], clip=False)
    assert abs(zj.level_db(audio, FS, notes["play"]) - zj.TARGET_PEAK_DBFS) <= 1.0
    assert twin.over_full_scale == []
    assert any(line.startswith("the level") and "twin" in line for line in notes["assumes"])
