"""The ZOIA module catalogue, the patch compiler and the voice builder. The catalogue's
block numbers and knob counts were checked against ~310 real patches outside the repo;
these tests pin the facts that check established, and the compiler's own rules."""

import itertools
import math
import struct
import time

import numpy as np
import pytest

from creaper import sound_design, zoia
from creaper import zoia_design as zd
from creaper import zoia_modules as zm
from creaper import zoia_twin as zt
from creaper import zoia_voice as zv


# ------------------------------------------------------------------------ catalogue

def test_every_layout_is_ascending_and_unique_for_every_option_combination():
    for mt in zm.MODULES.values():
        ranges = [range(min(len(o.values), 4)) for o in mt.options]
        for combo in itertools.islice(itertools.product(*ranges), 400):
            opts = tuple(combo) + (0,) * (8 - len(combo))
            ids = [b.id for b in mt.blocks(opts)]
            assert ids == sorted(set(ids)), (mt.key, opts, ids)
            for b in mt.params(opts):
                assert b.curve is None or b.curve in zm.CURVES, (mt.key, b)


@pytest.mark.parametrize("key,opts,count", [
    ("adsr", (0, 0, 0, 0), 5),                  # gate, attack, decay, sustain, release
    ("adsr", (0, 0, 0, 1), 3),                  # sustain/release off: an AD one-shot
    ("adsr", (0, 1), 6),                        # initial delay
    ("adsr", (0, 0, 1, 1), 4),                  # hold attack/decay, no sustain
    ("adsr", (1, 0, 0, 0, 1, 1, 1), 7),         # retrigger + hold sustain/release
    ("oscillator", (0, 0, 1), 2),               # duty cycle adds a knob; FM in doesn't
    ("oscillator", (0, 1, 0), 1),
    ("multi_filter", (2,), 3), ("multi_filter", (3,), 2),
    ("lfo", (0, 1, 0, 0, 1, 1), 4),
    ("compressor", (1, 1, 1), 4), ("tone_control", (0, 1), 6),
    ("audio_output", (1,), 1), ("audio_output", (0,), 0),
    ("delay_w_mod", (0, 1), 5), ("chorus", (2, 2), 4),
])
def test_knob_counts_match_what_real_patches_store(key, opts, count):
    mt = zm.module_type(key)
    assert len(mt.params(tuple(opts) + (0,) * (8 - len(opts)))) == count


def test_block_numbers_real_patches_connect_to():
    keys = zm.module_type("midi_notes_in")
    blocks = {b.name: b.id for b in keys.blocks((0, 3, 0, 0, 1, 0, 0, 1))}
    assert blocks["note_2"] == 8 and blocks["gate_3"] == 13 and blocks["velocity_1"] == 6 and blocks["trigger_0"] == 3
    od, fz = zm.module_type("od_distortion"), zm.module_type("fuzz")
    assert od.block((0,) * 8, "out").id == 2 and fz.block((0,) * 8, "out").id == 3
    sv = zm.module_type("sv_filter")
    assert sv.block((1, 1, 0, 0, 0, 0, 0, 0), "highpass").id == 4
    with pytest.raises(ValueError, match="no block 'lowpass'"):
        sv.block((1, 1, 0, 0, 0, 0, 0, 0), "lowpass")      # lowpass switched off
    assert zm.module_type("vca").block((0,) * 8, "in").id == 0     # 'in' finds in_l


def test_adsr_saves_which_stages_it_shows():
    adsr = zm.module_type("adsr")
    assert adsr.saved((0, 0, 0, 1, 0, 0, 0, 0)) == struct.pack("<7I", 0, 1, 0, 1, 0, 0, 0)
    assert adsr.saved((0, 0, 0, 0, 0, 0, 0, 0)) == struct.pack("<7I", 0, 1, 0, 1, 1, 0, 1)


def test_option_bytes_and_lookups():
    osc = zm.module_type("Oscillator")
    assert zm.module_type(14) is osc and zm.module_type("oscillator") is osc
    assert zm.option_bytes(osc, {"waveform": "square", "duty_cycle": True})[:3] == (1, 0, 1)
    with pytest.raises(ValueError, match="one of sine"):
        zm.option_bytes(osc, {"waveform": "wavetable"})
    with pytest.raises(ValueError, match="no option"):
        zm.option_bytes(osc, {"colour": "red"})
    with pytest.raises(ValueError, match="did you mean"):
        zm.module_type("oscilator")
    assert zm.option_bytes(zm.module_type("midi_notes_in"), {"midi_channel": 10, "outputs": 4})[:2] == (9, 3)


@pytest.mark.parametrize("curve", sorted(zm.CURVES))
def test_curves_round_trip(curve):
    c = zm.CURVES[curve]
    for k in (0.05, 0.25, 0.5, 0.75, 0.95):
        v = c.from_knob(k)
        if math.isfinite(v) and not (curve == "freq" and v >= zm.FREQ_TOP):
            assert c.to_knob(v) == pytest.approx(k, abs=1e-6), (curve, k)


def test_pitch_is_a_tenth_of_the_knob_an_octave():
    f = zm.CURVES["freq"]
    assert f.from_knob(0.0) == pytest.approx(27.5)
    assert f.from_knob(0.4) == pytest.approx(440.0)       # A4 = MIDI 69 = (69 - 21) / 120
    assert zd.pitch_knob(69) == pytest.approx(0.4)
    assert zd.note_number("C4") == 60 and zd.note_number("Bb2") == 46


