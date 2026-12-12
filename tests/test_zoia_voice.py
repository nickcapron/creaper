"""The subtractive ZOIA voice after the sound review's open fixes (backlog task 2.1): a
30 Hz high-pass on voices that can thump, `instant` filters on snappy voices, 2x
upsampling where aliasing shows, drive as a macro with a low-pass after it, smoothed
cutoff and resonance macros on resonant voices, and hard sync refused. The twin ignores
freq_change and upsampling, so those two are read from the patch file's option bytes."""

import math

import numpy as np
import pytest

from creaper import sound_design, zoia
from creaper import zoia_design as zd
from creaper import zoia_judge as zj
from creaper import zoia_modules as zm
from creaper import zoia_twin as zt
from creaper import zoia_voice as zv

FS = zt.FS
SOUNDS = sorted(s for s in sound_design.SOUNDS if s != "sync lead")


def _bp(sound):
    return sound_design.SOUNDS[sound]["blueprint"]


def _ids(spec):
    return {m["id"]: m for m in spec["modules"]}


def _option(patch, report, mid, name):
    """An option as the patch file stores it: read back from the built bytes."""
    read = zoia.parse(zoia.build(patch))
    i = [m["id"] for m in report.modules].index(mid)
    mod = read.modules[i]
    mt = zm.module_type(report.modules[i]["type"])
    assert mt.type_id == mod.type_id
    k = [o.name for o in mt.options].index(name)
    return mt.options[k].values[mod.options[k]]


def _without(spec, mid, out_block):
    """The spec with module mid taken out and whatever fed it joined to what it fed."""
    src = next(c[0] for c in spec["connections"] if c[1] == f"{mid}.in")
    conns = []
    for c in spec["connections"]:
        if c[1] == f"{mid}.in":
            continue
        conns.append([src, *c[1:]] if c[0] == f"{mid}.{out_block}" else c)
    return {**spec, "connections": conns, "modules": [m for m in spec["modules"] if m["id"] != mid]}


def _render(spec, snapshot, notes, **options):
    patch, _ = zd.compile_patch(spec)
    return zt.render(patch, notes, cc_snapshot=snapshot, **options)


def _below(x, hz):
    s = np.abs(np.fft.rfft(x)) ** 2
    f = np.fft.rfftfreq(len(x), 1 / FS)
    return float(s[f < hz].sum())


def _measure(audio, notes):
    return zj.measure(audio, FS, notes)["notes"][0]


# ------------------------------------------------------------------------ 1. the high-pass

@pytest.mark.parametrize("sound", ["synth kick", "acid bass", "siren", "hoover", "zap"])
def test_a_voice_that_can_thump_gets_a_30_hz_high_pass(sound):
    spec, _ = zv.voice_spec(_bp(sound), "T")
    hpf = _ids(spec)["hpf"]
    assert hpf["type"] == "sv_filter" and hpf["params"]["frequency"] == "30 Hz"
    patch, report = zd.compile_patch(spec)
    assert _option(patch, report, "hpf", "highpass_output") == "on"
    assert _option(patch, report, "hpf", "lowpass_output") == "off"


@pytest.mark.parametrize("sound", ["sub bass", "string pad", "wind"])
def test_a_voice_with_nothing_below_hearing_has_no_high_pass(sound):
    spec, _ = zv.voice_spec(_bp(sound), "T")
    assert "hpf" not in _ids(spec)


@pytest.mark.parametrize("sound", ["pwm pad", "pluck"])
def test_a_pulse_that_is_not_square_gets_the_high_pass_for_its_dc(sound):
    """'pwm pad' read -32 dBFS of DC: a lopsided wave through a low-pass that passes it."""
    spec, _ = zv.voice_spec(_bp(sound), "T")
    assert "hpf" in _ids(spec)


