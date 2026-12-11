"""The ZOIA twin: a compiled patch played in numpy. No pedal has been compared with it
yet, so these tests pin the rules it is built on (pitch scale, CV adds to the knob,
connection strength is an amplitude, the catalogue's curves) and that every voice the
builder makes can be rendered and measured."""

import math

import numpy as np
import pytest

from creaper import sound_design
from creaper import zoia_design as zd
from creaper import zoia_modules as zm
from creaper import zoia_twin as zt

FS = zt.FS


def _synth(wave="sawtooth", osc_params=None, extra=(), conns=(), macros=(), release="200 ms", sound_from="osc.out"):
    return {"name": "Twin", "modules": [
        {"id": "keys", "type": "midi_notes_in"},
        {"id": "osc", "type": "oscillator", "options": {"waveform": wave}, "params": osc_params or {}},
        {"id": "env", "type": "adsr", "params": {"attack": "2 ms", "decay": "50 ms", "sustain": 1, "release": release}},
        {"id": "vca", "type": "vca"}, {"id": "out", "type": "audio_output", "params": {"gain": -12.0}}, *extra],
        "connections": [["keys.note_0", "osc.frequency"], ["keys.gate_0", "env.gate"], ["env.cv_out", "vca.level"],
                        [sound_from, "vca.in"], ["vca.out", "out.in_l"], ["vca.out", "out.in_r"], *conns],
        "macros": list(macros)}


def _play(spec, notes=(("A3", 100, 0.0, 0.6),), **options):
    patch, _ = zd.compile_patch(spec)
    return zt.render(patch, notes, **options)


def _span(audio, start, end):
    return audio[int(start * FS):int(end * FS), 0]


def _pitch(x):
    """The strongest partial, to a fraction of a cent (a Hann window and a parabola through the peak)."""
    n = 1 << 17
    s = np.log(np.abs(np.fft.rfft(x * np.hanning(len(x)), n)) + 1e-12)
    i = int(s.argmax())
    shift = 0.5 * (s[i - 1] - s[i + 1]) / (s[i - 1] - 2 * s[i] + s[i + 1])
    return (i + shift) * FS / n


def _cents(hz, want):
    return 1200 * math.log2(hz / want)


def _level_at(x, hz):
    """dB of the partial nearest hz."""
    n = 1 << 17
    s = np.abs(np.fft.rfft(x * np.hanning(len(x)), n))
    i = int(round(hz * n / FS))
    return 20 * math.log10(s[i - 8:i + 9].max() + 1e-12)


def _centroid(x):
    s = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    f = np.fft.rfftfreq(len(x), 1 / FS)
    return float((s * f).sum() / s.sum())


def _rms_db(x):
    return 20 * math.log10(float(np.sqrt(np.mean(x ** 2))) + 1e-12)


# ------------------------------------------------------------------------------ pitch

@pytest.mark.parametrize("wave", ["sine", "square", "triangle", "sawtooth"])
def test_a_played_a3_is_220_hz(wave):
    audio, report = _play(_synth(wave))
    assert abs(_cents(_pitch(_span(audio, 0.1, 0.5)), 220.0)) < 2
    assert audio.shape[1] == 2 and report.sample_rate == 48000 and not report.unsupported


def test_plus_twelve_semitones_is_an_octave_up_and_notes_follow_the_pitch_scale():
    audio, _ = _play(_synth(osc_params={"frequency": "+12 st"}))
    assert abs(_cents(_pitch(_span(audio, 0.1, 0.5)), 440.0)) < 2
    audio, _ = _play(_synth("sine"), notes=[("C1", 100, 0.0, 0.6), (96, 100, 1.0, 0.4)])
    assert abs(_cents(_pitch(_span(audio, 0.1, 0.55)), 32.703)) < 5
    assert abs(_cents(_pitch(_span(audio, 1.1, 1.35)), 2093.0)) < 2


def test_a_fixed_frequency_knob_is_the_freq_curve():
    spec = {"name": "Fixed", "modules": [{"id": "osc", "type": "oscillator", "options": {"waveform": "sine"},
                                          "params": {"frequency": "1 kHz"}}, {"id": "out", "type": "audio_output"}],
            "connections": [["osc.out", "out.in_l", "-6 dB"], ["osc.out", "out.in_r", "-6 dB"]]}
    audio, report = _play(spec, notes=(), seconds=0.5)
    assert abs(_cents(_pitch(_span(audio, 0.05, 0.45)), 1000.0)) < 2
    # a connection's strength is an amplitude and the output's default gain is 0 dB: a full-scale sine at -6 dB
    assert report.peak_dbfs == pytest.approx(-6.0, abs=0.1)