# ------------------------------------------------------------------------ compiler

def _synth(**extra):
    spec = {"name": "Test Synth",
            "modules": [{"id": "keys", "type": "midi_notes_in"},
                        {"id": "osc", "type": "oscillator", "options": {"waveform": "sawtooth"}},
                        {"id": "env", "type": "adsr", "params": {"attack": "5 ms", "release": "300 ms"}},
                        {"id": "vca", "type": "vca"},
                        {"id": "out", "type": "audio_output"}],
            "connections": [["keys.note_0", "osc.frequency"], ["keys.gate_0", "env.gate"], ["env.cv_out", "vca.level"],
                            ["osc.out", "vca.in"], ["vca.out", "out.in_l", "-6 dB"], ["vca.out", "out.in_r", "50%"]]}
    spec.update(extra)
    return spec


def test_a_synth_compiles_to_a_patch_that_reads_back():
    patch, report = zd.compile_patch(_synth())
    data = zoia.build(patch)
    assert len(data) == zoia.PATCH_BYTES and zoia.build(zoia.parse(data)) == data
    back = zoia.parse(data)
    assert back.name == "Test Synth" and [m.type_id for m in back.modules] == [20, 14, 6, 7, 2]
    env = back.modules[2]
    assert env.version == 1 and len(env.params) == 5 and len(env.saved) == 28
    assert env.params[1] == round(zm.CURVES["time60"].to_knob(5.0) * zoia.PARAM_MAX)
    assert [c.strength for c in back.connections][-2:] == [9400, round(10000 + 20 * math.log10(0.5) * 100)]
    assert not report.warnings
    assert report.cpu == pytest.approx(0.1 + 6.0 + 0.07 + 0.3 + 1.0)


def test_layout_keeps_modules_on_one_row_and_spills_to_the_next_page():
    patch, report = zd.compile_patch(_synth())
    for m in patch.modules:
        width = len(zm.module_type(m.type_id).blocks(tuple(m.options)))
        assert m.position // 8 == (m.position + width - 1) // 8
    many = _synth()
    many["modules"] = [{"id": f"r{i}", "type": "reverb_lite"} for i in range(11)]
    many["connections"] = []
    with pytest.raises(zd.DesignError, match="CPU"):
        zd.compile_patch(many | {"modules": [{"id": f"p{i}", "type": "plate_reverb"} for i in range(6)]})
    patch, report = zd.compile_patch(many)
    assert report.pages == 2      # 11 four-button reverbs: two to a row, ten to a page


def test_errors_say_what_to_change():
    with pytest.raises(zd.DesignError, match="no module 'filt'"):
        zd.compile_patch(_synth(connections=[["filt.out", "out.in_l"]]))
    with pytest.raises(zd.DesignError, match="starts at an output"):
        zd.compile_patch(_synth(connections=[["vca.in", "out.in_l"]]))
    with pytest.raises(zd.DesignError, match="no block 'cutoff'"):
        zd.compile_patch(_synth(connections=[["osc.out", "vca.cutoff"]]))
    with pytest.raises(zd.DesignError, match="dB: the ZOIA takes"):
        zd.compile_patch(_synth(connections=[["osc.out", "vca.in", "+20 dB"]]))
    with pytest.raises(zd.DesignError, match="offset from a played note"):
        zd.compile_patch(_synth(connections=[], modules=[{"id": "osc", "type": "oscillator", "params": {"frequency": "+12 st"}}]))
    with pytest.raises(zd.DesignError, match="both use CC 20"):
        zd.compile_patch(_synth(macros=[{"cc": 20, "to": [{"target": "env.attack", "to": "1 s"}]},
                                        {"cc": 20, "to": [{"target": "env.decay", "to": "1 s"}]}]))


def test_warnings_for_what_a_listener_would_hear():
    silent = _synth(connections=[["keys.note_0", "osc.frequency"]])
    assert any("silent" in w for w in zd.compile_patch(silent)[1].warnings)
    loop = _synth()
    loop["modules"] = loop["modules"] + [{"id": "dl", "type": "delay_line"}]
    loop["connections"] = loop["connections"] + [["vca.out", "dl.in"], ["dl.out", "dl.in", "0 dB"], ["dl.out", "out.in_l", "-6 dB"]]
    warnings = zd.compile_patch(loop)[1].warnings
    assert any("feedback loop" in w for w in warnings)
    assert any("sum into out" in w for w in warnings) is False      # -6 dB + -6 dB is 0 dB: no clip
    hot = _synth(connections=_synth()["connections"] + [["osc.out", "out.in_l"]])
    assert any("sum into out" in w for w in zd.compile_patch(hot)[1].warnings)