def test_an_amp_lfo_asks_for_the_high_pass_and_one_filter_serves_before_the_stereo_effects():
    bp = {"voices": "poly", "osc1": {"wave": "saw", "level": 1.0}, "filter": {"type": "lp12", "cutoff_hz": 800},
          "lfo1": {"shape": "sine", "hz": 4, "to": "amp", "depth": 0.5}, "fx": {"chorus": 0.4, "delay": {"ms": 300}}}
    spec, _ = zv.voice_spec(bp, "T")
    conns = [c[:2] for c in spec["connections"]]
    assert ["bus.out", "hpf.in"] in conns and ["hpf.highpass", "chorus.in_l"] in conns
    assert sum(m["type"] == "sv_filter" and m["id"] == "hpf" for m in spec["modules"]) == 1


def test_the_high_pass_goes_before_a_pan_and_before_the_drive():
    pan = {"voices": "mono", "osc1": {"wave": "saw", "level": 1.0}, "filter": {"type": "lp12", "cutoff_hz": 800},
           "pitch_env": {"semitones": 12, "decay_ms": 50}, "lfo1": {"shape": "sine", "hz": 1, "to": "pan", "depth": 0.5}}
    spec, _ = zv.voice_spec(pan, "T")
    assert ["hpf.highpass", "pan.in"] in [c[:2] for c in spec["connections"]]
    spec, _ = zv.voice_spec(_bp("acid bass"), "T")
    conns = [c[:2] for c in spec["connections"]]
    assert ["bus.out", "hpf.in"] in conns and ["hpf.highpass", "drive.in"] in conns


def test_the_kick_loses_energy_under_30_hz_and_keeps_its_peak():
    spec, notes = zv.voice_spec(_bp("synth kick"), "Kick")
    before = _without(spec, "hpf", "highpass")
    for note in ("C1", "C2"):
        play = [[note, 100, 0.0, 0.3]]
        new, new_report = _render(spec, notes["cc_snapshot"], play, tail=0.5)
        old, old_report = _render(before, notes["cc_snapshot"], play, tail=0.5)
        assert _below(new[:, 0], 30) < 0.8 * _below(old[:, 0], 30)
        assert abs(new_report.peak_dbfs - old_report.peak_dbfs) < 1.0


def test_acid_bass_keeps_its_pitch_and_its_decay():
    spec, notes = zv.voice_spec(_bp("acid bass"), "Acid")
    before = _without(_without(spec, "hpf", "highpass"), "drive_lp", "lowpass")
    play = [["C2", 100, 0.0, 0.5]]
    new = _measure(_render(spec, notes["cc_snapshot"], play, tail=0.8)[0], play)
    old = _measure(_render(before, notes["cc_snapshot"], play, tail=0.8)[0], play)
    assert abs(1200 * math.log2(new["pitch_hz"] / old["pitch_hz"])) < 3
    assert abs(new["cents_off"]) < 10
    assert new["decay_to_minus_20_db_ms"] == pytest.approx(old["decay_to_minus_20_db_ms"], rel=0.05)


@pytest.mark.parametrize("sound", SOUNDS)
def test_every_sound_still_renders_without_going_over_full_scale_inside(sound):
    play = [("C3", 100, 0.0, 0.25), ("E3", 90, 0.15, 0.25), ("G2", 110, 0.4, 0.2)]
    _, report, _ = zt.render_voice(sound, play, tail=0.3)
    assert report.over_full_scale == []


# ------------------------------------------------------------------------ 2. instant filters

@pytest.mark.parametrize("sound, want", [("acid bass", "instant"), ("pluck", "instant"), ("stab", "instant"),
                                         ("synth kick", "instant"), ("string pad", "smooth"), ("warm pad", "smooth"),
                                         ("brass", "smooth"), ("sweep pad", "smooth")])
def test_snappy_voices_move_their_filters_at_once_and_pads_glide(sound, want):
    patch, report, _ = zv.design_voice(_bp(sound), "T")
    filters = [m["id"] for m in report.modules if m["id"].startswith("flt")]
    assert filters and {_option(patch, report, f, "freq_change") for f in filters} == {want}


