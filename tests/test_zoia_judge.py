"""The judge: made signals with known answers pin each measure (a sine 7 cents sharp, a
30 ms attack, a 400 ms decay to -20 dB, a click at note-off, a stereo pair with a known
correlation, a level that drifts), and two library voices auditioned on the twin show the
whole chain: in tune, the snapshot proof, a macro sweep, judge lines and compare."""

import math

import numpy as np
import pytest
from scipy import signal

from creaper import sound_design
from creaper import zoia_judge as zj
from creaper import zoia_voice

FS = 48000
RNG = np.random.default_rng(7)


def _tone(hz, seconds, amp=0.5, phase=0.0):
    t = np.arange(int(round(seconds * FS))) / FS
    return amp * np.sin(2 * np.pi * hz * t + phase)


def _fade(x, ms=2.0):
    n = int(ms / 1000 * FS)
    ramp = np.minimum(1.0, np.arange(len(x)) / max(n, 1))
    return x * ramp * ramp[::-1]


def _place(x, start, total):
    out = np.zeros(int(round(total * FS)))
    a = int(round(start * FS))
    out[a:a + len(x)] = x
    return out


def _note(measured, i=0):
    return measured["notes"][i]


# ------------------------------------------------------------------------- measure

def test_a_sine_7_cents_sharp_reads_7_cents_sharp_at_low_middle_and_high_notes():
    for note in (36, 60, 84):
        hz = zj.note_hz(note) * 2 ** (7 / 1200)
        m = zj.measure(_place(_fade(_tone(hz, 0.4)), 0.1, 0.7), FS, [[note, 100, 0.1, 0.4]])
        assert _note(m)["cents_off"] == pytest.approx(7.0, abs=0.3), note


def test_a_note_name_in_the_phrase_is_read_as_its_midi_number():
    m = zj.measure(_place(_fade(_tone(261.63, 0.3)), 0.0, 0.5), FS, [["C4", 100, 0.0, 0.3]])
    assert _note(m)["note"] == 60 and abs(_note(m)["cents_off"]) < 0.5


def test_a_note_too_short_for_its_pitch_gives_no_cents_rather_than_a_wrong_number():
    m = zj.measure(_place(_fade(_tone(zj.note_hz(36), 0.03)), 0.1, 0.4), FS, [[36, 100, 0.1, 0.03]])
    assert _note(m)["cents_off"] is None


def test_a_30_ms_attack_reads_30_ms():
    x = _tone(440, 0.6)
    n = int(0.03 * FS)
    x[:n] *= np.arange(n) / n
    m = zj.measure(_place(x, 0.1, 1.0), FS, [[69, 100, 0.1, 0.6]])
    assert _note(m)["attack_ms"] == pytest.approx(30, abs=2)


def test_an_echo_after_the_attack_does_not_lengthen_the_attack():
    x = _fade(_tone(440, 0.6), 1.0)
    x[int(0.25 * FS):] += 0.3 * x[:len(x) - int(0.25 * FS)]       # a louder sum once the echo arrives
    m = zj.measure(_place(x, 0.1, 1.0), FS, [[69, 100, 0.1, 0.6]])
    assert _note(m)["attack_ms"] < 5


def test_a_decay_of_400_ms_to_minus_20_db_reads_400_ms():
    t = np.arange(int(1.5 * FS)) / FS
    x = 0.5 * np.sin(2 * np.pi * 220 * t) * 10 ** (-t / 0.4)      # -20 dB at 0.4 s
    m = zj.measure(_place(x, 0.1, 2.0), FS, [[57, 100, 0.1, 1.5]])
    assert _note(m)["decay_to_minus_20_db_ms"] == pytest.approx(400, abs=15)


def test_the_tail_after_note_off_is_the_time_to_fall_20_db():
    x = _fade(_tone(220, 0.8), 2.0)
    t = np.arange(len(x) - int(0.5 * FS)) / FS
    x[int(0.5 * FS):] *= 10 ** (-t / 0.15)                            # released at 0.5 s: -20 dB at 150 ms
    m = zj.measure(_place(x, 0.1, 1.2), FS, [[57, 100, 0.1, 0.5]])
    assert _note(m)["tail_ms"] == pytest.approx(150, abs=12)


