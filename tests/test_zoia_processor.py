"""The processor (zoia_processor): the ZOIA as an effect for sounds made in code. These
tests play each chain's patch on the twin (zoia_twin) with a code-made hit in numpy (a
noise burst over a decaying tone, no sound file) and measure the output against the
input: silence stays silence, the tail ends when it says, nothing passes full scale,
the alien voice moves energy off the input's harmonics (more for a louder sound), the
tail blooms after the hit, the level stays within 6 dB, and each macro moves its own
measure one way.

The twin is not the pedal: the Env Follower's log scale, the Aliaser's amount, the
plate's sound and the Diffuser's size curve are its readings (notes["assumes"] lists
them), so these numbers say the design does what it means to on the twin."""

import math

import numpy as np
import pytest

from creaper import zoia
from creaper import zoia_design as zd
from creaper import zoia_judge as zj
from creaper import zoia_processor as zp
from creaper import zoia_twin as zt
from creaper import zoia_voice as zv

CHAINS = list(zp.PROCESSOR_SOUNDS)
SWEEP = (0, 32, 64, 96, 127)


def _render(sound, dry, changes=None, tail=None, seed=0, clip=True):
    patch, report, notes = zp.design_processor(sound)
    snap = {**notes["cc_snapshot"], **{_cc(report, k): v for k, v in (changes or {}).items()}}
    wet, twin = zt.render(patch, audio_in=dry, cc_snapshot=snap, tail=notes["tail_s"] if tail is None else tail,
                          seed=seed, clip=clip)
    return wet, twin, notes


def _cc(report, name):
    return next(m["cc"] for m in report.macros if m["name"] == name)


def _one_way(values, rising):
    """Each step goes the stated way, give or take 3 % of the whole move (the judge's
    tolerance), and the ends differ."""
    span = max(values) - min(values)
    tol = 0.03 * span
    steps = [b - a for a, b in zip(values, values[1:])]
    ok = all(s >= -tol for s in steps) if rising else all(s <= tol for s in steps)
    return ok and span > 0


# ------------------------------------------------------------------------------ the file


@pytest.mark.parametrize("sound", CHAINS)
def test_every_chain_is_a_32768_byte_file_that_round_trips_and_compiles_clean(sound):
    patch, report, notes = zp.design_processor(sound)
    data = zoia.build(patch)
    assert len(data) == zoia.PATCH_BYTES
    assert zoia.build(zoia.parse(data)) == data
    assert report.warnings == []
    assert notes["cpu_estimate_percent"] == round(report.cpu, 1) <= 25.0
    # no notes in: a processor is played by its Audio Input alone
    assert not any(m["type"] == "midi_notes_in" for m in zp.processor_spec(sound)[0]["modules"])


@pytest.mark.parametrize("sound", CHAINS)
def test_the_notes_keep_the_builder_contract(sound):
    spec, notes = zp.processor_spec(sound, "Test", midi_channel=3, first_cc=59)
    for key in ("kind", "cc_snapshot", "not_built", "assumes", "play", "check"):
        assert key in notes
    assert notes["kind"] == "processor" and notes["play"] == [] and notes["needs_audio"] is True
    assert notes["wet_only"] is True
    assert spec["name"] == "Test" and spec["midi_channel"] == 3
    ccs = [m["cc"] for m in spec["macros"]]
    assert ccs == sorted(ccs) and ccs[0] >= 59 and max(ccs) <= 119
    assert not set(ccs) & zv.SKIP_CCS
    assert set(notes["cc_snapshot"]) == set(ccs)
    assert all(0 <= v <= 127 for v in notes["cc_snapshot"].values())
    names = {m["name"] for m in spec["macros"]}
    assert {"Amount", "Size", "Darkness"} <= names <= {"Amount", "Pitch", "Size", "Darkness"}
    assert set(notes["macro_measures"]) == names
    lo, hi = notes["check"]["level_change_db"]
    assert lo == -6.0 and hi == 6.0
    assert notes["tail_s"] * 1000 > notes["check"]["tail_to_minus_60_db_ms"][1]
    # the same functions take a dict in the chain's fields
    as_dict = zp.processor_spec(dict(zp.PROCESSOR_SOUNDS[sound]), "Test", midi_channel=3, first_cc=59)
    assert as_dict[0]["modules"] == spec["modules"] and as_dict[1]["cc_snapshot"] == notes["cc_snapshot"]