def test_a_filter_envelope_under_400_ms_alone_makes_a_voice_snappy():
    bp = {"voices": "poly", "osc1": {"wave": "saw", "level": 1.0},
          "filter": {"type": "lp24", "cutoff_hz": 500, "env_octaves": 2.0},
          "filter_env": {"attack_ms": 1, "decay_ms": 300, "sustain": 0.0, "release_ms": 100},
          "amp_env": {"attack_ms": 40, "decay_ms": 0, "sustain": 1.0, "release_ms": 200}}
    spec, notes = zv.voice_spec(bp, "T")
    assert {m["options"]["freq_change"] for m in spec["modules"] if m["id"].startswith("flt")} == {"instant"}
    assert any("instant" in line for line in notes["assumes"])
    bp["filter_env"]["decay_ms"] = 400
    spec, _ = zv.voice_spec(bp, "T")
    assert {m["options"]["freq_change"] for m in spec["modules"] if m["id"].startswith("flt")} == {"smooth"}


# ------------------------------------------------------------------------ 3. upsampling

@pytest.mark.parametrize("sound", ["saw lead", "reese bass", "acid bass", "sub bass", "zap"])
def test_mono_and_unison_oscillators_are_upsampled_in_the_file(sound):
    patch, report, notes = zv.design_voice(_bp(sound), "T")
    oscs = [m["id"] for m in report.modules if m["type"] == "Oscillator"]
    assert oscs and {_option(patch, report, o, "upsampling") for o in oscs} == {"2x"}
    assert any("upsampled" in line and "CPU" in line for line in notes["assumes"])


@pytest.mark.parametrize("sound", ["string pad", "warm pad", "pluck", "organ"])
def test_poly_oscillators_under_c6_are_not(sound):
    patch, report, notes = zv.design_voice(_bp(sound), "T")
    oscs = [m["id"] for m in report.modules if m["type"] == "Oscillator"]
    assert {_option(patch, report, o, "upsampling") for o in oscs} == {"none"}
    assert not any("upsampled" in line for line in notes["assumes"])


def test_a_poly_oscillator_that_reaches_past_c6_is_upsampled_alone():
    bp = {"voices": "poly", "osc1": {"wave": "saw", "level": 1.0},
          "osc2": {"wave": "square", "level": 0.5, "semitones": 19}, "filter": {"type": "lp12", "cutoff_hz": 3000},
          "pitch_env": {"semitones": 7, "decay_ms": 60, "to": "osc2"}}
    spec, _ = zv.voice_spec(bp, "T", voices=2)
    by_id = _ids(spec)
    assert by_id["osc0b"]["options"].get("upsampling") == "2x"           # 19 + 7 semitones over middle C
    assert "upsampling" not in by_id["osc0a"]["options"]
    bp["pitch_env"]["to"] = "osc1"
    spec, _ = zv.voice_spec(bp, "T", voices=2)
    assert "upsampling" not in _ids(spec)["osc0b"]["options"]           # 19 alone stays under C6


# ------------------------------------------------------------------------ 4. drive as a macro

def test_drive_is_a_macro_at_plus_14_db_with_a_7_khz_low_pass_after_it():
    patch, report, notes = zv.design_voice(_bp("acid bass"), "Acid")
    drive = next(m for m in report.macros if m["name"] == "Drive")
    assert [t["target"] for t in drive["targets"]] == ["drive.input_gain"]
    assert notes["cc_snapshot"][drive["cc"]] == round(14 / 32 * 127)
    assert drive["cc"] == max(m["cc"] for m in report.macros)            # last: no other macro's CC moved
    spec, _ = zv.voice_spec(_bp("acid bass"), "Acid")
    lp = _ids(spec)["drive_lp"]
    assert lp["params"]["frequency"] == "7000 Hz" and lp["options"]["lowpass_output"] == "on"
    assert ["drive.out", "drive_lp.in"] in [c[:2] for c in spec["connections"]]