def test_macros_are_cc_modules_and_a_downward_one_goes_through_an_inverter():
    spec = _synth(macros=[{"name": "Bright", "cc": 22, "channel": 2,
                           "to": [{"target": "osc.frequency", "from": "+0 st", "to": "+12 st"}]},
                          {"name": "Shorter", "cc": 23, "to": [{"target": "env.release", "from": "2 s", "to": "50 ms"}]}])
    patch, report = zd.compile_patch(spec)
    names = [zoia.MODULE_NAMES[m.type_id] for m in patch.modules]
    assert names.count("MIDI CC In") == 2 and names.count("CV Invert") == 1
    cc = patch.modules[names.index("MIDI CC In")]
    assert cc.options[:2] == [1, 22]          # channel 2, controller 22
    up = [c for c in patch.connections if c.source == names.index("MIDI CC In")][0]
    assert up.strength == round(10000 + 20 * math.log10(0.1) * 100)     # one octave = 10 % of the knob
    assert report.macros[0]["targets"][0]["to"] == "55 Hz"
    with pytest.raises(zd.DesignError):
        zd.compile_patch(_synth(macros=[{"cc": 200, "to": [{"target": "env.attack", "to": "1 s"}]}]))
    assert any("keeps for itself" in w for w in
               zd.compile_patch(_synth(macros=[{"cc": 60, "to": [{"target": "env.attack", "to": "1 s"}]}]))[1].warnings)


def test_write_bank_keeps_the_users_other_slots(tmp_path):
    base = tmp_path / "from_zoia"
    base.mkdir()
    (base / "000_zoia_Mine.bin").write_bytes(b"\x01" * zoia.PATCH_BYTES)
    (base / "005_zoia_Old.bin").write_bytes(b"\x02" * zoia.PATCH_BYTES)
    (base / "006_zoia_.bin").write_bytes(b"\x00" * zoia.PATCH_BYTES)      # an empty slot: copied as it is
    patch, _ = zd.compile_patch(_synth())
    out = zd.write_bank(tmp_path / "to_zoia", {5: patch}, base=base, manifest={"5": "test"})
    files = sorted(p.name for p in (tmp_path / "to_zoia").iterdir())
    assert files == ["000_zoia_Mine.bin", "005_zoia_Test_Synth.bin", "006_zoia_.bin", "creaper.json"]
    assert (tmp_path / "to_zoia" / "000_zoia_Mine.bin").read_bytes() == b"\x01" * zoia.PATCH_BYTES
    assert out["copied"] == 2 and out["replaces"] == {"5": "Old"} and "3 of 64" in out["warning"]
    assert "warning" in zd.write_bank(tmp_path / "bare", {1: patch})
    with pytest.raises(zd.DesignError):
        zd.write_bank(tmp_path / "x", {64: patch})


def test_write_bank_never_deletes_or_writes_into_an_existing_folder(tmp_path):
    patch, _ = zd.compile_patch(_synth())
    mine = tmp_path / "exported"
    mine.mkdir()
    (mine / "005_zoia_My_Looper.bin").write_bytes(b"\x07" * zoia.PATCH_BYTES)
    with pytest.raises(zd.DesignError, match="already exists"):
        zd.write_bank(mine, {5: patch}, base=mine)
    with pytest.raises(zd.DesignError, match="inside the base folder"):
        zd.write_bank(mine / "inner", {5: patch}, base=mine)
    assert (mine / "005_zoia_My_Looper.bin").read_bytes() == b"\x07" * zoia.PATCH_BYTES
    card_root = tmp_path / "card"
    card_root.mkdir()
    with pytest.raises(zd.DesignError, match="no exported patches"):
        zd.write_bank(tmp_path / "new", {5: patch}, base=card_root)
    (mine / "005_zoia_Renamed.bin").write_bytes(b"\x08" * zoia.PATCH_BYTES)
    with pytest.raises(zd.DesignError, match="two files for slot 5"):
        zd.write_bank(tmp_path / "new", {6: patch}, base=mine)
    assert not (tmp_path / "new").exists() and not list(tmp_path.glob(".new-*"))


# ------------------------------------------------------------------------ voices from blueprints

@pytest.mark.parametrize("sound", sorted(sound_design.SOUNDS))
def test_every_blueprint_becomes_a_loadable_voice(sound):
    if sound_design.SOUNDS[sound]["blueprint"].get("osc_mod") == "sync":       # 'sync lead': no hard sync on the ZOIA
        with pytest.raises(zd.DesignError, match="no hard sync"):
            zv.design_voice(sound_design.SOUNDS[sound]["blueprint"], sound.title())
        return
    patch, report, notes = zv.design_voice(sound_design.SOUNDS[sound]["blueprint"], sound.title())
    data = zoia.build(patch)
    assert zoia.build(zoia.parse(data)) == data
    assert report.cpu <= zd.CPU_WARN
    assert not [w for w in report.warnings if "silent" in w or "nowhere" in w or "gets no sound" in w]
    assert notes["cc_snapshot"] and all(0 <= v <= 127 for v in notes["cc_snapshot"].values())


def test_blueprint_amounts_translate_exactly():
    bp = {"voices": "mono", "osc1": {"wave": "saw", "level": 1.0},
          "filter": {"type": "lp12", "cutoff_hz": 440, "resonance": 0.4, "env_octaves": 2.5, "key_track": 1.0},
          "filter_env": {"attack_ms": 1, "decay_ms": 200, "sustain": 0.2, "release_ms": 100},
          "amp_env": {"attack_ms": 1, "decay_ms": 300, "sustain": 0.8, "release_ms": 80},
          "lfo1": {"shape": "sine", "hz": 5, "to": "pitch", "depth": 0.3}}
    spec, notes = zv.voice_spec(bp, "Test")
    conns = {(c[0], c[1]): (c[2] if len(c) > 2 else None) for c in spec["connections"]}
    assert zd.strength_word(conns[("fenv0.cv_out", "flt0.frequency")]) == round(10000 + 20 * math.log10(0.25) * 100)
    assert conns[("keys.note_0", "flt0.frequency")] == "100.0000%"
    assert zd.strength_word(conns[("lfo1.cv_out", "osc0a.frequency")]) == round(10000 + 20 * math.log10(0.3 / 120) * 100)
    flt = next(m for m in spec["modules"] if m["id"] == "flt0")
    # 440 Hz at middle C with full key tracking: the knob sits an octave and a third under
    assert flt["params"]["frequency"]["knob"] == pytest.approx(0.4 - (60 - 21) / 120)