def test_a_downward_tuning_through_cv_invert_gives_the_lower_pitch():
    blueprint = {"voices": "mono", "osc1": {"wave": "sine", "level": 0.0},
                 "osc2": {"wave": "sine", "level": 1.0, "semitones": -12},
                 "filter": {"type": "lp12", "cutoff_hz": 18000, "resonance": 0.0}}
    audio, report, voice = zt.render_voice(blueprint, [("A3", 100, 0.0, 0.6)])
    assert abs(_cents(_pitch(_span(audio, 0.1, 0.5)), 110.0)) < 2
    assert any("CV Invert sends -x" in a for a in report.assumptions)
    # the same thing by hand: a Value's 0.1 (an octave) through a CV Invert into the frequency
    spec = _synth("sine", extra=[{"id": "down", "type": "value", "params": {"value": 0.1}}, {"id": "inv", "type": "cv_invert"}],
                  conns=[["down.cv_out", "inv.cv_in"], ["inv.cv_out", "osc.frequency", "50%"]])
    audio, _ = _play(spec)
    assert abs(_cents(_pitch(_span(audio, 0.1, 0.5)), 220.0 / 2 ** 0.5)) < 2      # 0.05 down: half an octave


# -------------------------------------------------------------------------- envelopes

@pytest.mark.parametrize("release", ["200 ms", {"knob": 0.5}, {"knob": 0.35}])
def test_the_release_falls_20_db_in_the_time_the_time60_curve_gives(release):
    audio, report = _play(_synth("sine", release=release), notes=[("A4", 100, 0.0, 0.5)], tail=1.5, probes=["env.cv_out"])
    ms = 200.0 if release == "200 ms" else zm.CURVES["time60"].from_knob(release["knob"])
    env = report.traces["env.cv_out"]
    off = round(0.5 * FS / zt.BLOCK)
    assert env[off - 1] == pytest.approx(1.0)
    after = off + round(ms / zt.BLOCK_MS)
    assert 20 * math.log10(env[after]) == pytest.approx(-20.0, abs=0.6)
    assert 20 * math.log10(env[off + round(ms / 2 / zt.BLOCK_MS)]) == pytest.approx(-10.0, abs=0.6)    # exponential
    # and the sound follows the envelope
    held, later = _rms_db(_span(audio, 0.3, 0.4)), _rms_db(_span(audio, 0.5 + ms / 1000 - 0.005, 0.5 + ms / 1000 + 0.005))
    assert later - held == pytest.approx(-20.0, abs=1.5)
    assert any("ADSR" in a and "not yet measured" in a for a in report.assumptions)


def test_an_attack_decay_one_shot_runs_to_the_end_on_a_short_note():
    spec = _synth("sine")
    spec["modules"][2] = {"id": "env", "type": "adsr", "options": {"sustain_release": "off"},
                          "params": {"attack": "50 ms", "decay": "300 ms"}}
    _, report = _play(spec, notes=[("A3", 100, 0.0, 0.01)], tail=1.5, probes=["env.cv_out"])
    env = report.traces["env.cv_out"]
    peak = int(env.argmax())
    assert env.max() == pytest.approx(1.0) and peak * zt.BLOCK_MS == pytest.approx(50, abs=3)
    assert 20 * math.log10(env[peak + round(300 / zt.BLOCK_MS)]) == pytest.approx(-20.0, abs=0.6)
    assert env[-1] == 0.0


# ----------------------------------------------------------------------------- filter

def _filtered(cutoff, resonance=0.0, output="lowpass"):
    opts = {"lowpass_output": "on" if output == "lowpass" else "off", "highpass_output": "on" if output == "highpass" else "off",
            "bandpass_output": "on" if output == "bandpass" else "off"}
    return _synth(extra=[{"id": "flt", "type": "sv_filter", "options": opts,
                          "params": {"frequency": cutoff, "resonance": {"knob": resonance}}}],
                  conns=[["osc.out", "flt.in"]], sound_from=f"flt.{output}")