def test_the_drive_macro_raises_the_harmonics_one_way():
    patch, report, notes = zv.design_voice(_bp("acid bass"), "Acid")
    cc = next(m["cc"] for m in report.macros if m["name"] == "Drive")
    play = [["C2", 100, 0.0, 0.6]]
    over = []
    for value in (0, 32, 64, 96, 127):
        audio, report_ = zt.render(patch, play, cc_snapshot={**notes["cc_snapshot"], cc: value}, tail=0.3)
        x = audio[int(0.05 * FS):int(0.5 * FS), 0]
        s = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
        f = np.fft.rfftfreq(len(x), 1 / FS)
        f0 = zj.note_hz(36)
        over.append(10 * math.log10(s[f > 1.5 * f0].sum() / s[(f > 0.8 * f0) & (f < 1.2 * f0)].sum()))
        assert report_.over_full_scale == []
    assert all(b > a for a, b in zip(over, over[1:])) and over[-1] - over[0] > 2


# ------------------------------------------------------------------------ 5. smoothed macros

def test_a_resonant_voice_smooths_its_cutoff_and_resonance_macros():
    _, report, _ = zv.design_voice(_bp("acid bass"), "Acid")                  # resonance 0.7
    smooth = {m["name"]: m.get("smooth") for m in report.macros}
    assert smooth["Cutoff"] and smooth["Resonance"] and smooth["Attack"] is None
    assert sum(m["type"] == "CV Filter" for m in report.modules) == 2
    _, report, _ = zv.design_voice(_bp("string pad"), "Pad")                  # resonance 0.05
    assert not any(m.get("smooth") for m in report.macros)


# ------------------------------------------------------------------------ 6. no hard sync

def test_sync_lead_is_refused_and_pointed_at_the_fm_voice():
    with pytest.raises(zd.DesignError, match="no hard sync") as e:
        zv.design_voice(_bp("sync lead"), "Sync")
    assert "FM" in str(e.value) and "zoia_fm" in str(e.value)


# ------------------------------------------------------------------------ the wave 1 and fix review leftovers

def test_the_cutoff_macro_brightens_one_way_on_saw_lead():
    """It turned over past CC 64 (centroid 524, 739, 918, 921, 810 Hz): its top was past 21 kHz at
    middle C, where the resonant peak had climbed off the saw's harmonics."""
    patch, report, notes = zv.design_voice(_bp("saw lead"), "Saw Lead")
    cc = next(m["cc"] for m in report.macros if m["name"] == "Cutoff")
    play = [["C4", 100, 0.05, 1.0]]
    centroids = []
    for value in zj.SWEEP_CCS:
        audio, _ = zt.render(patch, play, cc_snapshot={**notes["cc_snapshot"], cc: value}, seconds=1.3)
        centroids.append(_measure(audio, play)["centroid_hz"])
    assert all(b > a for a, b in zip(centroids, centroids[1:])), centroids


def test_the_cutoff_macro_tops_out_at_12_khz_at_the_root_of_its_test_phrase():
    spec, _ = zv.voice_spec(_bp("saw lead"), "T")
    top = next(m for m in spec["macros"] if m["name"] == "Cutoff")["to"][0]["to"]["knob"]
    flt = _bp("saw lead")["filter"]
    root = zv._register(*zv._library_family(_bp("saw lead")))
    at_root = zm.CURVES["freq"].from_knob(top + flt["key_track"] * (root - 21) / 120)
    assert at_root == pytest.approx(zv.CUTOFF_TOP_HZ, rel=1e-6)


def test_a_designed_value_outside_a_macros_range_widens_it_instead_of_holding_the_cc():
    bp = {"voices": "mono", "osc1": {"wave": "saw", "level": 1.0}, "filter": {"type": "lp12", "cutoff_hz": 800},
          "amp_env": {"attack_ms": 50000, "decay_ms": 0, "sustain": 1.0, "release_ms": 5}}
    spec, notes = zv.voice_spec(bp, "T")
    for name in ("Attack", "Release"):
        mac = next(m for m in spec["macros"] if m["name"] == name)
        lo, hi = mac["to"][0]["from"]["knob"], mac["to"][0]["to"]["knob"]
        want = zm.knob("time60", 50000 if name == "Attack" else 5)
        assert lo + notes["cc_snapshot"][mac["cc"]] / 127 * (hi - lo) == pytest.approx(want, abs=(hi - lo) / 254)