def _held_sine_cut_at_its_peak(seconds=0.5, hz=220.0):
    n = int(seconds * FS)
    phase = math.pi / 2 - 2 * math.pi * hz * (n - 1) / FS             # the last sample is the top of a cycle
    return _tone(hz, seconds, phase=phase) * np.minimum(1.0, np.arange(n) / (0.005 * FS))     # a 5 ms fade in


def test_a_sine_cut_at_its_peak_is_a_click_at_note_off():
    m = zj.measure(_place(_held_sine_cut_at_its_peak(), 0.1, 1.0), FS, [[57, 100, 0.1, 0.5]])
    assert m["click_count"] == 1
    assert m["clicks"][0]["event"] == "note off" and m["clicks"][0]["at_s"] == pytest.approx(0.6)
    assert any("click_count" in line for line in zj.judge(m, {}))


def test_a_10_ms_release_and_a_5_ms_attack_are_no_clicks():
    x = _held_sine_cut_at_its_peak()
    rel = int(0.01 * FS)
    x[-rel:] *= np.linspace(1, 0, rel)
    m = zj.measure(_place(x, 0.1, 1.0), FS, [[57, 100, 0.1, 0.5]])
    assert m["click_count"] == 0


def test_a_sine_switched_on_at_its_peak_is_a_click_at_note_on():
    x = _tone(220, 0.5, phase=math.pi / 2)
    x[-int(0.01 * FS):] *= np.linspace(1, 0, int(0.01 * FS))
    m = zj.measure(_place(x, 0.1, 1.0), FS, [[57, 100, 0.1, 0.5]])
    assert [c["event"] for c in m["clicks"]] == ["note on"]


def test_silence_hum_and_dc_before_the_first_note_are_measured():
    quiet = _place(_fade(_tone(220, 0.3)), 0.5, 1.0)
    m = zj.measure(quiet, FS, [[57, 100, 0.5, 0.3]])
    assert m["silence_before_dbfs"] == -120.0 and m["hum_dbfs"] == -120.0
    hummed = quiet + _tone(60, 1.0, amp=0.001) + 0.01                    # -60 dBFS hum, -40 dBFS offset
    m = zj.measure(hummed, FS, [[57, 100, 0.5, 0.3]])
    assert m["hum_dbfs"] == pytest.approx(-60, abs=1)
    assert m["dc_dbfs"] == pytest.approx(-40, abs=0.5)
    lines = zj.judge(m, {})
    assert any(line.startswith("hum_dbfs") for line in lines) and any(line.startswith("silence_before") for line in lines)


def test_an_aliased_saw_at_c7_has_energy_off_the_harmonics_and_a_band_limited_one_does_not():
    f0 = zj.note_hz(96)
    t = np.arange(int(0.5 * FS)) / FS
    clean = 0.3 * sum(np.sin(2 * np.pi * k * f0 * t) / k for k in range(1, int(20000 / f0) + 1))
    naive = 0.3 * (2 * ((f0 * t) % 1) - 1)
    play = [[96, 100, 0.1, 0.5]]
    assert zj.measure(_place(clean, 0.1, 0.8), FS, play)["off_harmonic_db"] < -60
    assert zj.measure(_place(naive, 0.1, 0.8), FS, play)["off_harmonic_db"] > -30


def test_level_db_is_the_peak_of_the_first_note_and_the_target_is_minus_12():
    x = _place(_fade(_tone(220, 0.3, amp=0.25)), 0.0, 1.0) + _place(_fade(_tone(440, 0.3, amp=0.9)), 0.5, 1.0)
    play = [[57, 100, 0.0, 0.3], [69, 100, 0.5, 0.3]]
    assert zj.level_db(x, FS, play) == pytest.approx(20 * math.log10(0.25), abs=0.05)
    assert zj.level_db(x, FS) == pytest.approx(20 * math.log10(0.9), abs=0.05)
    assert zj.TARGET_PEAK_DBFS == -12.0


# --------------------------------------------------------------------------- judge