def test_a_low_pass_at_500_hz_takes_down_a_saws_upper_harmonics():
    dry = _span(_play(_synth(), notes=[("A2", 100, 0.0, 1.0)])[0], 0.2, 0.9)
    wet = _span(_play(_filtered("500 Hz"), notes=[("A2", 100, 0.0, 1.0)])[0], 0.2, 0.9)
    assert _level_at(wet, 110) - _level_at(dry, 110) == pytest.approx(0.0, abs=1.0)
    # 12 dB an octave: 2200 Hz is 2.14 octaves over the cutoff, 4400 Hz 3.14
    assert _level_at(wet, 2200) - _level_at(dry, 2200) == pytest.approx(-25.7, abs=1.5)
    assert _level_at(wet, 4400) - _level_at(dry, 4400) == pytest.approx(-37.8, abs=1.5)
    assert _centroid(wet) < 0.6 * _centroid(dry)


def test_resonance_is_q_on_the_q1000_curve_and_the_other_outputs_work():
    # a saw at 110 Hz has a harmonic on 550 Hz: Q 1000^0.4 = 15.8 lifts it 24 dB
    flat = _span(_play(_filtered("550 Hz"), notes=[("A2", 100, 0.0, 1.0)])[0], 0.4, 0.9)
    peaky = _span(_play(_filtered("550 Hz", 0.4), notes=[("A2", 100, 0.0, 1.0)])[0], 0.4, 0.9)
    assert _level_at(peaky, 550) - _level_at(flat, 550) == pytest.approx(20 * math.log10(1000 ** 0.4), abs=1.0)
    dry = _span(_play(_synth(), notes=[("A2", 100, 0.0, 1.0)])[0], 0.4, 0.9)
    high = _span(_play(_filtered("2 kHz", output="highpass"), notes=[("A2", 100, 0.0, 1.0)])[0], 0.4, 0.9)
    assert _level_at(high, 110) - _level_at(dry, 110) < -40 and abs(_level_at(high, 8800) - _level_at(dry, 8800)) < 1
    band = _span(_play(_filtered("1.1 kHz", 0.3, "bandpass"), notes=[("A2", 100, 0.0, 1.0)])[0], 0.4, 0.9)
    assert _level_at(band, 1100) - _level_at(band, 110) > 15      # against -20 dB in the dry saw


def test_cv_adds_to_the_knob_and_the_sum_is_limited():
    # a Value at 1.0 into a cutoff knob already at the top: the cutoff stays in range, the sound stays whole
    spec = _filtered({"knob": 0.95})
    spec["modules"].append({"id": "push", "type": "value", "params": {"value": 1.0}})
    spec["connections"].append(["push.cv_out", "flt.frequency"])
    audio, _ = _play(spec)
    dry, _ = _play(_synth())
    assert np.isfinite(audio).all() and _rms_db(_span(audio, 0.1, 0.5)) == pytest.approx(_rms_db(_span(dry, 0.1, 0.5)), abs=0.5)
    # an envelope on the cutoff at 25 % opens it 2.5 octaves: brighter at the start than held
    spec = _filtered("300 Hz")
    spec["modules"].append({"id": "fenv", "type": "adsr", "params": {"attack": "2 ms", "decay": "150 ms", "sustain": 0, "release": "50 ms"}})
    spec["connections"] += [["keys.gate_0", "fenv.gate"], ["fenv.cv_out", "flt.frequency", "25%"]]
    audio, _ = _play(spec, notes=[("A3", 100, 0.0, 1.0)])
    early, late = _span(audio, 0.005, 0.045), _span(audio, 0.6, 0.9)
    bright = lambda x: _level_at(x, 1320) - _level_at(x, 220)        # noqa: E731  (the sixth harmonic against the first)
    assert bright(early) - bright(late) > 15


# ------------------------------------------------------------------------- CCs, macros

def test_a_cc_macro_sweeps_its_target():
    macro = {"name": "Pitch", "cc": 20, "to": [{"target": "osc.frequency", "from": "+0 st", "to": "+24 st"}]}
    patch, _ = zd.compile_patch(_synth("sine", macros=[macro]))
    audio, _ = zt.render(patch, [("A3", 100, 0.0, 2.9)], ccs=[(1, 20, 64, 1.0), (1, 20, 127, 2.0), (2, 20, 0, 2.5)])
    assert abs(_cents(_pitch(_span(audio, 0.1, 0.9)), 220.0)) < 2                 # no CC yet: the bottom of the range
    assert abs(_cents(_pitch(_span(audio, 1.1, 1.9)), 220.0 * 2 ** (2 * 64 / 127))) < 2
    assert abs(_cents(_pitch(_span(audio, 2.1, 2.9)), 880.0)) < 2                 # and channel 2's CC is not heard
    audio, _ = zt.render(patch, [("A3", 100, 0.0, 0.6)], cc_snapshot={20: 127})   # the snapshot lands at time 0
    assert abs(_cents(_pitch(_span(audio, 0.1, 0.5)), 880.0)) < 2