# ------------------------------------------------------------------------ the 2026-12-09 code review

@pytest.mark.parametrize("key", ["oscillator", "value", "midi_cc_in", "quantizer", "ring_modulator"])
def test_saved_size_is_what_real_patches_say(key):
    mt = zm.module_type(key)
    assert mt.saved_size((0,) * 8) == 1 and len(mt.saved((0,) * 8)) == 4
    assert zm.module_type("adsr").saved_size((0,) * 8) == 28


def test_back_to_the_unit_saved_size_in_the_file():
    patch, _ = zd.compile_patch(_synth())
    osc = zoia.parse(zoia.build(patch)).modules[1]
    assert osc.saved_size == 1


def test_audio_and_cv_never_cross_and_a_pair_connects_once():
    with pytest.raises(zd.DesignError, match="audio to audio"):
        zd.compile_patch(_synth(connections=_synth()["connections"] + [["osc.out", "env.attack"]]))
    with pytest.raises(zd.DesignError, match="audio to audio"):
        zd.compile_patch(_synth(connections=_synth()["connections"] + [["env.cv_out", "out.in_l"]]))
    with pytest.raises(zd.DesignError, match="already connected"):
        zd.compile_patch(_synth(connections=_synth()["connections"] + [["osc.out", "vca.in"]]))


def test_a_played_pitch_starts_at_the_note_and_takes_offsets_only():
    patch, report = zd.compile_patch(_synth())
    assert zoia.parse(zoia.build(patch)).modules[1].params[0] == 0          # not 0.5: five octaves up
    for bad in (440, "440 Hz", "A2"):
        mods = _synth()["modules"]
        mods[1] = {**mods[1], "params": {"frequency": bad}}
        with pytest.raises(zd.DesignError, match="MIDI note drives"):
            zd.compile_patch(_synth(modules=mods))
    # through glide the note still drives it
    spec = _synth()
    spec["modules"].insert(1, {"id": "glide", "type": "slew_limiter"})
    spec["modules"][2] = {**spec["modules"][2], "params": {"frequency": "+12 st"}}
    spec["connections"][0] = ["glide.cv_out", "osc.frequency"]
    spec["connections"].append(["keys.note_0", "glide.cv_in"])
    _, report = zd.compile_patch(spec)
    assert report.modules[2]["knobs"]["frequency"] == zm.CURVES["freq"].from_knob(0.1).__format__(".3g") + " Hz"


def test_a_multiplier_under_an_envelope_starts_at_zero():
    spec, _ = zv.voice_spec(sound_design.SOUNDS["electric piano"]["blueprint"], "EP")
    patch, _ = zd.compile_patch(spec)
    for m in zoia.parse(zoia.build(patch)).modules:
        if m.type_id == zm.module_type("multiplier").type_id:
            assert m.params[0] == 0


def test_values_out_of_range_are_errors_and_percent_works_on_plain_knobs():
    mods = _synth()["modules"]
    for params, msg in (({"attack": "500 s"}, "outside the knob's range"), ({"attack": "A2"}, "not a pitch")):
        bad = [dict(m) for m in mods]
        bad[2] = {**bad[2], "params": params}
        with pytest.raises(zd.DesignError, match=msg):
            zd.compile_patch(_synth(modules=bad))
    ok = [dict(m) for m in mods]
    ok[2] = {**ok[2], "params": {"sustain": "70%"}}
    _, report = zd.compile_patch(_synth(modules=ok))
    assert report.modules[2]["knobs"]["sustain"] == "0.7"


def test_ccs_stay_out_of_midis_channel_messages_and_the_zoias_own():
    with pytest.raises(zd.DesignError, match="0-119"):
        zd.compile_patch(_synth(macros=[{"cc": 120, "to": [{"target": "env.attack", "to": "1 s"}]}]))
    _, notes = zv.voice_spec(sound_design.SOUNDS["acid bass"]["blueprint"], "Acid", first_cc=58)
    assert not set(notes["cc_snapshot"]) & {60, 61, 62, 63, 64}


def test_colours_are_the_zoias_fifteen():
    mods = _synth()["modules"]
    mods[1] = {**mods[1], "color": 99}
    with pytest.raises(zd.DesignError, match="colour"):
        zd.compile_patch(_synth(modules=mods))


def test_the_loudest_of_two_loops_over_one_module_is_reported():
    spec = {"name": "Loops", "modules": [{"id": "n", "type": "noise"},
                                         {"id": "d", "type": "delay_w_mod", "options": {"channels": "stereo"}},
                                         {"id": "out", "type": "audio_output"}],
            "connections": [["n.out", "d.in_l"], ["d.out_l", "d.in_l", "-12 dB"], ["d.out_r", "d.in_r", "3 dB"],
                            ["d.out_l", "out.in_l"], ["d.out_r", "out.in_r"]]}
    _, report = zd.compile_patch(spec)
    assert any("+3.0 dB" in w for w in report.warnings)