def test_parse_range_reads_the_forms_checks_are_written_in():
    assert zj.parse_range("under 15") == (None, 15.0)
    assert zj.parse_range("above -12") == (-12.0, None)
    assert zj.parse_range("within 5") == (-5.0, 5.0)
    assert zj.parse_range("250-900 (darker for dub)") == (250.0, 900.0)
    assert zj.parse_range("-14 to -6") == (-14.0, -6.0)
    assert zj.parse_range([-14, -6]) == (-14.0, -6.0)
    assert zj.parse_range({"max": 3}) == (None, 3.0)
    assert zj.parse_range("none") == (0.0, 0.0)
    assert zj.parse_range("falls within each note") is None


def test_judge_names_a_miss_with_its_number_and_range_and_passes_a_hit():
    m = zj.measure(_place(_fade(_tone(zj.note_hz(69) * 2 ** (7 / 1200), 0.4)), 0.1, 0.7), FS, [[69, 100, 0.1, 0.4]])
    assert zj.judge(m, {"cents_off": "within 10", "peak_dbfs": [-14, -3]}) == []
    lines = zj.judge(m, {"cents_off": "within 5"})
    assert len(lines) == 1
    assert lines[0].startswith("cents_off is 7") and "A4" in lines[0] and "within 5" in lines[0]


def test_judge_reads_seconds_names_note_scopes_and_skips_descriptions():
    play = [[57, 100, 0.0, 0.3], [69, 100, 0.4, 0.3]]
    x = _place(_fade(_tone(220, 0.3)), 0.0, 1.0) + _place(_fade(_tone(440 * 2 ** (20 / 1200), 0.3)), 0.4, 1.0)
    m = zj.measure(x, FS, play)
    assert zj.judge(m, {"cents_off@A3": "within 2", "pitch_over_time": "steady"}) == []
    assert len(zj.judge(m, {"cents_off@A4": "within 2"})) == 1
    assert len(zj.judge(m, {"attack_s": "under 0.01"})) == 0


def test_a_check_on_a_name_the_judge_does_not_measure_is_said_not_passed():
    m = zj.measure(_place(_fade(_tone(440, 0.3)), 0.1, 0.6), FS, [[69, 100, 0.1, 0.3]])
    lines = zj.judge(m, {"brightness_index": "under 3"})
    assert len(lines) == 1 and "not judged" in lines[0]


# ------------------------------------------------------------------------- compare

def test_compare_of_a_take_with_itself_is_zero():
    x = np.stack([_place(_fade(_tone(220, 0.8) + _tone(660, 0.8, 0.1)), 0.1, 1.2)] * 2, axis=1)
    c = zj.compare(x, x, FS)
    assert c["lag_ms"] == 0
    assert c["level_db"]["mean"] == 0 and c["level_db"]["largest"] == 0
    assert c["centroid_octaves"]["mean"] == 0 and c["centroid_octaves"]["largest"] == 0
    assert c["partials"] and all(p["difference_db"] == 0 for p in c["partials"])


def test_compare_lines_up_a_late_take_and_reads_a_level_difference():
    x = _place(_fade(_tone(220, 0.8) + _tone(660, 0.8, 0.1)), 0.1, 1.2)
    late = np.concatenate([np.zeros(240), 0.5 * x])[:len(x)]            # 5 ms late, 6 dB down
    c = zj.compare(x, late, FS)
    assert c["lag_ms"] == pytest.approx(5.0)
    assert c["level_db"]["mean"] == pytest.approx(-6.02, abs=0.05)
    assert c["partial_difference_db"]["mean"] == pytest.approx(-6.02, abs=0.2)
    assert abs(c["centroid_octaves"]["mean"]) < 0.01


# ----------------------------------------------------------------------------- bed

def _noise(n):
    b, a = signal.butter(1, 500 / (FS / 2))
    x = signal.lfilter(b, a, RNG.standard_normal(n))
    return x / np.std(x)


def test_a_bed_pair_with_correlation_0_4_reads_0_4_and_its_mono_sum_loss():
    n = 20 * FS
    s1, s2 = _noise(n), _noise(n)
    pair = np.stack([0.1 * s1, 0.1 * (0.4 * s1 + math.sqrt(1 - 0.16) * s2)], axis=1)
    bed = zj.judge_bed(pair, FS)
    assert bed["correlation"] == pytest.approx(0.4, abs=0.03)
    assert bed["mono_loss_db"] == pytest.approx(-10 * math.log10(1.4 / 2), abs=0.15)