def test_a_downward_macro_goes_through_the_inverter():
    macro = {"name": "Drop", "cc": 21, "to": [{"target": "osc.frequency", "from": "+12 st", "to": "+0 st"}]}
    patch, _ = zd.compile_patch(_synth("sine", macros=[macro]))
    for value, hz in ((0, 440.0), (127, 220.0)):
        audio, _ = zt.render(patch, [("A3", 100, 0.0, 0.6)], cc_snapshot={21: value})
        assert abs(_cents(_pitch(_span(audio, 0.1, 0.5)), hz)) < 2


def test_a_voice_without_its_snapshot_is_the_duller_sound():
    notes = [("C3", 100, 0.0, 0.5)]
    with_cc, _, voice = zt.render_voice("saw lead", notes)
    without, _, _ = zt.render_voice("saw lead", notes, snapshot=False)
    assert voice["cc_snapshot"]
    assert _centroid(_span(without, 0.1, 0.5)) < 0.7 * _centroid(_span(with_cc, 0.1, 0.5))


# ----------------------------------------------------------------------------- voices

def test_notes_are_shared_out_over_the_outputs_and_the_extra_one_steals_the_oldest():
    spec = {"name": "Poly", "modules": [{"id": "keys", "type": "midi_notes_in", "options": {"outputs": 2, "velocity_output": "on"}},
                                        {"id": "out", "type": "audio_output"}], "connections": []}
    patch, _ = zd.compile_patch(spec)
    probes = ["keys.note_0", "keys.note_1", "keys.gate_0", "keys.gate_1", "keys.velocity_0"]
    _, report = zt.render(patch, [(60, 127, 0.0, 1.0), (64, 64, 0.1, 1.0), (67, 100, 0.2, 0.3)], probes=probes, seconds=1.5)
    t = report.traces
    at = lambda s: round(s * FS / zt.BLOCK)        # noqa: E731
    assert t["keys.note_0"][at(0.05)] == pytest.approx((60 - 21) / 120) and t["keys.velocity_0"][at(0.05)] == 1.0
    assert t["keys.note_1"][at(0.15)] == pytest.approx((64 - 21) / 120)
    assert t["keys.note_0"][at(0.25)] == pytest.approx((67 - 21) / 120)          # the third note took the oldest
    assert t["keys.gate_0"][at(0.2)] == 0.0 and t["keys.gate_0"][at(0.2) + 1] == 1.0   # one block low: envelopes restart
    assert t["keys.gate_0"][at(0.6)] == 0.0 and t["keys.gate_1"][at(0.6)] == 1.0 and t["keys.gate_1"][at(1.2)] == 0.0


@pytest.mark.parametrize("sound", sorted(sound_design.SOUNDS))
def test_every_blueprint_renders(sound):
    notes = [("C3", 100, 0.0, 0.25), ("E3", 90, 0.15, 0.25), ("G2", 110, 0.4, 0.2)]
    if sound_design.SOUNDS[sound]["blueprint"].get("osc_mod") == "sync":       # 'sync lead': no hard sync on the ZOIA
        with pytest.raises(zd.DesignError, match="no hard sync"):
            zt.render_voice(sound, notes, tail=0.3)
        return
    audio, report, voice = zt.render_voice(sound, notes, tail=0.3)
    assert audio.shape == (round(report.seconds * FS), 2) and np.isfinite(audio).all()
    assert report.cpu_seconds < 10
    assert _rms_db(audio[:, 0]) > -60, "silent"
    assert np.abs(audio).max() <= 1.0 and report.peak_dbfs is not None
    assert not report.unsupported and report.assumptions


# -------------------------------------------------------------------------- the report