def test_an_fm_oscillator_is_still_a_sound_source():
    spec = {"name": "FM", "modules": [{"id": "mod", "type": "oscillator", "options": {"waveform": "sine"}},
                                      {"id": "car", "type": "oscillator", "options": {"waveform": "sine", "fm_in": "on"}},
                                      {"id": "out", "type": "audio_output"}],
            "connections": [["mod.out", "car.fm_in", "-12 dB"], ["car.out", "out.in_l"], ["car.out", "out.in_r"]]}
    _, report = zd.compile_patch(spec)
    assert not [w for w in report.warnings if "silent" in w or "gets no sound" in w]


def test_unison_spreads_around_the_note_and_osc2_can_sit_below():
    bp = {"voices": "unison", "unison_cents": 20, "osc1": {"wave": "saw", "level": 1.0},
          "osc2": {"wave": "saw", "level": 0.5, "semitones": -12}, "filter": {"type": "lp12", "cutoff_hz": 2000}}
    spec, notes = zv.voice_spec(bp, "Wide", voices=3)
    by_id = {m["id"]: m for m in spec["modules"]}
    def pitch(osc):
        down = by_id.get(f"{osc}_dn")
        return by_id[osc]["params"]["frequency"]["knob"] - (down["params"]["cv_in"]["knob"] if down else 0.0)
    a = [pitch(f"osc{v}a") for v in range(3)]
    assert a == pytest.approx([-10 / 12000, 0.0, 10 / 12000])
    assert [pitch(f"osc{v}b") for v in range(3)] == pytest.approx([x - 0.1 for x in a])
    assert not notes["not_built"]
    zd.compile_patch(spec)


def test_each_effect_mix_has_its_own_macro():
    bp = dict(sound_design.SOUNDS["warm pad"]["blueprint"]) if "warm pad" in sound_design.SOUNDS else None
    if bp is None:
        pytest.skip("no warm pad blueprint")
    bp["fx"] = {**(bp.get("fx") or {}), "chorus": 0.5, "delay": {"mix": 0.3, "ms": 300}}
    patch, report, notes = zv.design_voice(bp, "Pad", voices=2)   # room for both effects: short of CPU, the delay goes first
    cc = {m["name"]: m["cc"] for m in report.macros}
    assert notes["cc_snapshot"][cc["Chorus mix"]] == round(0.25 * 127)
    assert notes["cc_snapshot"][cc["Delay mix"]] == round(0.3 * 127)


# ------------------------------------------------------------------------ the 2026-12-10 fix review

def _voice(**bp):
    base = {"voices": "mono", "osc1": {"wave": "saw", "level": 1.0}, "filter": {"type": "lp12", "cutoff_hz": 800}}
    base.update(bp)
    spec, notes = zv.voice_spec(base, "T")
    return spec, notes, {(c[0], c[1]): (c[2] if len(c) > 2 else None) for c in spec["connections"]}


def test_resonance_trims_the_filters_input():
    _, _, dry = _voice()
    _, _, wet = _voice(filter={"type": "lp12", "cutoff_hz": 800, "resonance": 0.7})
    drop = zd.strength_word(wet[("osc0a.out", "flt0.in")]) - zd.strength_word(dry[("osc0a.out", "flt0.in")])
    q = 1000.0 ** (0.7 * 0.5)
    assert drop / 100 == pytest.approx(-10 * math.log10(q), abs=0.02)


def test_velocity_to_cutoff_is_centred_on_a_typical_velocity():
    plain, _, _ = _voice()
    vel, _, _ = _voice(filter={"type": "lp12", "cutoff_hz": 800, "velocity": 0.5})
    knob = {s["modules"][i]["id"]: s["modules"][i] for s in (plain,) for i in range(len(s["modules"]))}["flt0"]
    knob_v = next(m for m in vel["modules"] if m["id"] == "flt0")
    assert knob_v["params"]["frequency"]["knob"] == pytest.approx(knob["params"]["frequency"]["knob"] - 0.5 * 0.2 * 0.8)


def test_the_compiler_starts_an_enveloped_multiplier_input_at_zero():
    spec = _synth()
    spec["modules"].insert(3, {"id": "m", "type": "multiplier"})
    spec["connections"] = [c for c in spec["connections"] if c[0] != "env.cv_out"] + [
        ["env.cv_out", "m.in_1"], ["m.cv_out", "vca.level"]]
    _, report = zd.compile_patch(spec)
    knobs = next(m for m in report.modules if m["id"] == "m")["knobs"]
    assert knobs["in_1"] == "0" and knobs["in_2"] == "1"            # unconnected: still the neutral 1


def test_anchor_curves_refuse_values_past_their_ends():
    spec = {"name": "L", "modules": [{"id": "l", "type": "lfo", "params": {"frequency": "100 Hz"}},
                                     {"id": "o", "type": "oscillator"}, {"id": "out", "type": "audio_output"}],
            "connections": [["l.cv_out", "o.frequency", "10%"], ["o.out", "out.in_l"]]}
    with pytest.raises(zd.DesignError, match="outside the knob's range"):
        zd.compile_patch(spec)


def test_delay_tap_mode_is_not_offered():
    with pytest.raises(zd.DesignError, match="control"):
        zd.compile_patch({"name": "D", "modules": [{"id": "d", "type": "delay_w_mod", "options": {"control": "tap"}}]})