def test_the_skipped_ccs_come_from_the_compilers_reserved_list():
    assert zv.SKIP_CCS == {0, 32, 64} | set(zd.RESERVED_CCS)


@pytest.mark.parametrize("lfo, said", [({"to": "pitch", "depth": 3}, "no oscillator"),
                                       ({"to": "resonance", "depth": 0.5}, "not built"),
                                       ({"to": "width", "depth": 0.5}, "not a pulse")])
def test_an_lfo_that_is_skipped_is_not_added_as_a_module(lfo, said):
    noise_only = {"voices": "mono", "osc1": {"wave": "saw", "level": 0.0}, "noise": 1.0,
                  "filter": {"type": "bp", "cutoff_hz": 900}, "lfo2": {"shape": "sine", "hz": 1, **lfo}}
    spec, notes = zv.voice_spec(noise_only, "T")
    assert "lfo2" not in _ids(spec)
    assert any(said in line for line in notes["not_built"])


def test_a_second_pan_lfo_is_not_added_and_a_pwm_lfo_still_is():
    bp = {"voices": "mono", "osc1": {"wave": "pulse", "width": 0.5, "pwm": 0.4, "level": 1.0},
          "filter": {"type": "lp12", "cutoff_hz": 2000},
          "lfo1": {"shape": "sine", "hz": 1, "to": "width", "depth": 0.0},
          "lfo2": {"shape": "sine", "hz": 1, "to": "pan", "depth": 0.5}}
    spec, _ = zv.voice_spec(bp, "T")
    conns = {(c[0], c[1]): c[2] for c in spec["connections"] if len(c) > 2}
    assert conns[("lfo1.cv_out", "osc0a.duty_cycle")] == f"{0.4 * 0.45 * 100:.4f}%"   # the pwm amount, not depth 0
    second = {**bp, "lfo1": {"shape": "sine", "hz": 2, "to": "pan", "depth": 0.5}, "osc1": {"wave": "saw", "level": 1.0}}
    spec, notes = zv.voice_spec(second, "T")
    assert "lfo2" not in _ids(spec) and any("already pans" in line for line in notes["not_built"])


def test_an_amp_attack_under_2_ms_is_built_at_2_ms_and_said():
    spec, notes = zv.voice_spec(_bp("acid bass"), "Acid Bass")
    assert _bp("acid bass")["amp_env"]["attack_ms"] < zv.MIN_AMP_ATTACK_MS
    amp = _ids(spec)["amp0"]
    assert amp["params"]["attack"]["knob"] == pytest.approx(zm.knob("time60", zv.MIN_AMP_ATTACK_MS))
    assert any(line.startswith("amp attack 1 ms: built at 2 ms") for line in notes["not_built"])


# ------------------------------------------------------------- task 3.2: pads and one level

def _peak(audio, a, b):
    part = audio[int(a * FS):int(b * FS)]
    return 20 * math.log10(max(float(np.abs(part).max()), 1e-12))


@pytest.mark.parametrize("sound", ["warm pad", "string pad"])
def test_warm_pad_and_string_pad_build_paraphonic_with_five_voices_under_the_cpu_line(sound):
    """The brief asked for six or more. Two oscillators a voice cost 12.4 % (an Oscillator is
    6 %), so five is the most under zoia_design.CPU_WARN: six read 85 %."""
    patch, report, notes = zv.design_voice(_bp(sound), sound.title())
    assert notes["paraphonic"] and notes["voices"] >= 5
    assert report.cpu <= zd.CPU_WARN
    ids = {m["id"] for m in report.modules}
    assert "flt" in ids and "flt0" not in ids                       # one filter, shared
    if _bp(sound)["filter"].get("env_octaves"):                      # its envelope can't follow each note
        assert any("per note" in line for line in notes["not_built"])


def test_a_pluck_whose_filter_envelope_shapes_each_note_keeps_a_filter_per_voice():
    _, _, notes = zv.design_voice(_bp("pluck"), "Pluck")
    assert not notes["paraphonic"]