def test_a_bed_whose_level_drifts_6_db_a_minute_reads_6_and_misses_the_flat_check():
    n = 60 * FS
    t = np.arange(n) / FS
    drift = 10 ** ((6 * t / 60) / 20)
    pair = np.stack([0.1 * _noise(n) * drift, 0.1 * _noise(n) * drift], axis=1)
    bed = zj.judge_bed(pair, FS)
    assert bed["level_trend_db_per_min"] == pytest.approx(6.0, abs=0.5)
    assert any(line.startswith("level_trend_db_per_min") for line in bed["misses"])


def test_a_bed_that_does_not_move_has_windows_alike_and_a_held_whistle_is_found():
    n = 30 * FS
    t = np.arange(n) / FS
    drone = 0.1 * np.sin(2 * np.pi * 110 * t) + 0.05 * np.sin(2 * np.pi * 220 * t)
    drone[10 * FS:16 * FS] += 0.02 * np.sin(2 * np.pi * 3000 * t[10 * FS:16 * FS])
    bed = zj.judge_bed(np.stack([drone, drone], axis=1), FS)
    assert bed["alike_windows"] >= 1
    assert bed["held_tones"] and bed["held_tones"][0]["hz"] == pytest.approx(3000, abs=15)
    assert bed["held_tones"][0]["seconds"] >= 5
    assert {line.split(" ")[0] for line in bed["misses"]} >= {"alike_windows", "correlation", "whistles"}


def test_a_moving_bed_has_no_windows_alike():
    n = 40 * FS
    t = np.arange(n) / FS
    sweep = 10 ** (np.sin(2 * np.pi * t / 23) * 0.4)                   # a slow, unrepeating swell
    x = _noise(n) * 0.1 * sweep * (1 + 0.5 * np.sin(2 * np.pi * t / 7.3))
    bed = zj.judge_bed(np.stack([x, _noise(n) * 0.1 * sweep], axis=1), FS)
    assert bed["alike_windows"] == 0


# ------------------------------------------------------------------ twin auditions

def _voice(name):
    blueprint = sound_design.find(name)[1]["blueprint"]
    patch, report, notes = zoia_voice.design_voice(blueprint, name.title())
    return patch, report, notes


def _cutoff(report):
    return [m for m in report.macros if m["name"] == "Cutoff"]


def test_acid_bass_on_the_twin_is_in_tune_proves_its_snapshot_and_its_cutoff_brightens_one_way():
    patch, report, notes = _voice("acid bass")
    play = [[36, 100, 0.0, 0.4], [48, 100, 0.5, 0.4], [60, 100, 1.0, 0.4]]
    result = zj.audition(patch, notes["cc_snapshot"], play, _cutoff(report))
    assert all(abs(n["cents_off"]) <= 5 for n in result["notes"])
    assert result["snapshot"]["passes"] is True
    assert result["snapshot"]["centroid_octaves"] > 0.5             # the snapshot opens the filter
    sweep = result["macros"][0]
    assert sweep["measure"] == "centroid_hz" and sweep["moved"] and sweep["one_way"]
    values = [v["centroid_hz"] for v in sweep["values"]]
    assert values[-1] > values[0] * 2
    assert result["over_full_scale"] == []
    assert zj.judge(result, {"cents_off": "within 5"}) == []


def test_saw_lead_on_the_twin_is_in_tune_at_the_middle_of_its_detuned_stack():
    """The blueprint puts the second oscillator 8 cents up, so the stack's middle is 4
    cents sharp; long notes, because a detuned stack's beating moves a short note's
    reading by several cents."""
    patch, report, notes = _voice("saw lead")
    play = [[60, 100, 0.0, 1.5], [72, 100, 2.0, 1.5], [84, 100, 4.0, 1.5]]
    result = zj.audition(patch, notes["cc_snapshot"], play, _cutoff(report), sweep_ccs=(0, 32, 64))
    assert all(abs(n["cents_off"] - 4.0) <= 3 for n in result["notes"]), [n["cents_off"] for n in result["notes"]]
    assert result["snapshot"]["passes"] is True
    sweep = result["macros"][0]
    assert sweep["one_way"] and sweep["values"][-1]["centroid_hz"] > sweep["values"][0]["centroid_hz"]