def test_the_report_names_what_is_not_modelled_and_what_is_crude():
    spec = _synth(extra=[{"id": "cab", "type": "cabinet_sim"}, {"id": "verb", "type": "reverb_lite"},
                         {"id": "drive", "type": "od_distortion"}],
                  conns=[["osc.out", "cab.in_l"], ["cab.out_l", "drive.in"], ["drive.out", "verb.in_l"]], sound_from="verb.out_l")
    audio, report = _play(spec)
    assert report.unsupported == [{"module": "cab", "type": "Cabinet Sim", "does": "passes audio through"}]
    assert {c["type"] for c in report.crude} == {"Reverb Lite", "OD & Distortion"}
    assert _rms_db(_span(audio, 0.1, 0.5)) > -40                                  # the sound got through all three
    assert any("waveform" in a and "guess" in a for a in report.assumptions)
    assert set(report.as_dict()) >= {"unsupported", "crude", "assumptions", "peak_dbfs", "clipped_samples"}


def test_feedback_reads_one_block_late_and_clipping_is_counted():
    spec = _synth(extra=[{"id": "echo", "type": "delay_line", "options": {"max_time": "1s"}, "params": {"delay_time": "100 ms"}}],
                  conns=[["vca.out", "echo.in"], ["echo.out", "echo.in", "-6 dB"], ["echo.out", "out.in_l"], ["echo.out", "out.in_r"]])
    audio, report = _play(spec, notes=[("A3", 100, 0.0, 0.05)], tail=0.6)
    assert report.feedback and "echo" in report.feedback[0]
    first, second = _rms_db(_span(audio, 0.11, 0.14)), _rms_db(_span(audio, 0.211, 0.24))
    assert second - first == pytest.approx(-6.0, abs=1.0)                         # the repeat, a connection's strength down
    spec = _synth()
    spec["modules"][4] = {"id": "out", "type": "audio_output", "params": {"gain": 6.0}}
    audio, report = _play(spec)
    assert report.clipped_samples > 0 and report.peak_dbfs > 5 and np.abs(audio).max() == 1.0
    assert _play(spec, clip=False)[0].max() > 1.5


def test_the_same_seed_gives_the_same_noise():
    notes = [("C3", 100, 0.0, 0.2)]
    a, _, _ = zt.render_voice("synth snare", notes, tail=0.2)
    b, _, _ = zt.render_voice("synth snare", notes, tail=0.2)
    c, _, _ = zt.render_voice("synth snare", notes, tail=0.2, seed=7)
    assert np.array_equal(a, b) and not np.array_equal(a, c)


def test_oscillators_all_starting_at_phase_0_stack_to_the_highest_peak():
    notes = [("C5", 100, 0.0, 0.5)]
    _, running, _ = zt.render_voice("saw lead", notes, clip=False)
    _, stacked, _ = zt.render_voice("saw lead", notes, clip=False, free_running=False)
    assert stacked.peak_dbfs > running.peak_dbfs + 2


# ------------------------------------------------------------------ audio in, effects

def _sine(hz, seconds, amp=0.5):
    return amp * np.sin(2 * math.pi * hz * np.arange(int(seconds * FS)) / FS)


def _effect(module, into="in", out="out", extra=(), conns=()):
    """Audio Input -> one effect -> Audio Output (the effect's id is 'fx')."""
    return {"name": "Effect", "modules": [{"id": "inp", "type": "audio_input"}, {"id": "fx", **module},
                                          {"id": "out", "type": "audio_output"}, *extra],
            "connections": [["inp.out_l", f"fx.{into}"], [f"fx.{out}", "out.in_l"], [f"fx.{out}", "out.in_r"], *conns]}


def _feed(spec, audio_in, **options):
    patch, _ = zd.compile_patch(spec)
    return zt.render(patch, audio_in=audio_in, **options)


def _band_db(x, lo, hi):
    s = np.abs(np.fft.rfft(x)) ** 2
    f = np.fft.rfftfreq(len(x), 1 / FS)
    return 10 * math.log10(s[(f >= lo) & (f < hi)].mean() + 1e-30)


def _off_harmonic_db(x, f0):
    """The share of the energy more than 5 Hz from every harmonic of f0, in dB."""
    s = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    f = np.fft.rfftfreq(len(x), 1 / FS)
    near = np.abs(f - np.round(f / f0) * f0) < 5
    return 10 * math.log10(s[~near].sum() / s.sum() + 1e-30)