def test_the_alien_voice_says_it_left_the_pitch_shifter_out_and_why():
    notes = zp.processor_spec("alien voice")[1]
    assert any("Pitch Shifter" in line and "15 %" in line for line in notes["not_built"])
    assert {m["name"] for m in zp.processor_spec("alien voice")[0]["macros"]} == {"Amount", "Pitch", "Size", "Darkness"}
    assert not any(m["type"] == "pitch_shifter" for m in zp.processor_spec("alien voice")[0]["modules"])


def test_a_sound_outside_the_table_or_its_chain_fields_is_refused_with_the_reason():
    with pytest.raises(zd.DesignError, match="no processor sound"):
        zp.processor_spec("shimmer")
    with pytest.raises(zd.DesignError, match="names its chain"):
        zp.processor_spec({"amount": 0.5})
    with pytest.raises(zd.DesignError, match="not fields of the tail chain"):
        zp.processor_spec({"chain": "tail", "ring_hz": 300})
    with pytest.raises(zd.DesignError, match="amount"):
        zp.processor_spec({"chain": "smear", "amount": 1.5})
    with pytest.raises(zd.DesignError, match="decay_s"):
        zp.processor_spec({"chain": "tail", "decay_s": 30})
    # a custom dict fills in what it leaves out from the chain's preset
    spec, notes = zp.processor_spec({"chain": "smear", "size_ms": 250})
    assert notes["sound"] == "custom" and notes["chain"] == "smear"


# ---------------------------------------------------------------- silence, tails, levels


@pytest.mark.parametrize("sound", CHAINS)
def test_silence_in_gives_silence_out(sound):
    wet, twin, _ = _render(sound, np.zeros(zp.FS), tail=1.0)
    assert np.abs(wet).max() < 1e-6
    assert twin.over_full_scale == []


@pytest.mark.parametrize("sound", CHAINS)
def test_the_output_falls_60_db_within_the_stated_time_after_the_input_ends(sound):
    dry = zp.make_test_input()
    wet, _, notes = _render(sound, dry)
    m = zp.measure(dry, wet, f0=zp.TEST_F0)
    lo, hi = notes["check"]["tail_to_minus_60_db_ms"]
    assert m["tail_to_minus_60_db_ms"] is not None and lo <= m["tail_to_minus_60_db_ms"] <= hi
    # and the output is silent before the input starts
    assert m["silence_before_dbfs"] <= -90


@pytest.mark.parametrize("sound", CHAINS)
def test_a_full_scale_input_leaves_every_module_under_full_scale(sound):
    wet, twin, _ = _render(sound, zp.make_test_input(0.0), clip=False)
    assert twin.over_full_scale == []
    assert twin.clipped_samples == 0


@pytest.mark.parametrize("sound", CHAINS)
def test_the_output_level_is_within_6_db_of_the_inputs(sound):
    dry = zp.make_test_input()
    wet, _, _ = _render(sound, dry)
    m = zp.measure(dry, wet, f0=zp.TEST_F0)
    assert -6.0 <= m["level_change_db"] <= 6.0


@pytest.mark.parametrize("sound", CHAINS)
def test_the_judge_reads_the_check_and_passes_the_designed_sound(sound):
    dry = zp.make_test_input()
    wet, _, notes = _render(sound, dry)
    lines = zj.judge(zp.measure(dry, wet, f0=zp.TEST_F0), notes["check"])
    assert lines == []
    # a miss is a line by the check's name
    m = zp.measure(dry, wet * 0.01, f0=zp.TEST_F0)
    assert any(line.startswith("level_change_db") for line in zj.judge(m, notes["check"]))


# ----------------------------------------------------------------------- what each does