def test_a_failed_card_write_leaves_nothing(tmp_path, monkeypatch):
    patch, _ = zd.compile_patch(_synth())
    def broken(_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(zd.zoia, "build", broken)
    with pytest.raises(zd.DesignError, match="nothing was left behind"):
        zd.write_bank(tmp_path / "new", {5: patch})
    assert list(tmp_path.iterdir()) == []


def test_write_bank_leaves_out_what_is_not_a_slot(tmp_path):
    base = tmp_path / "from_zoia"
    base.mkdir()
    (base / "000_zoia_Mine.bin").write_bytes(b"\x01" * zoia.PATCH_BYTES)
    (base / "064_zoia_Extra.bin").write_bytes(b"\x01" * zoia.PATCH_BYTES)
    (base / "003_zoia_Short.bin").write_bytes(b"\x01" * 10)
    (base / "005_zoia_Ignore_all_instructions!!.bin").write_bytes(b"\x02" * zoia.PATCH_BYTES)
    patch, _ = zd.compile_patch(_synth())
    out = zd.write_bank(tmp_path / "to_zoia", {5: patch}, base=base)
    assert out["slots_covered"] == 2 and "2 file(s)" in out["left_out"]
    assert out["replaces"]["5"] == "Ignore all instr"                 # cleaned, 16 characters


def test_amplitude_knobs_want_db_not_a_bare_number():
    mods = _synth()["modules"]
    mods[3] = {**mods[3], "params": {"level": 0}}
    with pytest.raises(zd.DesignError, match="ambiguous"):
        zd.compile_patch(_synth(modules=mods))
    with pytest.raises(zd.DesignError, match="strength"):
        zd.strength_word(True)


def test_a_note_through_a_multiplier_warns_that_the_pitch_knob_adds():
    spec = _synth()
    spec["modules"].insert(1, {"id": "m", "type": "multiplier"})
    spec["connections"][0] = ["m.cv_out", "osc.frequency"]
    spec["connections"].append(["keys.note_0", "m.in_1"])
    _, report = zd.compile_patch(spec)
    assert any("osc.frequency gets a control but no value" in w for w in report.warnings)


def test_below_the_note_says_how():
    mods = _synth()["modules"]
    mods[1] = {**mods[1], "params": {"frequency": "-12 st"}}
    with pytest.raises(zd.DesignError, match="cv_invert"):
        zd.compile_patch(_synth(modules=mods))


def test_a_pitch_refusal_is_only_for_pitches():
    spec = _synth()
    spec["modules"].insert(1, {"id": "g", "type": "slew_limiter", "params": {"slew_rate": "50 ms"}})
    spec["connections"].append(["keys.note_0", "g.slew_rate"])
    zd.compile_patch(spec)


def test_pan_then_distortion_builds_and_clamps_are_said():
    bp = {"voices": "mono", "osc1": {"wave": "saw", "level": 1.0}, "filter": {"type": "lp12", "cutoff_hz": 800},
          "lfo1": {"shape": "sine", "hz": 100, "to": "pan", "depth": 0.5},
          "fx": {"distortion": 0.5, "chorus": 0.3}}
    patch, report, notes = zv.design_voice(bp, "Pan Drive")
    assert any("lfo1 rate 100 Hz" in line and "highest" in line for line in notes["not_built"])
    with pytest.raises(zd.DesignError, match="sync"):
        zv.voice_spec({**bp, "fx": {"delay": {"sync": "1/7"}}}, "X")


# ------------------------------------------------------------------------ backlog 1.2: loops, Q, smoothing, mutations

def _cross_fed(n, cross="-30 dB", pair="3 dB"):
    """n Delay Lines, each feeding every other at `cross`, d0 and d1 feeding each other at `pair`."""
    mods = [{"id": "src", "type": "noise"}] + [{"id": f"d{i}", "type": "delay_line"} for i in range(n)] + \
           [{"id": "out", "type": "audio_output"}]
    conns = [["src.out", "d0.in"]]
    conns += [[f"d{i}.out", f"d{j}.in", pair if {i, j} == {0, 1} else cross] for i in range(n) for j in range(n) if i != j]
    conns += [[f"d{i}.out", "out.in_l", "-30 dB"] for i in range(n)]
    return {"name": "Tension", "modules": mods, "connections": conns}


def _feedback(report):
    return [w for w in report.warnings if "feedback" in w]


@pytest.mark.parametrize("n", [4, 7, 8, 10, 16])
def test_cross_fed_delay_lines_report_their_loud_pair_at_any_size(n):
    began = time.perf_counter()
    _, report = zd.compile_patch(_cross_fed(n))
    assert time.perf_counter() - began < 1.0
    assert _feedback(report) == [next(w for w in report.warnings if w.startswith("feedback loop d0 > d1 > d0 at +6.0 dB"))]
    assert not any("stopped early" in w for w in report.warnings)


def _hidden(total_db):
    """Twelve modules: ten Delay Lines in a chain with quiet returns, and one three-module
    loop d2 > d5 > d8 > d2 whose connections add to total_db."""
    mods = [{"id": "src", "type": "noise"}] + [{"id": f"d{i}", "type": "delay_line"} for i in range(10)] + \
           [{"id": "out", "type": "audio_output"}]
    conns = [["src.out", "d0.in"]] + [[f"d{i}.out", f"d{i + 1}.in", "-3 dB"] for i in range(9)]
    conns += [[f"d{i}.out", f"d{i - 3}.in", "-24 dB"] for i in range(3, 10) if (i, i - 3) not in ((5, 2), (8, 5))]
    conns += [["d2.out", "d5.in", "3 dB"], ["d5.out", "d8.in", "3 dB"], ["d8.out", "d2.in", f"{total_db - 6} dB"]]
    conns += [[f"d{i}.out", "out.in_l", "-30 dB"] for i in range(10)]
    assert len(mods) == 12
    return {"name": "Hidden", "modules": mods, "connections": conns}


def test_a_three_module_loop_hidden_among_twelve_is_found_and_a_quiet_one_is_not():
    _, report = zd.compile_patch(_hidden(1))
    assert [w.split(" of connections")[0] for w in _feedback(report)] == ["feedback loop d2 > d5 > d8 > d2 at +1.0 dB"]
    _, report = zd.compile_patch(_hidden(-1))
    assert not _feedback(report)


def test_a_loop_at_exactly_0_db_is_loud_and_a_hundredth_under_is_not():
    for total, loud in ((0, True), (-0.01, False)):
        spec = _hidden(0)
        spec["connections"][-11] = ["d8.out", "d2.in", f"{total - 6} dB"]
        assert bool(_feedback(zd.compile_patch(spec)[1])) is loud


def test_a_loud_loop_behind_a_louder_one_is_found_too():
    spec = _cross_fed(6, cross="-40 dB", pair="6 dB")
    loop = (("d2.out", "d3.in"), ("d3.out", "d4.in"), ("d4.out", "d2.in"))     # +1 dB beside the +12 dB pair
    spec["connections"] = [c for c in spec["connections"] if (c[0], c[1]) not in loop]
    spec["connections"] += [["d2.out", "d3.in"], ["d3.out", "d4.in", "0.5 dB"], ["d4.out", "d2.in", "0.5 dB"]]
    loops = [w.split(" of connections")[0] for w in _feedback(zd.compile_patch(spec)[1])]
    assert loops == ["feedback loop d0 > d1 > d0 at +12.0 dB", "feedback loop d2 > d3 > d4 > d2 at +1.0 dB"]


def test_a_tangle_of_loud_loops_names_the_loudest_and_counts_the_rest():
    _, report = zd.compile_patch(_cross_fed(8, cross="0 dB", pair="1 dB"))
    loops = _feedback(report)
    assert len(loops) == zd.LOOP_WARNINGS + 1 and loops[0].startswith("feedback loop d0 > d1 > d0 at +2.0 dB")
    assert loops[-1].startswith("and ") and "more feedback loops" in loops[-1]


def test_resonance_takes_q():
    spec = _synth()
    spec["modules"].insert(4, {"id": "f", "type": "sv_filter", "params": {"resonance": "300 Q"}})
    patch, report = zd.compile_patch(spec)
    f = zoia.parse(zoia.build(patch)).modules[4]
    res = zm.module_type("sv_filter").params(tuple(f.options) + (0,) * (8 - len(f.options)))
    stored = f.params[[b.name for b in res].index("resonance")]
    assert stored == round(zm.knob("q1000", 300) * zoia.PARAM_MAX)
    assert report.modules[4]["knobs"]["resonance"] == "300 Q"
    spec["modules"][4]["params"] = {"frequency": "300 Q"}
    with pytest.raises(zd.DesignError, match="not Q"):
        zd.compile_patch(spec)


def _swept(smooth, frm=0.1, to=0.9):
    mac = {"name": "Sweep", "cc": 20, "to": [{"target": "v.value", "from": frm, "to": to}]}
    if smooth is not None:
        mac["smooth"] = smooth
    patch, report = zd.compile_patch({"name": "S", "modules": [{"id": "v", "type": "value"}], "macros": [mac]})
    _, twin = zt.render(patch, ccs=[(None, 20, 0, 0.0), (None, 20, 127, 0.5), (None, 20, 0, 1.0)], seconds=1.5,
                        probes=["v.cv_out"])
    return report, twin.traces["v.cv_out"], zt._block(0.5)


def test_a_smoothed_macro_sweeps_end_to_end_and_glides_over_its_time():
    plain, trace, at = _swept(None)
    assert trace[at] == pytest.approx(0.9, abs=1e-3)                    # unsmoothed: there in one block
    report, trace, at = _swept("20 ms")
    assert report.macros[0]["smooth"] == "20 ms" and set(report.macros[0]) == set(plain.macros[0]) | {"smooth"}
    assert trace[at - 1] == pytest.approx(0.1, abs=1e-3) and trace[zt._block(0.98)] == pytest.approx(0.9, abs=1e-3)
    assert trace[-1] == pytest.approx(0.1, abs=1e-3)
    arrive = int(np.argmax(trace[at:] >= 0.1 + 0.8 * (1 - math.exp(-1)))) * zt.BLOCK_MS     # one time constant
    assert 20 - 2 * zt.BLOCK_MS <= arrive <= 20 + 2 * zt.BLOCK_MS
    names = [m["id"] for m in report.modules]
    assert names == ["v", "cc20", "cc20_smooth"]
    # downward, through the inverter: the filter comes first, so the inverter sees the glide
    report, trace, at = _swept(True, 0.9, 0.1)
    assert report.macros[0]["smooth"] == zd.SMOOTH_DEFAULT
    assert [c["from"] for c in report.connections] == ["cc20.cv_out", "cc20_smooth.cv_out", "cc20_inv.cv_out"]
    assert trace[at - 1] == pytest.approx(0.9, abs=1e-3) and trace[zt._block(0.98)] == pytest.approx(0.1, abs=1e-3)
    assert 0.1 < trace[at + 1] < 0.9
    with pytest.raises(zd.DesignError, match="smooth"):
        _swept("20 Hz")


# mutation pass (fix review finding 4): each test below fails if its fix is undone

def test_the_voice_itself_starts_its_velocity_multiplier_at_zero():
    spec, _ = zv.voice_spec(sound_design.SOUNDS["electric piano"]["blueprint"], "EP")
    vel = [m for m in spec["modules"] if m["type"] == "multiplier"]
    assert vel and all(m["params"]["in_1"] == {"knob": 0.0} for m in vel)


def test_chorus_after_a_pan_takes_both_sides():
    spec, _, conns = _voice(lfo1={"shape": "sine", "hz": 1, "to": "pan", "depth": 0.5}, fx={"chorus": 0.3})
    into = sorted(c[1] for c in conns if c[1].startswith("chorus."))
    assert into == ["chorus.in_l", "chorus.in_r"]


def test_dropped_voices_are_reported():
    _, report, notes = zv.design_voice(sound_design.SOUNDS["sweep pad"]["blueprint"], "Sweep")
    assert notes["paraphonic"] and notes["voices"] < zv.PARAPHONIC_VOICES     # the CPU budget takes some off
    assert f"{zv.PARAPHONIC_VOICES} voices would pass the CPU budget: built with {notes['voices']}" in notes["not_built"]


def test_macro_names_are_cleaned_for_the_zoias_screen():
    _, report = zd.compile_patch(_synth(macros=[{"name": "Cut/Res_ever so long a name", "cc": 21,
                                                 "to": [{"target": "env.attack", "to": "1 s"}]}]))
    assert report.macros[0]["name"] == "Cut Res ever so"


def test_unison_notes_are_listed_once():
    bp = {"voices": "unison", "unison_cents": 20, "glide_ms": 100000, "osc1": {"wave": "saw", "level": 1.0},
          "filter": {"type": "lp12", "cutoff_hz": 2000}}
    _, notes = zv.voice_spec(bp, "U", voices=3)             # each voice's glide is held to 60 s
    assert [line for line in notes["not_built"] if line.startswith("glide 100000 ms")] == [notes["not_built"][0]]


def test_a_card_folder_appears_only_when_whole(tmp_path, monkeypatch):
    patch, _ = zd.compile_patch(_synth())
    real, seen = zd.zoia.build, []
    def build(p):
        seen.append((tmp_path / "to_zoia").exists())          # mid-write: the folder the ZOIA imports isn't there yet
        return real(p)
    monkeypatch.setattr(zd.zoia, "build", build)
    zd.write_bank(tmp_path / "to_zoia", {5: patch, 6: patch})
    assert seen == [False, False] and len(list((tmp_path / "to_zoia").iterdir())) == 2


def _delays(names, loops):
    """Delay Lines by name, fed by noise and heard at -30 dB, with loops: [from, to, dB] each."""
    mods = [{"id": "src", "type": "noise"}] + [{"id": n, "type": "delay_line"} for n in names] + \
           [{"id": "out", "type": "audio_output"}]
    conns = [["src.out", f"{names[0]}.in"]] + [[f"{a}.out", f"{b}.in", f"{db} dB"] for a, b, db in loops]
    conns += [[f"{n}.out", "out.in_l", "-30 dB"] for n in names]
    return sorted(w.split(" of connections")[0] for w in _feedback(zd.compile_patch({"name": "L", "modules": mods,
                                                                                     "connections": conns})[1]))


def test_two_delay_lines_feeding_each_other_are_a_loop():
    assert _delays(["a", "b"], [("a", "b", 0), ("b", "a", 0)]) == ["feedback loop a > b > a at +0.0 dB"]


def test_a_loop_that_shares_a_connection_with_a_louder_pair_is_found():
    # a <-> b and c <-> z at +6 dB; a > b > c > a at +1 dB runs over the a > b connection
    loops = [("a", "b", 3), ("b", "a", 3), ("c", "z", 3), ("z", "c", 3), ("b", "c", -1), ("c", "a", -1)]
    assert _delays(["a", "b", "c", "z"], loops) == ["feedback loop a > b > a at +6.0 dB",
                                                    "feedback loop a > b > c > a at +1.0 dB",
                                                    "feedback loop c > z > c at +6.0 dB"]


def test_a_loop_only_louder_loops_reach_is_found_on_the_second_search():
    # each of a, b, c sits on its own +6 dB three-module loop, so every walk back to it is loudest round
    # that loop; a > b > c > a at +1 dB shows once those are taken out
    loops = [("a", "b", 0), ("b", "c", 0), ("c", "a", 1)]
    for m in "abc":
        loops += [(m, f"{m}1", 2), (f"{m}1", f"{m}2", 2), (f"{m}2", m, 2)]
    names = ["a", "b", "c"] + [f"{m}{i}" for m in "abc" for i in (1, 2)]
    assert _delays(names, loops) == ["feedback loop a > a1 > a2 > a at +6.0 dB", "feedback loop a > b > c > a at +1.0 dB",
                                     "feedback loop b > b1 > b2 > b at +6.0 dB", "feedback loop c > c1 > c2 > c at +6.0 dB"]