def test_a_tone_into_audio_in_comes_out_of_an_input_to_output_patch():
    spec = {"name": "Thru", "modules": [{"id": "inp", "type": "audio_input"}, {"id": "out", "type": "audio_output"}],
            "connections": [["inp.out_l", "out.in_l"], ["inp.out_r", "out.in_r"]]}
    tone = _sine(1000, 0.5)
    audio, report = _feed(spec, tone, tail=0.25)
    assert report.seconds == pytest.approx(0.75, abs=0.002)                   # the input plus the tail
    assert np.abs(audio[:len(tone), 0] - tone).max() < 1e-3 and np.abs(audio[:len(tone), 1] - tone).max() < 1e-3
    assert np.abs(audio[len(tone):]).max() == 0.0
    assert any("audio_in" in a for a in report.assumptions) and not report.ignored
    # a stereo array keeps its sides apart; without audio_in the input is silent and the report says so
    audio, _ = _feed(spec, np.stack([tone, 0.5 * tone], axis=1))
    assert _rms_db(audio[:len(tone), 1]) - _rms_db(audio[:len(tone), 0]) == pytest.approx(-6.02, abs=0.05)
    audio, report = _feed(spec, None, seconds=0.2)
    assert np.abs(audio).max() == 0.0 and any("audio_in" in i for i in report.ignored)
    with pytest.raises(ValueError, match="audio_in"):
        _feed(spec, np.zeros((100, 3)))


def test_the_env_followers_cv_rises_under_a_burst_and_falls_within_its_fall_time():
    burst = np.concatenate([np.zeros(int(0.2 * FS)), _sine(440, 0.3), np.zeros(int(0.5 * FS))])
    at = lambda s: round(s * FS / zt.BLOCK)        # noqa: E731
    for scale in ("linear", "log"):
        spec = {"name": "Follow", "modules": [
            {"id": "inp", "type": "audio_input"},
            {"id": "fol", "type": "env_follower", "options": {"rise_fall_time": "on", "output_scale": scale},
             "params": {"rise": "5 ms", "fall": "100 ms"}},
            {"id": "out", "type": "audio_output"}],
            "connections": [["inp.out_l", "fol.in"], ["inp.out_l", "out.in_l"]]}
        _, report = _feed(spec, burst, probes=["fol.cv_out"])
        cv = report.traces["fol.cv_out"]
        top = 0.5 if scale == "linear" else 1 + 20 * math.log10(0.5) / 60      # a 0.5 sine: -6 dB
        assert cv[at(0.19)] == 0.0
        assert cv[at(0.23)] == pytest.approx(top, abs=0.01)                    # six rise times in
        if scale == "linear":
            assert cv[at(0.6)] < 0.5 * 0.4                                     # one fall time after: under 1/e
            assert cv[at(0.8)] < 0.5 * 0.06                                    # three: almost gone
    assert any("Env Follower" in a and "log" in a for a in report.assumptions)


@pytest.mark.parametrize("external", [False, True])
def test_the_ring_modulator_turns_440_hz_with_a_100_hz_carrier_into_340_and_540(external):
    if external:
        spec = _effect({"type": "ring_modulator", "options": {"ext_audio_in": "on"}},
                       extra=[{"id": "car", "type": "oscillator", "options": {"waveform": "sine"}, "params": {"frequency": "100 Hz"}}],
                       conns=[["car.out", "fx.carrier_in"]])
    else:
        spec = _effect({"type": "ring_modulator", "options": {"waveform": "sine"}, "params": {"frequency": "100 Hz"}})
    audio, report = _feed(spec, _sine(440, 1.0))
    y = _span(audio, 0.2, 0.9)
    assert abs(_level_at(y, 340) - _level_at(y, 540)) < 0.5
    assert _level_at(y, 340) - _level_at(y, 440) > 80                         # no 440 left
    assert any("Ring Modulator" in a and "Module Index" in a for a in report.assumptions)


@pytest.mark.parametrize("shape, low, mid, high", [
    ("lowpass", 0, 0, "cut"), ("highpass", "cut", 0, 0), ("bandpass", "cut", 0, "cut"),
    ("bell", 0, 12, 0), ("low shelf", 12, 6, 0), ("hi shelf", 0, 6, 12)])