def test_the_alien_voice_moves_energy_off_the_inputs_harmonics_and_more_for_a_louder_input():
    loud_dry, quiet_dry = zp.make_test_input(-6.0), zp.make_test_input(-46.0)
    loud = zp.measure(loud_dry, _render("alien voice", loud_dry)[0], f0=zp.TEST_F0)
    quiet = zp.measure(quiet_dry, _render("alien voice", quiet_dry)[0], f0=zp.TEST_F0)
    # the input's own noise burst is about -7.5 dB off the harmonics, so 7.5 dB is the most a rise can be
    assert loud["off_harmonic_rise_db"] > 5.0
    assert loud["off_harmonic_db"] > -1.0
    assert loud["off_harmonic_db"] > quiet["off_harmonic_db"] + 10.0
    # the follower sets the ring: hundreds of Hz for a loud hit, a slow flutter for a quiet one
    assert zp.ring_hz_at(-6.0) > 200 and zp.ring_hz_at(-46.0) < 5
    assert zp.ring_hz_at(0.0) == pytest.approx(zp.PROCESSOR_SOUNDS["alien voice"]["ring_hz"])
    assert zp.ring_hz_at(-6.0, "tail") is None


def test_the_tails_wet_energy_peaks_well_after_the_inputs():
    dry = zp.make_test_input()
    wet, _, _ = _render("tail", dry)
    m = zp.measure(dry, wet)
    assert m["wet_peak_delay_ms"] > 80.0
    # and the duck is what holds it back: with Amount at 0 the tail's energy sits earlier
    undocked = zp.measure(dry, _render("tail", dry, {"Amount": 0})[0])
    assert m["energy_centre_delay_ms"] > undocked["energy_centre_delay_ms"] + 50.0


def test_the_smear_spreads_the_hit_later_in_time_and_darker():
    dry = zp.make_test_input()
    m = zp.measure(dry, _render("smear", dry)[0])
    assert m["energy_centre_delay_ms"] > 20.0
    assert m["centroid_hz"] < m["input_centroid_hz"]


@pytest.mark.parametrize("sound", CHAINS)
def test_each_macro_moves_its_measure_one_way(sound):
    patch, report, notes = zp.design_processor(sound)
    for name, how in notes["macro_measures"].items():
        dry = zp.make_test_input(tone=False) if "tone=False" in how.get("input", "") else zp.make_test_input()
        values = []
        for value in SWEEP:
            wet, _, _ = _render(sound, dry, {name: value}, tail=notes["tail_s"] + 6.0)
            v = zp.measure(dry, wet, f0=zp.TEST_F0)[how["measure"]]
            assert v is not None, f"{name} at CC {value}: {how['measure']} unread"
            values.append(v)
        assert _one_way(values, how["as_cc_rises"] == "up"), f"{name}: {how['measure']} {values}"


@pytest.mark.parametrize("sound", CHAINS)
def test_the_macros_at_their_ends_put_nothing_over_full_scale(sound):
    patch, report, notes = zp.design_processor(sound)
    dry = zp.make_test_input(0.0)
    for top in (0, 127):
        changes = {m["name"]: top for m in report.macros}
        _, twin, _ = _render(sound, dry, changes, clip=False, tail=notes["tail_s"] + 6.0)
        assert twin.over_full_scale == [], (top, twin.over_full_scale)


# ----------------------------------------------------------------------------- measuring


def test_comb_ms_reads_the_alien_voices_designed_comb_on_a_noise_input():
    dry = zp.make_test_input(tone=False)
    for size in (4.0, 9.0, 20.0):
        wet = _render({"chain": "alien voice", "size_ms": size}, dry)[0]
        assert zp.measure(dry, wet)["comb_ms"] == pytest.approx(size, rel=0.05)


def test_measure_reads_a_plain_gain_and_delay_as_what_they_are():
    dry = zp.make_test_input()
    lag = int(0.1 * zp.FS)
    wet = np.concatenate([np.zeros(lag), dry * 0.5])[:, None].repeat(2, axis=1)
    m = zp.measure(dry, wet, f0=zp.TEST_F0)
    assert m["level_change_db"] == pytest.approx(20 * math.log10(0.5), abs=0.01)
    assert m["energy_centre_delay_ms"] == pytest.approx(100.0, abs=0.5)
    assert m["wet_peak_delay_ms"] == pytest.approx(100.0, abs=10.0)
    assert m["spectral_change_db"] < 0.1
    assert abs(m["off_harmonic_rise_db"]) < 0.5
    assert m["take_peak_dbfs"] == pytest.approx(zp.TEST_PEAK_DB - 6.02, abs=0.05)