def test_the_judge_says_when_a_cutoff_sweep_is_not_one_way():
    """On the twin the saw lead's lp24 peaks (two resonant stages, no gain
    compensation) are brightest with the cutoff in the upper mids: past CC 96 the
    centroid falls again, and the judge must say so rather than pass it."""
    patch, report, notes = _voice("saw lead")
    result = zj.audition(patch, notes["cc_snapshot"], [[60, 100, 0.0, 0.5]], _cutoff(report),
                         sweep_ccs=(0, 64, 96, 127))
    sweep = result["macros"][0]
    values = [v["centroid_hz"] for v in sweep["values"]]
    if values[-1] < max(values) * 0.95:
        assert not sweep["one_way"]
        assert any(line.startswith("macro Cutoff") and "one way" in line for line in zj.judge(result))
    else:
        assert sweep["one_way"]


def test_a_snapshot_that_changes_nothing_fails_the_proof():
    patch, _, notes = _voice("acid bass")
    unused = {119: 64}                                               # a CC no macro listens to
    result = zj.audition(patch, unused, [[48, 100, 0.0, 0.3]])
    assert result["snapshot"]["passes"] is False
    assert any(line.startswith("snapshot proof") for line in zj.judge(result))


# ------------------------------------------------------------- the builders' check names

def _decaying(hz, seconds, t60, amp=0.5, partials=((1.0, 1.0),)):
    t = np.arange(int(round(seconds * FS))) / FS
    env = np.exp(-math.log(1000.0) * t / t60)
    return _fade(sum(amp * level * np.sin(2 * np.pi * hz * ratio * t) for ratio, level in partials) * env, 1.0)


def test_parse_range_reads_none_with_a_reason_as_nothing():
    assert zj.parse_range("none: the patch's own peak stays under full scale") == (0.0, 0.0)
    assert zj.parse_range("none (a pad)") == (0.0, 0.0)
    assert zj.parse_range("no CCs: the snapshot alone") is None


def test_a_check_scoped_to_the_second_note_of_play_reads_that_note():
    play = [[69, 100, 0.0, 0.3], [69, 100, 0.4, 0.3]]
    x = _place(_fade(_tone(440, 0.3)), 0.0, 1.0) + _place(_fade(_tone(440 * 2 ** (12 / 1200), 0.3)), 0.4, 1.0)
    m = zj.measure(x, FS, play)
    assert zj.judge(m, {"cents_off@#0": "within 2"}) == []
    line, = zj.judge(m, {"cents_off@#1": "within 2"})
    assert line.startswith("cents_off@#1 is 12") and "0.4 s" in line


def test_a_note_cut_off_by_the_next_is_counted_stolen():
    play = [[57, 100, 0.0, 1.0], [64, 100, 0.5, 0.4]]
    x = _place(_fade(_tone(220, 0.5)), 0.0, 1.5) + _place(_fade(_tone(zj.note_hz(64), 0.4)), 0.5, 1.5)
    m = zj.measure(x, FS, play)
    assert m["stolen_notes"] == 1 and m["stolen"][0]["note"] == "A3"
    kept = _place(_fade(_tone(220, 1.0, 0.3)), 0.0, 1.5) + _place(_fade(_tone(zj.note_hz(64), 0.4, 0.3)), 0.5, 1.5)
    assert zj.measure(kept, FS, play)["stolen_notes"] == 0


def test_two_hits_whose_third_partial_moved_3_percent_read_3_percent_and_no_cents():
    play = [[57, 100, 0.0, 0.5], [57, 100, 0.7, 0.5]]
    a = _decaying(220, 0.5, 1.0, partials=((1.0, 1.0), (2.76, 0.3)))
    b = _decaying(220, 0.5, 1.0, partials=((1.0, 1.0), (2.76 * 1.03, 0.3)))
    m = zj.measure(_place(a, 0.0, 1.4) + _place(b, 0.7, 1.4), FS, play)
    assert m["partials_moved_percent"] == pytest.approx(3.0, abs=0.3)
    assert m["cents_between_repeats"] == pytest.approx(0.0, abs=1.0)


def test_a_note_3_db_louder_an_octave_up_reads_3_db_an_octave():
    play = [[57, 100, 0.0, 0.3], [69, 100, 0.4, 0.3], [81, 100, 0.8, 0.3]]
    x = sum(_place(_fade(_tone(zj.note_hz(n), 0.3, 0.2 * 10 ** (3 * k / 20))), s, 1.2)
            for k, (n, _, s, _) in enumerate(play))
    assert zj.measure(x, FS, play)["level_per_octave_db"] == pytest.approx(3.0, abs=0.2)