def test_each_multi_filter_shape_passes_and_cuts_the_right_bands_of_noise(shape, low, mid, high):
    noise = np.random.default_rng(1).uniform(-0.1, 0.1, 2 * FS)              # quiet: a +12 dB shelf must not clip
    params = {"frequency": "1 kHz"}
    if shape in ("bell", "low shelf", "hi shelf"):
        params["gain"] = {"knob": 0.65}                                       # +12 dB on the -40..+40 dB knob
    audio, report = _feed(_effect({"type": "multi_filter", "options": {"shape": shape}, "params": params}), noise)
    y = audio[:len(noise), 0]
    for (lo, hi), want in (((60, 200), low), ((900, 1100), mid), ((6000, 12000), high)):
        change = _band_db(y, lo, hi) - _band_db(noise, lo, hi)
        if want == "cut":
            assert change < -12, (lo, hi, change)
        else:
            assert change == pytest.approx(want, abs=1.5), (lo, hi, change)
    assert {c["type"] for c in report.crude} == {"Multi Filter"}


def test_the_diffuser_smears_a_click_over_time_and_keeps_its_energy():
    click = np.zeros(int(0.2 * FS))
    click[int(0.1 * FS)] = 0.5
    audio, report = _feed(_effect({"type": "diffuser"}), click, tail=3.0)
    energy = np.cumsum(audio[:, 0] ** 2)
    assert 10 * math.log10(energy[-1] / 0.25) == pytest.approx(0.0, abs=3.0)
    first_ms = energy[int(0.101 * FS)] - energy[int(0.1 * FS) - 1]
    assert first_ms < 0.2 * energy[-1]                                         # most of it comes later
    assert (np.searchsorted(energy, 0.9 * energy[-1]) - int(0.1 * FS)) / FS > 0.05   # spread over 50 ms or more
    assert {c["type"] for c in report.crude} == {"Diffuser"}


def test_a_compressor_in_a_delay_loop_at_plus_3_db_holds_it_where_the_bare_loop_runs_away():
    kick = np.zeros(int(0.1 * FS))
    kick[:480] = _sine(440, 0.01)
    base = [{"id": "inp", "type": "audio_input"},
            {"id": "echo", "type": "delay_line", "options": {"max_time": "1s"}, "params": {"delay_time": "1 ms"}},
            {"id": "out", "type": "audio_output"}]
    bare = {"name": "Bare", "modules": base,
            "connections": [["inp.out_l", "echo.in"], ["echo.out", "echo.in", "+3 dB"], ["echo.out", "out.in_l"]]}
    _, report = _feed(bare, kick, seconds=10)
    assert any("ran away" in i for i in report.ignored)
    held = {"name": "Held", "modules": [*base, {"id": "comp", "type": "compressor"}],
            "connections": [["inp.out_l", "echo.in"], ["echo.out", "comp.in_l"], ["comp.out_l", "echo.in", "+3 dB"],
                            ["comp.out_l", "out.in_l"]]}
    audio, report = _feed(held, kick, seconds=10, clip=False)
    assert np.isfinite(audio).all() and not any("ran away" in i for i in report.ignored)
    assert report.peak_dbfs < 0
    assert _rms_db(audio[-FS:, 0]) > -40                                       # still ringing, held near the threshold


@pytest.mark.parametrize("module", [{"type": "bit_crusher", "params": {"crushed_bits": {"knob": 26 / 31}}},
                                    {"type": "aliaser", "params": {"amount": {"knob": 0.3}}}])
def test_the_bit_crusher_and_aliaser_add_energy_that_is_not_on_a_harmonic(module):
    tone = _sine(440, 1.0, 0.8)
    dry = _off_harmonic_db(tone[int(0.2 * FS):int(0.9 * FS)], 440)
    audio, report = _feed(_effect(module), tone)
    wet = _off_harmonic_db(_span(audio, 0.2, 0.9), 440)
    assert dry < -90 and wet > dry + 40
    assert not report.unsupported and report.assumptions


@pytest.mark.parametrize("semitones", [7, -12, 0])
def test_the_pitch_shifter_moves_a_440_hz_sine_by_what_its_knob_says(semitones):
    knob = 0.5 + semitones / 120                                              # the assumed scale: 0.1 an octave
    audio, report = _feed(_effect({"type": "pitch_shifter", "params": {"pitch_shift": {"knob": knob}}}), _sine(440, 1.0))
    y = _span(audio, 0.3, 0.9)
    assert abs(_cents(_pitch(y), 440 * 2 ** (semitones / 12))) < 2
    assert _rms_db(y) == pytest.approx(_rms_db(_sine(440, 0.6)), abs=5)       # the stand-in's level wanders a little
    assert any("Pitch Shifter" in a and "0.1 an octave" in a for a in report.assumptions)