def test_a_bell_with_sustain_0_is_struck_not_a_pad_and_keeps_a_filter_per_voice():
    assert not zv.is_pad(_bp("bell"))
    _, _, notes = zv.design_voice(_bp("bell"), "Bell")
    assert not notes["paraphonic"]


def test_a_chord_change_leaves_the_first_chords_tail_sounding_300_ms_into_the_second():
    """Two three-note chords on five voices: the sixth note takes one released voice, the
    other two of the first chord ring on through their release."""
    patch, report, notes = zv.design_voice(_bp("string pad"), "String Pad")
    first = [[n, 100, 0.0, 1.0] for n in (48, 52, 55)]         # C3 E3 G3
    second = [[n, 100, 1.0, 1.0] for n in (50, 53, 57)]        # D3 F3 A3
    both, _ = zt.render(patch, first + second, cc_snapshot=notes["cc_snapshot"], seconds=2.0)
    alone, _ = zt.render(patch, first, cc_snapshot=notes["cc_snapshot"], seconds=2.0)
    window = slice(int(1.25 * FS), int(1.35 * FS))

    def at(audio, note):
        x = audio[window, 0] * np.hanning(window.stop - window.start)
        s = np.abs(np.fft.rfft(x, 1 << 16))
        f = np.fft.rfftfreq(1 << 16, 1 / FS)
        hz = zj.note_hz(note)
        return float(s[np.abs(f - hz) < 0.02 * hz].max())
    kept = [n for n in (48, 52, 55) if at(both, n) > 0.5 * at(alone, n)]
    assert len(kept) >= 2, kept


def test_a_delay_that_does_not_fit_goes_before_a_voice_does():
    bp = _bp("sweep pad")
    assert (bp.get("fx") or {}).get("delay")
    _, report, notes = zv.design_voice(bp, "Sweep Pad")
    without = {**bp, "fx": {k: v for k, v in bp["fx"].items() if k != "delay"}}
    _, _, notes_without = zv.design_voice(without, "Sweep Pad")
    assert "delay" not in {m["id"] for m in report.modules}
    assert any(line.startswith("delay: left out") and "REAPER" in line for line in notes["not_built"])
    assert notes["voices"] == notes_without["voices"]


@pytest.mark.parametrize("sound", SOUNDS)
def test_every_library_sound_keeps_the_builder_contract(sound):
    _, _, notes = zv.design_voice(_bp(sound), sound.title())
    assert notes["kind"] == "subtractive"
    assert notes["play"] and notes["check"]["how"]
    assert {k.split("@")[0] for k in notes["check"] if k != "how"} <= set(zj.MEASURE_NAMES)
    assert any("level" in line for line in notes["assumes"])


@pytest.mark.parametrize("sound", SOUNDS)
def test_every_library_sounds_first_note_peaks_at_the_target_and_nothing_passes_full_scale(sound):
    """Within 1 dB of zoia_judge.TARGET_PEAK_DBFS, or of the lower target its notes give (a
    chord in play that would pass -3 dBFS lowers it, and says so)."""
    patch, report, notes = zv.design_voice(_bp(sound), sound.title())
    target = notes["level"]["target_dbfs"]
    if target < zj.TARGET_PEAK_DBFS - 0.01:
        assert any(line.startswith("the level target") for line in notes["not_built"])
    audio, twin = zt.render(patch, notes["play"], cc_snapshot=notes["cc_snapshot"], clip=False)
    assert abs(zj.level_db(audio, FS, notes["play"]) - target) <= 1.0
    assert twin.over_full_scale == []
    assert 20 * math.log10(float(np.abs(audio).max())) < zv.CHORD_CEILING_DBFS


def test_the_level_renders_only_the_first_note_and_a_chord():
    _, _, notes = zv.design_voice(_bp("warm pad"), "Warm Pad")
    total = max(p[2] + p[3] for p in notes["play"])
    assert notes["level"]["rendered_s"] < total