def test_a_mode_and_its_ring_time_are_read_where_the_check_puts_them():
    play = [[57, 100, 0.0, 1.5]]
    x = _place(_decaying(220, 1.5, 0.8, partials=((1.0, 1.0), (2.9, 0.5))), 0.0, 2.0)
    check = {"mode_hz@#0": {"hz": [638.0], "range": [[630, 646]]}, "ring_s@#0": {"hz": [220.0], "range": [[0.6, 1.0]]}}
    m = zj.measure(x, FS, play, check=check)
    assert m["mode_hz@#0"][0] == pytest.approx(638.0, abs=1.0)
    assert m["ring_s@#0"][0] == pytest.approx(0.8, rel=0.1)
    assert zj.judge(m, check) == []
    short = {"ring_s@#0": {"hz": [220.0], "range": [[0.2, 0.4]]}}
    line, = zj.judge(zj.measure(x, FS, play, check=short), short)
    assert line.startswith("ring_s@#0 is 0.8") and "220" in line


def test_a_struck_sounds_brightness_is_read_at_its_strike():
    """The kalimba's ring is its fundamental, so its centroid hardly moves with
    Brightness: the sweep reads the strike's overtones, which go one way."""
    from creaper import zoia_resonator as zr
    patch, report, notes = zr.design_resonator("kalimba")
    bright = [m for m in report.macros if m["name"] == "Brightness"]
    sweep, = zj.audition(patch, notes["cc_snapshot"], notes["play"][:1], bright, sweep_ccs=(0, 64, 127))["macros"]
    assert sweep["measure"] == "overtones_db" and sweep["one_way"]


# ------------------------------------------------- task 3.2: the measures macros now name

def _struck_tone(decay_s, f0=220.0, seconds=1.5):
    """A held note whose overtones (3 and 5 x f0) fall 20 dB over decay_s to a steady level."""
    t = np.arange(int(seconds * FS)) / FS
    over = 0.1 + 0.9 * np.exp(-t * math.log(10) / decay_s) if decay_s else np.full_like(t, 0.1)
    x = np.sin(2 * math.pi * f0 * t) + over * (0.5 * np.sin(2 * math.pi * 3 * f0 * t) + 0.3 * np.sin(2 * math.pi * 5 * f0 * t))
    return np.stack([x, x], axis=1) * 0.3


def test_bright_ms_grows_with_how_long_the_overtones_take_to_settle():
    row = {"note": 57, "velocity": 100, "start": 0.0, "length": 1.5}          # A3, 220 Hz
    read = [zj._bright_ms(_struck_tone(d), FS, row) for d in (0.05, 0.15, 0.4)]
    assert all(v is not None for v in read) and read[0] < read[1] < read[2], read


def test_bright_ms_is_0_for_a_steady_note_and_none_for_one_still_falling_at_note_off():
    row = {"note": 57, "velocity": 100, "start": 0.0, "length": 1.5}
    assert zj._bright_ms(_struck_tone(0), FS, row) == 0.0
    assert zj._bright_ms(_struck_tone(5.0), FS, row) is None


def test_resonance_rise_reads_the_most_any_harmonic_rose_against_the_first_value():
    rows = [{"harmonics_db": [-6.0, -9.5, -12.0]}, {"harmonics_db": [-5.0, -3.5, -12.0]}, {"harmonics_db": None}]
    zj._resonance_rise(rows)
    assert [r["resonance_rise_db"] for r in rows] == [0.0, 6.0, None]


def test_width_db_is_the_floor_for_mono_and_rises_as_the_sides_part():
    t = np.arange(FS) / FS
    x = np.sin(2 * math.pi * 220 * t)
    assert zj._width_db(np.stack([x, x], axis=1)) == zj.WIDTH_FLOOR_DB
    narrow = zj._width_db(np.stack([x, 0.9 * x], axis=1))
    wide = zj._width_db(np.stack([x, np.sin(2 * math.pi * 220 * t + 1.0)], axis=1))
    assert zj.WIDTH_FLOOR_DB < narrow < wide
