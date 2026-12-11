"""The ZOIA's first-card-session probe batch: the table compiles, the three card folders
keep the user's patches byte for byte, the pass is written as MIDI, and the analyser
reads known answers from synthetic signals. No pedal, no REAPER."""

import hashlib
import json
import math
import struct
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from scipy import signal

from creaper import zoia
from creaper import zoia_design as zd
from creaper import zoia_modules as zm
from creaper import zoia_probe as zp

FS = 48000


def tone(hz, seconds, amp=0.5):
    return amp * np.sin(2 * np.pi * hz * np.arange(int(seconds * FS)) / FS)


def saw(hz, seconds, amp=0.5):
    t = np.arange(int(seconds * FS)) / FS
    return amp * sum(np.sin(2 * np.pi * hz * n * t) / n for n in range(1, 60) if hz * n < FS / 2) * 2 / np.pi


def square(hz, seconds, amp=0.5):
    t = np.arange(int(seconds * FS)) / FS
    return amp * sum(np.sin(2 * np.pi * hz * n * t) / n for n in range(1, 80, 2) if hz * n < FS / 2) * 4 / np.pi


def triangle(hz, seconds, amp=0.5):
    t = np.arange(int(seconds * FS)) / FS
    return amp * sum((-1) ** (n // 2) * np.sin(2 * np.pi * hz * n * t) / n ** 2 for n in range(1, 80, 2))


def noise(seconds, seed=1, amp=0.2):
    return amp * np.random.default_rng(seed).standard_normal(int(seconds * FS))


def burst(seed=2):
    return noise(zp.BURST_S, seed)


def put(buffer, at_s, x, gain=1.0):
    a = int(round(at_s * FS))
    n = min(len(x), len(buffer) - a)
    buffer[a:a + n] += gain * x[:n]


# ----------------------------------------------------------------------------- the table

def test_the_batch_compiles_clean_and_every_file_is_a_whole_patch():
    table, copies = zp.compile_batch(channel=3)
    assert [r["key"] for r in table] == [f"P{i:02d}" for i in range(25)] + ["K1", "K2", "K3"] == list(zp.PROBE_KEYS)
    assert [c["key"] for c in copies] == ["V0", "V1", "V2", "V3"]
    for row in table + copies:
        assert row["warnings"] == [], row["name"]
        data = zoia.build(row["patch"])
        assert len(data) == zoia.PATCH_BYTES and zoia.build(zoia.parse(data)) == data
        assert row["patch"].name == row["name"]
    assert all(r["cpu"] < 70 for r in table)


def test_the_pedals_channel_goes_into_every_midi_module():
    table, copies = zp.compile_batch(channel=7)
    seen = 0
    for row in table + copies:
        for m in row["patch"].modules:
            if m.type_id in (20, 21) and not row["key"].startswith("K"):     # MIDI Notes In, MIDI CC In
                assert m.options[0] == 6, (row["name"], m.type_name)
                seen += 1
    assert seen > 30


def test_the_edits_the_compiler_has_no_words_for():
    table, copies = zp.compile_batch()
    p04 = next(r for r in table if r["key"] == "P04")["patch"]
    saved = {m.name: struct.unpack("<I", m.saved)[0] for m in p04.modules if m.type_id == 21}
    assert saved == {"Saved A": 32, "Saved B": 32768}
    assert zoia.build(zoia.parse(zoia.build(p04))) == zoia.build(p04)
    for c in copies:
        oscs = [m for m in c["patch"].modules if m.type_id == 14]
        assert oscs and all(m.options[0] == c["waveform_byte"] for m in oscs)
        assert c["cc_snapshot"] and all(0 <= v <= 127 for v in c["cc_snapshot"].values())


def test_unity_vcas_are_unity_and_the_gate_starts_closed():
    table, _ = zp.compile_batch()
    p05 = next(r for r in table if r["key"] == "P05")["patch"]
    levels = [m.params[0] for m in p05.modules if m.type_id == 7]
    assert sorted(levels) == [0, 65535, 65535, 65535, 65535]


def test_the_kitchen_sinks_hold_one_of_every_catalogued_type():
    assert set(zm.MODULES) == {k for keys in zp.KITCHENS.values() for k in keys}


def test_predictions_follow_the_catalogue_and_match_the_plan():
    table = {r["key"]: r for r in zp.probe_table()}

    def predicted(key, start):
        return [m["predicted"] for m in table[key]["measures"] if m["fact"].startswith(start)]
    assert predicted("P03", "CC 20") == pytest.approx([220.0, 262.0, 312.0, 371.5, 437.6, 440.0], abs=0.06)
    assert predicted("P03", "CC 21") == pytest.approx([440.0, 310.3, 220.0], abs=0.1)
    assert predicted("P08", "decay") == pytest.approx([6.7, 19.6, 57.8, 292, 804, 2369], rel=0.01)
    assert predicted("P08", "attack") == pytest.approx([19.8, 100, 275, 811, 2389], rel=0.01)
    assert predicted("P10", "rate") == pytest.approx([0.53, 1.55, 2.92, 5.49, 8.95, 15.1, 24.6, 39], rel=0.02)
    assert predicted("P11", "lowpass corner") == pytest.approx([220, 870, 3559, 13626], rel=0.01)       # the plan rounds CC 126 up to the knob's end
    assert predicted("P12", "bandpass Q") == pytest.approx([1, 3.1, 10, 30.8], rel=0.02)
    assert predicted("P16", "delay byte 4") == pytest.approx([4.6, 17.6, 72, 531, 2039], rel=0.02)
    assert predicted("P17", "echo spacing") == pytest.approx([62.5, 551, 1039, 1985], rel=0.01)
    assert predicted("P19", "RT60") == pytest.approx([0.1, 2.6, 4.1], rel=0.02)
    # the option bytes are predicted from the catalogue's order, which is what the probes test
    assert predicted("P01", "waveform") == ["sine", "square"] and predicted("P13", "shape") == ["lowpass", "hi shelf"]


def test_every_measure_is_inside_its_probe_and_knows_its_reader():
    for row in zp.probe_table():
        assert row["events"][0] == {"t": 0.0, "kind": "program"}
        for m in row["measures"]:
            assert m["kind"] in zp._MEASURES and m["ch"] in ("L", "R", "LR")
            assert 0 <= m["t0"] < m["t1"] <= row["length_s"] + 1e-6, (row["key"], m["fact"])
            assert m["fixes"]
        facts = [m["fact"] for m in row["measures"]]
        assert len(facts) == len(set(facts)), row["key"]
    json.dumps(zp.probe_table())          # the table is plain data: it goes into the manifest


# ------------------------------------------------------------------------------ the bank

def export(folder, used=(0, 5, 12)):
    """A folder as the ZOIA exports it: 64 files, most empty."""
    folder.mkdir()
    for slot in range(64):
        patch = zoia.Patch()
        if slot in used:
            patch, _ = zd.compile_patch({"name": f"Mine {slot}", "modules": [{"id": "n", "type": "noise"},
                                                                             {"id": "out", "type": "audio_output"}],
                                         "connections": [["n.out", "out.in_l", "-20 dB"]]})
        (folder / zoia.file_name(slot, patch.name or "zoia")).write_bytes(zoia.build(patch))
    return hashes(folder)


def backed_up(folder, used=(0, 5, 12)):
    """A checked backup, as backup() leaves it: the export copied into folder with its hash list."""
    src = folder.parent / f"{folder.name}_export"
    export(src, used)
    zp.backup(src, [folder])
    return hashes(folder)


def test_build_takes_only_a_checked_backup(tmp_path):
    card = tmp_path / "card"
    card.mkdir()
    export(tmp_path / "raw")
    with pytest.raises(zp.ProbeError, match="not a checked backup .no creaper-sha256"):
        zp.build_bank(tmp_path / "raw", card, 34, 5)
    backed_up(tmp_path / "backup")
    next((tmp_path / "backup").glob("012_*")).write_bytes(zoia.build(zoia.Patch()))
    with pytest.raises(zp.ProbeError, match="no longer matches"):
        zp.build_bank(tmp_path / "backup", card, 34, 5)
    assert not list(card.iterdir())


def hashes(folder):
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in folder.glob("*.bin")}


def test_build_writes_three_checked_folders_and_keeps_the_users_patches(tmp_path):
    before = backed_up(tmp_path / "backup")
    card = tmp_path / "card"
    card.mkdir()
    built = zp.build_bank(tmp_path / "backup", card, first_slot=32, boot_slot=5, channel=2)
    assert hashes(tmp_path / "backup") == before                      # the backup is only read
    manifest = built["manifest"]
    assert [p["slot"] for p in manifest["probes"]] == list(range(32, 60))
    assert [v["slot"] for v in manifest["voices"]] == [60, 61, 62, 63]
    assert built["checked"] == {"files_in_bank": 64, "slots_replaced": 32, "user_files_identical_to_backup": 32,
                                "slot_0_and_start_patch_untouched": True}
    probes, clear, restore = card / "cr_probes", card / "cr_cleartest", card / "cr_restore"
    assert hashes(restore) == before
    bank = hashes(probes)
    assert len(bank) == 64 and all(bank[name] == h for name, h in before.items() if int(name[:3]) < 32)
    assert (probes / "032_zoia_P00_Level.bin").exists() and (probes / "063_zoia_Acid_Bass_W3.bin").exists()
    assert (probes / "054_zoia_P22_Glide.bin").exists()
    assert (probes / "055_zoia_P23_FM_index.bin").exists() and (probes / "056_zoia_P24_SVF_high_Q.bin").exists()
    assert json.loads((probes / "creaper.json").read_text())["boot_slot"] == 5
    assert all(p["sha256"] == hashlib.sha256((probes / zoia.file_name(p["slot"], p["name"])).read_bytes()).hexdigest()
               for p in manifest["probes"] + manifest["voices"])
    names = sorted(f.name for f in clear.glob("*.bin"))
    assert len(names) == 63 and not any(n.startswith("032_") for n in names)
    assert (clear / "033_zoia_P02_Wave_2-3.bin").read_bytes() == (probes / "034_zoia_P02_Wave_2-3.bin").read_bytes()
    assert 200 < built["pass_seconds"] < 260 and 35 < built["smoke_seconds"] < 45
    assert sorted(f.name for f in card.iterdir()) == ["cr_cleartest", "cr_probes", "cr_restore"]   # nothing half-made


def test_build_refuses_what_could_lose_a_patch(tmp_path):
    backed_up(tmp_path / "backup", used=(0, 5, 40))
    card = tmp_path / "card"
    card.mkdir()
    with pytest.raises(zp.ProbeError, match="40 .Mine 40. hold patches"):
        zp.build_bank(tmp_path / "backup", card, 32, 5)
    with pytest.raises(zp.ProbeError, match="starts on"):
        zp.build_bank(tmp_path / "backup", card, 32, 44)
    with pytest.raises(zp.ProbeError, match="within 1-63"):
        zp.build_bank(tmp_path / "backup", card, 35, 5)
    with pytest.raises(zp.ProbeError, match="within 1-63"):
        zp.build_bank(tmp_path / "backup", card, 0, 5)
    with pytest.raises(zp.ProbeError, match="not a folder"):
        zp.build_bank(tmp_path / "nowhere", card, 35, 5)
    assert not list(card.iterdir())                                   # every refusal came before any write
    built = zp.build_bank(tmp_path / "backup", card, 35, 5, voices=1, replace_used=True)
    assert built["replaces"]["40"].replace("_", " ") == "Mine 40" and built["checked"]["slots_replaced"] == 29
    with pytest.raises(zp.ProbeError, match="already exists"):
        zp.build_bank(tmp_path / "backup", card, 35, 5, voices=1, replace_used=True)
    again = zp.build_bank(tmp_path / "backup", card, 35, 5, voices=1, replace_used=True, prefix="cr2")
    assert again["folders"]["probes"].endswith("cr2_probes")


def test_a_bank_that_differs_from_the_backup_is_caught(tmp_path):
    backed_up(tmp_path / "backup")
    card = tmp_path / "card"
    card.mkdir()
    zp.build_bank(tmp_path / "backup", card, 32, 5)
    table, copies = zp.compile_batch()
    expected = {32 + i: zoia.build(r["patch"]) for i, r in enumerate(table + copies)}
    assert zp.verify_bank(card / "cr_probes", tmp_path / "backup", expected, protected={0, 5}) == []
    next((card / "cr_probes").glob("012_*")).write_bytes(zoia.build(zoia.Patch()))
    next((card / "cr_probes").glob("040_*")).unlink()
    problems = zp.verify_bank(card / "cr_probes", tmp_path / "backup", expected, protected={0, 5})
    assert any("slot 12" in p and "differs from the backup" in p for p in problems)
    assert any("slot 40 has no file" in p for p in problems)


def test_the_survey_names_the_empty_slots(tmp_path):
    backed_up(tmp_path / "backup", used=(3,))
    rows = zp.survey(tmp_path / "backup")
    assert [r["slot"] for r in rows if not r["empty"]] == [3] and all(r["round_trips"] for r in rows)


# ------------------------------------------------------------------------- the card trips

def test_a_backup_copies_hashes_and_reads_every_copy_back(tmp_path):
    before = export(tmp_path / "export", used=(0, 5, 12))
    copies = [tmp_path / "pc" / "zoia-backup", tmp_path / "other" / "zoia-backup"]
    out = zp.backup(tmp_path / "export", copies)
    assert hashes(tmp_path / "export") == before and not (tmp_path / "export" / zp.BACKUP_HASHES).exists()   # only read
    assert out["safe"] and out["round_trip_failed"] == [] and out["files"] == out["patch_files"] == 64
    for c in copies:
        assert hashes(c) == before
        listed = dict(reversed(line.split("  ")) for line in (c / zp.BACKUP_HASHES).read_text().splitlines())
        assert listed == before                                            # sha256sum's format: hash, two spaces, file
    assert [c["verified"] for c in out["copies"]] == [True, True]
    assert [r["slot"] for r in out["survey"] if not r["empty"]] == [0, 5, 12] and len(out["empty_slots"]) == 61
    shapes = out["shapes"][str(zm.module_type("noise").type_id)]
    assert shapes[0]["type"] == "Noise" and shapes[0]["count"] == 3
    assert any("same disk" in w for w in out["warnings"])                  # a test's folders all share one disk
    json.dumps(out)


def test_a_backup_refuses_before_it_writes_anything(tmp_path):
    export(tmp_path / "export")
    (tmp_path / "taken").mkdir()
    for copies, why in (([tmp_path / "taken"], "already exists"), ([tmp_path / "export" / "inside"], "inside the export"),
                        ([tmp_path / "a", tmp_path / "a" / "b"], "one holds the other"), ([], "at least one")):
        with pytest.raises(zp.ProbeError, match=why):
            zp.backup(tmp_path / "export", copies)
    assert sorted(f.name for f in tmp_path.iterdir()) == ["export", "taken"] and not list((tmp_path / "taken").iterdir())
    with pytest.raises(zp.ProbeError, match="not a folder"):
        zp.backup(tmp_path / "nowhere", [tmp_path / "copy"])
    (tmp_path / "blank").mkdir()
    with pytest.raises(zp.ProbeError, match="no exported patches"):
        zp.backup(tmp_path / "blank", [tmp_path / "copy"])


def test_a_backup_names_a_file_whose_round_trip_fails(tmp_path):
    export(tmp_path / "export", used=(3,))
    odd = next((tmp_path / "export").glob("007_*"))
    odd.write_bytes(odd.read_bytes() + bytes(4))      # past 32 KB: creaper's writer would not put those bytes back
    next((tmp_path / "export").glob("020_*")).unlink()
    (tmp_path / "export" / "020_zoia_Junk.bin").write_bytes(b"\xff" * 64)
    out = zp.backup(tmp_path / "export", [tmp_path / "copy"])
    failed = {f["slot"]: f for f in out["round_trip_failed"]}
    assert set(failed) == {7, 20} and "byte for byte" in failed[7]["error"]
    assert "does not read as a patch" in failed[20]["error"] and not out["safe"] and out["next"].startswith("stop")
    assert out["copies"][0]["verified"]                                   # the copy itself is still byte for byte
    assert hashes(tmp_path / "copy") == hashes(tmp_path / "export")


def test_saved_words_finds_what_p04s_edit_wrote(tmp_path):
    export(tmp_path / "export", used=(0,))
    table, _ = zp.compile_batch(channel=2)
    p04 = next(r for r in table if r["key"] == "P04")["patch"]
    next((tmp_path / "export").glob("040_*")).unlink()
    (tmp_path / "export" / zoia.file_name(40, p04.name)).write_bytes(zoia.build(p04))
    rows = zp.saved_words(tmp_path / "export")
    assert [(r["slot"], r["module"], r["cc"], r["midi_channel"], r["word"]) for r in rows] == [
        (40, "Saved A", 22, 2, 32), (40, "Saved B", 23, 2, 32768)]
    assert rows[0]["patch"] == "P04 CC saved" and rows[0]["saved_hex"] == "20000000"


def pedal_export(card, out):
    """What the ZOIA writes when the bank it was given is exported again: the same 64 files."""
    out.mkdir()
    for f in (card / "cr_probes").glob("*.bin"):
        (out / f.name).write_bytes(f.read_bytes())


def test_compare_export_passes_a_re_export_that_matches(tmp_path):
    backed_up(tmp_path / "backup")
    (tmp_path / "card").mkdir()
    manifest = zp.build_bank(tmp_path / "backup", tmp_path / "card", 32, 5)["manifest"]
    pedal_export(tmp_path / "card", tmp_path / "after")
    for written in (None, tmp_path / "card" / "cr_probes"):
        found = zp.compare_export(tmp_path / "backup", tmp_path / "after", manifest, written=written)
        assert found["user_slots_ok"] and found["user_slots_same"] == 32 and found["user_slots_changed"] == []
        assert all(p["same"] for p in found["probe_slots"]) and len(found["probe_slots"]) == 32
        assert found["firmware_rewrites"] == {} and "MIDI CC In" in found["modules_kept_as_written"]
    json.dumps(found)


def test_compare_export_names_a_changed_user_slot_and_what_the_firmware_rewrote(tmp_path):
    backed_up(tmp_path / "backup")
    (tmp_path / "card").mkdir()
    manifest = zp.build_bank(tmp_path / "backup", tmp_path / "card", 32, 5)["manifest"]
    after = tmp_path / "after"
    pedal_export(tmp_path / "card", after)
    mine = next(after.glob("012_*"))
    patch = zoia.parse(mine.read_bytes())
    patch.connections[0].strength -= 100                              # the user turned a connection down 1 dB
    mine.write_bytes(zoia.build(patch))
    p04 = next(after.glob("036_*"))                                   # P04 at 32 + 4
    patch = zoia.parse(p04.read_bytes())
    for m in patch.modules:
        if m.type_id == 21:
            m.saved = struct.pack("<I", 0)                            # the pedal saved its own word over creaper's
    patch.modules[0].version = 1
    p04.write_bytes(zoia.build(patch))
    found = zp.compare_export(tmp_path / "backup", after, manifest)
    assert not found["user_slots_ok"] and [c["slot"] for c in found["user_slots_changed"]] == [12]
    assert "differs from the backup" in found["user_slots_changed"][0]["why"] and "restore" in found["next"]
    row = next(p for p in found["probe_slots"] if p["key"] == "P04")
    words = {m["name"]: m["changes"]["saved_word"] for m in row["modules"] if m["type"] == "MIDI CC In"}
    assert words == {"Saved A": [32, 0], "Saved B": [32768, 0]}
    assert found["firmware_rewrites"]["MIDI CC In"]["rewritten"] == {"saved": 2, "saved_word": 2}
    assert any(v["rewritten"].get("version") == 1 for v in found["firmware_rewrites"].values())
    assert all(p["same"] for p in found["probe_slots"] if p["key"] != "P04")
    next(after.glob("050_*")).unlink()
    found = zp.compare_export(tmp_path / "backup", after, manifest)
    assert next(p for p in found["probe_slots"] if p["slot"] == 50)["problem"] == "no file in the re-export"


# ------------------------------------------------------------------------------ the pass

@pytest.fixture(scope="module")
def manifest(tmp_path_factory):
    root = tmp_path_factory.mktemp("zoia")
    backed_up(root / "backup")
    (root / "card").mkdir()
    return zp.build_bank(root / "backup", root / "card", 32, 5, channel=2)["manifest"]


def test_the_pass_ends_on_the_start_patch_and_visits_p00_from_p03(manifest):
    line = zp.timeline(manifest)
    programs = [e for e in line["events"] if e["kind"] == "program"]
    assert programs[-1]["slot"] == 5 and programs[0] == {"t": 0.0, "kind": "program", "slot": 32}
    p03 = next(p for p in line["probes"] if p["key"] == "P03")
    inside = [e["slot"] for e in programs if p03["start_s"] <= e["t"] < p03["end_s"]]
    assert inside == [35, 32, 35, 32, 35]
    assert all(a["end_s"] == b["start_s"] for a, b in zip(line["probes"], line["probes"][1:]))
    assert [e["t"] for e in line["events"]] == sorted(e["t"] for e in line["events"])


def test_the_score_is_one_items_worth_of_midi(manifest):
    s = zp.score(manifest, bpm=120)
    assert s["channel"] == 2 and len(s["regions"]) == 28 and s["regions"][0]["name"] == "P00 Level"
    assert s["cc_events"][0] == {"position": 0.0, "cc": "program", "value": 32}
    assert s["cc_events"][-1]["cc"] == "program" and s["cc_events"][-1]["value"] == 5
    assert all(n["velocity"] == 100 and n["channel"] == 2 for n in s["notes"])
    assert {n["pitch"] for n in s["notes"]} == {60, 45, 57}                # middle C, and P22's A2 and A3
    assert s["length_qn"] == pytest.approx(s["length_s"] * 2)
    assert zp.score(manifest, bpm=60)["length_qn"] == pytest.approx(s["length_s"])
    assert zp.score(manifest, program_offset=1)["cc_events"][0]["value"] == 33
    smoke = zp.score(manifest, smoke=True)
    assert len(smoke["notes"]) == 28 and len(smoke["regions"]) == 29 and smoke["length_s"] == pytest.approx(44.0)
    assert [e["value"] for e in smoke["cc_events"]] == list(range(32, 60)) + [32, 5]


def test_select_messages_are_program_change_then_ccs():
    assert zp.select_messages(2, 35) == ["C1 23"] and zp.select_messages(1, 35, 1) == ["C0 24"]
    assert zp.cc_messages(2, {"20": 63, 21: 0}) == ["B1 14 3F", "B1 15 00"]
    with pytest.raises(zp.ProbeError):
        zp.cc_messages(1, {"120": 0})
    with pytest.raises(zp.ProbeError):
        zp.select_messages(1, 64)


# -------------------------------------------------------------------------- the analyser

@pytest.mark.parametrize("hz", [220.0, 262.03, 329.63, 437.6])
def test_pitch_is_read_to_a_cent(hz):
    for wave in (tone, saw):
        found = zp.pitch_hz(wave(hz, 0.5), FS, 150, 1000)
        assert abs(1200 * math.log2(found / hz)) < 0.5
    assert zp.pitch_hz(np.zeros(FS), FS) is None


@pytest.mark.parametrize("wave,name", [(tone, "sine"), (square, "square"), (triangle, "triangle"), (saw, "sawtooth")])
def test_the_harmonic_pattern_names_the_waveform(wave, name):
    x = wave(220.0, 1.0)
    assert zp.wave_class(zp.harmonics(x, FS, 220.0)) == name
    assert zp.wave_class(zp.harmonics(x + noise(1.0, amp=0.0005), FS, 220.0)) == name


def test_a_saws_harmonics_fall_as_one_over_n():
    levels = zp.harmonics(saw(220.0, 1.0), FS, 220.0)
    assert levels[:4] == pytest.approx([-6.02, -9.54, -12.04, -13.98], abs=0.2)
    assert zp.wave_class(zp.harmonics(np.clip(tone(220, 1.0, 2.0), -0.5, 0.5), FS, 220.0)) == "square"   # a clipped sine


def test_an_exponential_decay_gives_its_three_times():
    t = np.arange(int(1.5 * FS)) / FS
    found = zp.fall(np.sin(2 * np.pi * 1000 * t) * 10 ** (-3 * t / 0.6), FS)
    assert found["shape"] == "exponential"
    assert found["to_-60dB_ms"] == pytest.approx(600, rel=0.02)
    assert found["to_-20dB_ms"] == pytest.approx(200, rel=0.03)
    assert found["time_constant_ms"] == pytest.approx(600 * 8.686 / 60, rel=0.05)


def test_a_linear_decay_is_told_apart_and_gives_its_full_length():
    t = np.arange(int(1.0 * FS)) / FS
    found = zp.fall(np.sin(2 * np.pi * 1000 * t) * np.clip(1 - t / 0.5, 0, 1), FS)
    assert found["shape"] == "linear" and found["line_to_zero_ms"] == pytest.approx(500, rel=0.03)
    assert found["to_-20dB_ms"] == pytest.approx(450, rel=0.05)


def test_a_release_is_timed_from_the_end_of_the_held_level():
    t = np.arange(int(1.0 * FS)) / FS
    env = np.where(t < 0.2, 1.0, 10 ** (-3 * (t - 0.2) / 0.5))
    found = zp.fall(np.sin(2 * np.pi * 1000 * t) * env * 0.25, FS)
    assert found["to_-60dB_ms"] == pytest.approx(500, rel=0.03) and found["to_-20dB_ms"] == pytest.approx(500 / 3, rel=0.05)


def test_an_attack_gives_its_rise_and_its_time_to_peak():
    t = np.arange(int(1.0 * FS)) / FS
    env = np.where(t < 0.2, t / 0.2, 10 ** (-3 * (t - 0.2) / 0.3))
    found = zp.rise(np.concatenate([np.zeros(2400), np.sin(2 * np.pi * 1000 * t) * env]), FS)
    assert found["onset_to_peak_ms"] == pytest.approx(200, rel=0.05)
    assert found["rise_10_90_ms"] == pytest.approx(160, rel=0.05)


def test_decay_to_a_sustain_level():
    t = np.arange(int(2.0 * FS)) / FS
    env = np.where(t < 0.1, t / 0.1, 0.25 + 0.75 * 10 ** (-(t - 0.1) / 0.5))    # the part above sustain falls 20 dB in 500 ms
    found = zp.decay_to_sustain(np.sin(2 * np.pi * 1000 * t) * env, FS)
    assert found["sustain_db"] == pytest.approx(-12.04, abs=0.3)
    assert found["to_20dB_above_sustain_ms"] == pytest.approx(500, rel=0.05)


@pytest.mark.parametrize("seconds", [0.4, 2.6, 4.1])
def test_rt60_by_backward_integration(seconds):
    n = noise(seconds * 1.6 + 0.2, seed=5)
    t = np.arange(len(n)) / FS
    x = np.concatenate([np.zeros(1000), n * 10 ** (-3 * t / seconds)])
    assert zp.rt60(x, FS) == pytest.approx(seconds, rel=0.05)
    assert zp.rt60(np.zeros(FS), FS) is None


@pytest.mark.parametrize("ms", [0.3, 4.6, 72.0, 531.0])
def test_a_delay_lines_time_from_the_autocorrelation(ms):
    x = np.zeros(int(1.2 * FS))
    put(x, 0.03, burst())
    put(x, 0.03 + ms / 1000, burst())
    assert zp.echo_delay(x + noise(1.2, 9, 1e-4), FS) == pytest.approx(ms, abs=0.03)
    alone = np.zeros(FS)
    put(alone, 0.03, burst())
    assert zp.echo_delay(alone, FS) is None


def test_echoes_spacing_and_their_level_step():
    x = np.zeros(int(2.5 * FS))
    put(x, 0.03, burst())
    for k in range(1, 7):
        put(x, 0.03 + k * 0.3, burst(), gain=0.7 * 0.5 ** (k - 1))
    x += noise(2.5, 11, 1e-5)
    assert zp.echo_delay(x, FS) == pytest.approx(300, abs=0.05)
    found = zp.echo_steps(x, FS, 300.0)
    assert found["step_db"] == pytest.approx(-6.02, abs=0.2) and found["dry_to_first_db"] == pytest.approx(-3.1, abs=0.2)


@pytest.mark.parametrize("samples", [0, 64, 256])
def test_the_lag_between_the_jacks_in_samples(samples):
    left = np.zeros(FS)
    for k in range(3):
        put(left, 0.1 + 0.3 * k, burst(20 + k))
    right = np.concatenate([np.zeros(samples), left])[:len(left)]
    assert zp.channel_lag(left, right, FS) == samples


@pytest.mark.parametrize("hz", [0.53, 5.49, 39.0])
def test_the_rate_of_a_gated_tone(hz):
    seconds = 8.0 if hz < 1 else 2.0
    t = np.arange(int(seconds * FS)) / FS
    gate = (np.sin(2 * np.pi * hz * t + 0.4) > 0).astype(float)
    assert zp.gate_rate(np.sin(2 * np.pi * 1000 * t) * gate * 0.3, FS) == pytest.approx(hz, rel=0.02)
    assert zp.gate_rate(tone(1000, 1.0), FS) is None                   # a steady tone has no edges


def filtered(kind, hz, q=0.707, gain_db=0.0, seconds=2.0):
    """White noise through a textbook biquad (the Audio EQ Cookbook's formulas)."""
    w, a = 2 * np.pi * hz / FS, 10 ** (gain_db / 40)
    alpha, cos = np.sin(w) / (2 * q), np.cos(w)
    if kind == "lowpass":
        b, den = [(1 - cos) / 2, 1 - cos, (1 - cos) / 2], [1 + alpha, -2 * cos, 1 - alpha]
    elif kind == "highpass":
        b, den = [(1 + cos) / 2, -(1 + cos), (1 + cos) / 2], [1 + alpha, -2 * cos, 1 - alpha]
    elif kind == "bandpass":
        b, den = [alpha, 0, -alpha], [1 + alpha, -2 * cos, 1 - alpha]
    elif kind == "bell":
        b, den = [1 + alpha * a, -2 * cos, 1 - alpha * a], [1 + alpha / a, -2 * cos, 1 - alpha / a]
    else:
        root = 2 * math.sqrt(a) * alpha
        if kind == "low shelf":
            b = [a * ((a + 1) - (a - 1) * cos + root), 2 * a * ((a - 1) - (a + 1) * cos), a * ((a + 1) - (a - 1) * cos - root)]
            den = [(a + 1) + (a - 1) * cos + root, -2 * ((a - 1) + (a + 1) * cos), (a + 1) + (a - 1) * cos - root]
        else:
            b = [a * ((a + 1) + (a - 1) * cos + root), -2 * a * ((a - 1) + (a + 1) * cos), a * ((a + 1) + (a - 1) * cos - root)]
            den = [(a + 1) - (a - 1) * cos + root, 2 * ((a - 1) - (a + 1) * cos), (a + 1) - (a - 1) * cos - root]
    return signal.lfilter(b, den, noise(seconds, seed=7, amp=0.05))


@pytest.mark.parametrize("kind,q,gain", [("lowpass", 0.707, 0), ("lowpass", 8, 0), ("highpass", 0.707, 0), ("bandpass", 3, 0),
                                         ("bandpass", 0.7, 0), ("bell", 2, 20), ("low shelf", 0.707, 20), ("hi shelf", 0.707, 20)])
def test_the_shape_of_filtered_noise(kind, q, gain):
    assert zp.filter_shape(*zp.response(filtered(kind, 1000.0, q, gain, 2.5), FS))[0] == kind
    assert zp.filter_shape(*zp.response(noise(2.0), FS))[0] == "flat"


@pytest.mark.parametrize("kind,hz", [("lowpass", 220.0), ("lowpass", 870.0), ("lowpass", 3559.0), ("lowpass", 14080.0),
                                     ("highpass", 220.0), ("highpass", 3559.0)])
def test_a_filters_corner_and_slope(kind, hz):
    f, db = zp.response(filtered(kind, hz, seconds=3.0), FS)
    corner = zp.corner_hz(f, db, kind)
    assert corner == pytest.approx(hz, rel=0.1)
    slope = zp.slope_db_per_octave(f, db, corner, kind)
    if hz < 1000 and kind == "lowpass":           # further up a digital biquad steepens toward half the sample rate
        assert slope == pytest.approx(12, abs=2.5)


def test_a_one_pole_filter_reads_six_db_per_octave():
    k = math.exp(-2 * np.pi * 500 / FS)
    f, db = zp.response(signal.lfilter([1 - k], [1, -k], noise(2.0, amp=0.05)), FS)
    assert zp.slope_db_per_octave(f, db, zp.corner_hz(f, db, "lowpass"), "lowpass") == pytest.approx(6, abs=1.5)


@pytest.mark.parametrize("q", [1.0, 3.1, 10.0, 31.6])
def test_resonance_as_q_and_as_peak_height(q):
    found = zp.bandpass_q(filtered("bandpass", 1000.0, q), FS)
    assert found["q"] == pytest.approx(q, rel=0.2) and found["centre_hz"] == pytest.approx(1000, rel=0.03)
    height = 20 * math.log10(q / math.sqrt(1 - 1 / (4 * q * q)))
    assert zp.resonance_peak_db(filtered("lowpass", 1000.0, q), FS) == pytest.approx(height, abs=3)


def test_the_gap_after_a_program_change():
    x = np.concatenate([tone(220, 0.2), np.zeros(int(0.35 * FS)), tone(330, 0.45)])
    gap = zp.switch_gap(x, FS)
    assert gap["gap_s"] == pytest.approx(0.35, abs=0.02) and gap["sound_returns_at_s"] == pytest.approx(0.55, abs=0.02)
    assert zp.switch_gap(tone(220, 1.0), FS)["gap_s"] == 0.0


def gliding(f0, f1, glide_ms, shape="linear", before=0.25, after=1.0, amp=0.3, wave=np.sin):
    """A tone at f0 that moves to f1 at `before` seconds, over glide_ms: a straight line in
    octaves, or a one-pole slew whose time constant is glide_ms / 2.75 (the same 10-90 % time)."""
    t = np.arange(int((before + after) * FS)) / FS
    since = np.clip(t - before, 0, None)
    if shape == "linear":
        share = np.clip(since / (glide_ms / 1000), 0, 1)
    else:
        share = 1 - np.exp(-since / (glide_ms / 1000 / 2.75))
    hz = f0 * (f1 / f0) ** share
    return amp * wave(2 * np.pi * np.cumsum(hz) / FS)


@pytest.mark.parametrize("ms", [50.0, 500.0])
def test_a_glides_length_from_the_pitch_over_time(ms):
    found = zp.glide(gliding(110.0, 220.0, ms), FS, 330.0)
    assert found["glide_ms"] == pytest.approx(ms, rel=0.1) and found["shape"] == "linear"
    assert found["from_hz"] == pytest.approx(110, rel=0.002) and found["to_hz"] == pytest.approx(220, rel=0.002)
    sawtooth = lambda p: 2 * ((p / (2 * np.pi)) % 1) - 1                  # noqa: E731
    assert zp.glide(gliding(110.0, 220.0, ms, wave=sawtooth), FS, 330.0)["glide_ms"] == pytest.approx(ms, rel=0.1)
    assert zp.glide(gliding(110.0, 220.0, ms, shape="exponential"), FS, 330.0)["shape"] == "exponential"
    step = gliding(110.0, 220.0, 0.01)
    assert zp.glide(gliding(110.0, 220.0, ms), FS, 330.0, ref=step)["starts_after_note_ms"] == pytest.approx(0, abs=4)
    assert zp.glide(tone(220, 1.0), FS, 330.0) is None                     # no glide in a steady tone


def test_the_glide_probe_on_the_twin_reads_one_of_its_two_outcomes():
    from creaper import zoia_twin
    table, _ = zp.compile_batch(voices=1)
    row = next(r for r in table if r["key"] == "P22")
    assert row["warnings"] == [] and [m["kind"] for m in row["measures"]] == ["glide"]
    notes = [(e["pitch"], zp.VELOCITY, e["t"], e["length"]) for e in row["events"] if e["kind"] == "note"]
    audio, _ = zoia_twin.render(row["patch"], notes=notes, seconds=row["length_s"] + 0.5)
    manifest = {"midi_channel": 1, "boot_slot": 5, "probes": [{"key": "P22", "name": row["name"], "slot": 40, "drone": True,
                "length_s": row["length_s"], "events": row["events"], "measures": row["measures"]}]}
    found = zp.analyze(audio, zoia_twin.FS, manifest)["rows"][0]
    reads = dict((meaning, ms) for ms, meaning in row["measures"][0]["reads"])
    assert found["reading"] in reads                                       # the twin assumes a full-scale move: 50 ms
    assert found["measured"] == pytest.approx(reads[found["reading"]], rel=0.15)
    assert found["detail"]["octaves"] == pytest.approx(1.0, abs=0.01)


def fm_tone(carrier, ratio, index, seconds=1.5, amp=0.25):
    """A sine whose frequency swings by index x its own (the twin's FM: index 1 at full scale)."""
    t = np.arange(int(seconds * FS)) / FS
    return amp * np.sin(2 * np.pi * np.cumsum(carrier * (1 + index * np.sin(2 * np.pi * carrier * ratio * t))) / FS)


@pytest.mark.parametrize("index", [0.5, 2.0, 4.0])
def test_a_made_fm_signal_reads_its_index(index):
    for carrier in (220.0, 880.0):
        found = zp.fm_index(fm_tone(carrier, zp.FM_RATIO, index), FS, carrier, zp.FM_RATIO)
        assert found["index"] == pytest.approx(index, rel=0.02) and found["fit_error_db"] < 0.5
        assert found["carrier_hz"] == pytest.approx(carrier, rel=0.002) and abs(found["upper_over_lower_db"]) < 0.5
    assert zp.fm_index(noise(1.5, amp=1e-5), FS, 220.0, zp.FM_RATIO) is None          # no tone: no index


def test_a_ring_of_half_a_second_reads_half_a_second():
    t = np.arange(int(1.0 * FS)) / FS
    ring = np.sin(2 * np.pi * 1000 * t) * np.where(t < 0.05, 1.0, 10 ** (-3 * (t - 0.05) / 0.5)) * 0.01
    ring[:int(0.05 * FS)] += noise(0.05, seed=4, amp=0.004)          # the noise that drove it, up to the stop
    found = zp.ring_time(ring, FS)
    assert found["ring_s"] == pytest.approx(0.5, rel=0.03) and found["centre_hz"] == pytest.approx(1000, rel=0.002)
    assert found["q"] == pytest.approx(math.pi * 1000 * 0.5 / math.log(1000), rel=0.03)
    assert zp.dies_away(ring, FS)[0] == "stable"
    assert zp.dies_away(tone(1000, 1.0, 0.01), FS)[0] == "rings on" and zp.ring_time(tone(1000, 1.0, 0.01), FS) is None
    assert zp.dies_away(tone(1000, 1.0, 1.0), FS)[0] == "clipped" and zp.dies_away(np.zeros(FS), FS)[0] is None


def on_the_twin(key, seed=0):
    """A probe rendered on the twin, its MIDI as the pass sends it, and analysed alone."""
    from creaper import zoia_twin
    table, _ = zp.compile_batch(voices=1)
    row = next(r for r in table if r["key"] == key)
    notes = [(e.get("pitch", zp.NOTE), zp.VELOCITY, e["t"], e["length"]) for e in row["events"] if e["kind"] == "note"]
    ccs = [(None, e["cc"], e["value"], e["t"]) for e in row["events"] if e["kind"] == "cc"]
    audio, report = zoia_twin.render(row["patch"], notes=notes, ccs=ccs, seconds=row["length_s"] + 0.5, seed=seed, clip=False)
    manifest = {"midi_channel": 1, "boot_slot": 5, "probes": [{"key": key, "name": row["name"], "slot": 40, "drone": row["drone"],
                "length_s": row["length_s"], "events": row["events"], "measures": row["measures"]}]}
    return row, zp.analyze(audio, zoia_twin.FS, manifest), report


def test_the_fm_probe_on_the_twin_reads_the_twins_own_index():
    row, found, report = on_the_twin("P23")
    assert row["warnings"] == [] and row["cpu"] < 70 and report.over_full_scale == []
    assert len(found["rows"]) == 8 and all(r["ok"] for r in found["rows"]), [r for r in found["rows"] if not r["ok"]]
    assert all(r["reading"].startswith("the index holds") for r in found["rows"] if r["channel"] == "R")
    fm = found["proposals"]["fm_index"]
    for note in ("A3", "A5"):
        assert fm["by_note"][note]["over_twin"] == pytest.approx(1.0, abs=0.02)
        assert fm["by_note"][note]["db_per_doubling"] == pytest.approx(6.02, abs=0.1)
    assert fm["high_over_low"] == pytest.approx(1.0, abs=0.02) and fm["edit"].startswith("zoia_fm's index scale holds")


def test_the_high_q_probe_on_the_twin_rings_as_its_q_says_and_reads_not_normalised():
    row, found, report = on_the_twin("P24")
    assert row["warnings"] == [] and report.over_full_scale == [] and report.peak_dbfs < -40
    assert all(r["ok"] for r in found["rows"]), [r for r in found["rows"] if not r["ok"]]
    rings = [r["measured"] for r in found["rows"] if r["fact"].startswith("ring time")]
    assert rings == pytest.approx([0.22, 0.665, 2.16], rel=0.03)        # ln 1000 x Q / (pi x 1 kHz), Q 100, 302, 982
    assert all(r["reading"].startswith("not normalised") for r in found["rows"] if r["fact"].startswith("band-pass"))
    assert [p["knob"] for p in found["proposals"]["curve_points"]["q1000"]] == pytest.approx([0.6667, 0.8268, 0.9974], abs=1e-4)


def test_the_high_q_noise_cannot_pass_full_scale_at_q_1000():
    from creaper import zoia_twin
    assert 10 ** (zp.HIGH_Q_IN_DB / 20) * 1000 * 4 / math.pi < 1                # noise peak x the most Q 1000 can gain
    # the worst input of that peak: a full-scale square wave at the centre, with the resonance at its top
    patch, _ = zd.compile_patch({"name": "Worst", "modules": [
        {"id": "sq", "type": "oscillator", "options": {"waveform": 1}, "params": {"frequency": f"{zp.HIGH_Q_HZ:g} Hz"}},
        {"id": "svf", "type": "sv_filter", "options": {"bandpass_output": "on"},
         "params": {"frequency": f"{zp.HIGH_Q_HZ:g} Hz", "resonance": {"knob": 1.0}}}, {"id": "out", "type": "audio_output"}],
        "connections": [["sq.out", "svf.in", f"{zp.HIGH_Q_IN_DB:g} dB"], ["svf.bandpass", "out.in_l"], ["svf.lowpass", "out.in_r"]]})
    audio, report = zoia_twin.render(patch, seconds=12.0, clip=False)
    assert report.over_full_scale == [] and -6 < report.peak_dbfs < 0
    # and in the smoke pass (one short note, no CC: Q 100) it is loud enough to count as sound
    table, _ = zp.compile_batch(voices=1)
    p24 = next(r for r in table if r["key"] == "P24")["patch"]
    audio, _ = zoia_twin.render(p24, notes=[(zp.NOTE, zp.VELOCITY, zp.SMOKE_NOTE_AT_S, zp.SMOKE_NOTE_S)], seconds=zp.SMOKE_SLOT_S)
    window = audio[int(zp.SMOKE_NOTE_AT_S * FS):]
    assert zp._m_sound(window[:, 0], window[:, 1], FS, {})[0] == "sound"


def test_tolerances():
    assert zp.agrees(220.0, 220.5, zp.T_PITCH) and not zp.agrees(220.0, 221.0, zp.T_PITCH)
    assert zp.agrees(6.7, 8.5, zp.T_TIME) and not zp.agrees(292.0, 330.0, zp.T_TIME)       # 2 ms floor, then 10 %
    assert zp.agrees(2.6, 2.9, zp.T_RT60) and zp.agrees(-12.0, -12.9, zp.T_DB) and not zp.agrees("sine", "square", zp.T_SAME)
    assert zp.agrees(None, 1.0, zp.T_DB) is None


# ------------------------------------------------------------ the whole pass, on a fake pedal

def fake_print(manifest, lag_per_module=64, latency=0.012, wave_order=(tone, square, triangle, saw), cv_invert_negates=True):
    """What a pedal that agrees with the catalogue (unless told otherwise) would print for
    the plumbing, chain and delay probes; the rest is silence."""
    line = zp.timeline(manifest)
    audio = np.zeros((int((line["length_s"] + 2) * FS), 2))
    span = {p["key"]: p for p in line["probes"]}
    events = {k: [e for e in line["events"] if p["start_s"] <= e["t"] < p["end_s"]] for k, p in span.items()}

    def fill(key, left, right, start=None, end=None):
        a = span[key]["start_s"] + 0.3 if start is None else start
        b = span[key]["end_s"] if end is None else end
        for ch, make in ((0, left), (1, right)):
            put(audio[:, ch], a, make(b - a))
    fill("P00", lambda s: tone(220, s, 0.9), lambda s: tone(220, s, 0.9))
    fill("P01", lambda s: wave_order[0](220, s, 0.2), lambda s: wave_order[1](220, s, 0.2))
    fill("P02", lambda s: wave_order[2](329.63, s, 0.2), lambda s: wave_order[3](329.63, s, 0.2))
    fill("P07", lambda s: wave_order[0](220, s, 0.2), lambda s: np.clip(wave_order[0](220, s, 0.8), -0.2, 0.2))
    # P03: the pitch follows CC 20 on the left and CC 21 on the right; CCs are forgotten when a patch loads
    cc = {20: 0, 21: 0}
    mine, marks = True, []
    for e in events["P03"] + [{"t": span["P03"]["end_s"], "kind": "end"}]:
        marks.append((e["t"], mine, dict(cc)))
        if e["kind"] == "program":
            mine, cc = e["slot"] == span["P03"]["slot"], {20: 0, 21: 0}
        elif e["kind"] == "cc" and mine:
            cc[e["cc"]] = e["value"]
    for (t0, _, _), (t1, on, state) in zip(marks, marks[1:]):
        if on:
            right = 440 * 2 ** (-state[21] / 127) if cv_invert_negates else 440 * 2 ** (1 - state[21] / 127)
            fill("P03", lambda s: tone(220 * 2 ** (state[20] / 127), s, 0.2), lambda s: tone(right, s, 0.2), t0 + 0.02, t1)
    for key in ("P05", "P06"):
        for i, e in enumerate(x for x in events[key] if x["kind"] == "note"):
            put(audio[:, 0], e["t"] + latency, burst(30 + i))
            put(audio[:, 1], e["t"] + latency + 4 * lag_per_module / FS, burst(30 + i))
    notes = [e for e in events["P16"] if e["kind"] == "note"]
    for i, (e, ms) in enumerate(zip(notes, (4.6, 17.6, 72, 531, 2039))):
        for ch, scale in ((0, 1.0), (1, 1 / 16)):
            put(audio[:, ch], e["t"] + latency, burst(40 + i))
            put(audio[:, ch], e["t"] + latency + ms * scale / 1000, burst(40 + i))
    return audio + 1e-5 * np.random.default_rng(3).standard_normal(audio.shape)


def row(found, probe, fact):
    return next(r for r in found["rows"] if r["probe"] == probe and r["fact"] == fact)


def test_a_pedal_that_agrees_with_the_catalogue_is_confirmed(manifest):
    found = zp.analyze(fake_print(manifest), FS, manifest)
    assert row(found, "P00", "pitch")["ok"] and row(found, "P00", "left minus right")["ok"]
    for probe, byte in (("P01", 0), ("P01", 1), ("P02", 2), ("P02", 3)):
        assert row(found, probe, f"waveform byte {byte}")["ok"] and row(found, probe, f"pitch byte {byte}")["ok"]
    for v in (0, 32, 64, 96, 126, 127):
        assert row(found, "P03", f"CC 20 = {v}")["ok"], v
    assert row(found, "P03", "CC 21 = 0")["reading"].startswith("CV Invert negates")
    assert row(found, "P03", "after leaving and coming back")["reading"] == "CC state is reset when a patch loads"
    lag = row(found, "P05", "right behind left, four modules")
    assert lag["measured"] == 256 and lag["detail"]["per_module_samples"] == 64 and "64 samples" in lag["reading"]
    assert row(found, "P06", "right behind left, four modules")["measured"] == 256
    assert found["note_to_sound_ms"] == pytest.approx(12, abs=1) and "warning" not in found
    assert row(found, "P05", "note to sound")["detail"]["heard"] == 6
    assert all(row(found, "P16", f"delay byte 4, CC 20 = {v}")["ok"] for v in (21, 42, 64, 95, 116))
    byte0 = row(found, "P16", "delay byte 0, CC 20 = 95")
    assert byte0["ratio"] == pytest.approx(1 / 16, rel=0.02) and byte0["reading"].startswith("byte 0 is the 1 s range")
    assert row(found, "P07", "level through +12 dB then -24 dB")["ok"]
    assert row(found, "P07", "waveform through +12, +12 then -36 dB")["ok"] is False        # the clipped side reads squarer
    orders = {o["option"]: o for o in found["proposals"]["option_orders"]}
    assert orders["oscillator.waveform"]["measured_by_byte"] == {"0": "sine", "1": "square", "2": "triangle", "3": "sawtooth"}
    assert orders["oscillator.waveform"]["edit"].startswith("confirmed")
    knobs = [p["knob"] for p in found["proposals"]["curve_points"]["delay16"]]
    assert knobs == sorted(knobs) and len(knobs) == 5
    assert found["stop"] is True          # most of this fake pedal is silence: the stop rule speaks
    silent = row(found, "P19", "RT60, CC 20 = 64")
    assert silent["ok"] is False and "problem" in silent
    json.dumps(found)


def test_a_pedal_that_differs_is_read_as_new_facts(manifest):
    found = zp.analyze(fake_print(manifest, lag_per_module=0, wave_order=(saw, tone, square, triangle), cv_invert_negates=False),
                       FS, manifest)
    waves = next(o for o in found["proposals"]["option_orders"] if o["option"] == "oscillator.waveform")
    assert waves["measured_by_byte"] == {"0": "sawtooth", "1": "sine", "2": "square", "3": "triangle"}
    assert waves["edit"].startswith("reorder") and "P01" in found["probes_disagreeing"]
    assert row(found, "P05", "right behind left, four modules")["reading"] == "no latency per module in this file order"
    assert "1 - x" in row(found, "P03", "CC 21 = 0")["reading"] and row(found, "P03", "CC 21 = 0")["ok"] is False
    assert any(d["probe"] == "P01" and d["measured"] == "sawtooth" for d in found["proposals"]["differs"])


def test_the_recording_must_be_stereo_and_cover_the_pass(manifest):
    with pytest.raises(zp.ProbeError, match="stereo"):
        zp.analyze(np.zeros((FS, 1)), FS, manifest)
    found = zp.analyze(np.zeros((FS * 5, 2)), FS, manifest)
    assert "does not cover" in row(found, "K3", "P00 drones again")["problem"]
    late = zp.analyze(np.concatenate([np.zeros((FS, 2)), fake_print(manifest)]), FS, manifest, offset_s=1.0)
    assert row(late, "P05", "right behind left, four modules")["measured"] == 256


def test_the_smoke_pass_says_go_or_names_the_slot(manifest):
    line = zp.timeline(manifest, smoke=True)
    audio = 1e-5 * np.random.default_rng(4).standard_normal((int((line["length_s"] + 1) * FS), 2))
    for p in line["probes"]:
        start = p["start_s"] + (0.4 if p["drone"] else zp.SMOKE_NOTE_AT_S + 0.01)
        end = p["end_s"] if p["drone"] else p["start_s"] + zp.SMOKE_NOTE_AT_S + zp.SMOKE_NOTE_S
        put(audio[:, 0], start, tone(220, end - start, 0.3))
    found = zp.analyze(audio, FS, manifest, smoke=True)
    assert found["go"] and found["probes_disagreeing"] == []
    assert found["slowest_switch_s"] == pytest.approx(0.4, abs=0.03) and found["settle_s"] == 1.0
    k2 = next(p for p in line["probes"] if p["key"] == "K2")
    audio[int(k2["start_s"] * FS):int(k2["end_s"] * FS)] = 0
    found = zp.analyze(audio, FS, manifest, smoke=True)
    assert not found["go"] and found["probes_disagreeing"] == ["K2"] and "K2" in found["next"]
    audio[int((k2["start_s"] + 1.1) * FS)] = 1.0
    assert row(zp.analyze(audio, FS, manifest, smoke=True), "K2", "makes sound, nothing clips")["measured"] == "clipped"


# ------------------------------------------------------------------------------ the tool

@pytest.fixture
def rig(tmp_path, monkeypatch, manifest):
    from creaper import hardware_sound_tools as hst
    from creaper import hardware_tools as hw
    from creaper import zoia_tools as zt
    calls, asked = [], []
    state = {"changes": []}

    def call(cmd, **params):
        calls.append((cmd, params))
        if cmd == "get_tempo_map":
            return {"start_tempo_bpm": 120.0, "changes": state["changes"]}
        if cmd == "create_midi_item":
            return {"id": "{ITEM}", "start": {"seconds": 2.0, "bar": 2, "beat": 1}}
        return {"audio_running": True, "added": 1}
    monkeypatch.setattr(zt, "call", call)
    monkeypatch.setattr(zt, "confirm_with_user", lambda action, irreversible=False: asked.append(action))
    monkeypatch.setattr(zt, "_store", lambda: tmp_path)
    monkeypatch.setattr(hst, "_link", lambda name: hst.Link(name, {}, out=4, inp=None, channel=2, profile=None))
    monkeypatch.setattr(hst, "_asked", set())
    monkeypatch.setattr(hst.convstate, "allowed", lambda key: False)
    monkeypatch.setattr(hst.convstate, "allow", lambda key: None)
    monkeypatch.setattr(hw, "_sleep", lambda s: calls.append(("sleep", {"seconds": s})))
    (tmp_path / "probes").mkdir()
    (tmp_path / "probes" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return SimpleNamespace(zt=zt, calls=calls, asked=asked, state=state, tmp=tmp_path)


def test_select_sends_the_program_change_waits_then_the_ccs_and_asks_once(rig):
    out = rig.zt.zoia_probe(action="select", name="ZOIA", probe="V2")
    snapshot = next(v for v in json.loads((rig.tmp / "probes" / "manifest.json").read_text())["voices"] if v["key"] == "V2")
    assert out["slot"] == 62 and out["ccs_sent"] == snapshot["cc_snapshot"]
    assert [c[0] for c in rig.calls] == ["send_midi", "sleep", "send_midi"]
    assert rig.calls[0][1] == {"device": 4, "messages": ["C1 3E"], "open_audio": True}
    sent = rig.calls[2][1]["messages"]
    assert all(m.startswith("B1 ") for m in sent) and len(sent) == len(snapshot["cc_snapshot"])
    assert len(rig.asked) == 1 and "Program Change" in rig.asked[0]
    rig.calls.clear()
    rig.zt.zoia_probe(action="select", name="ZOIA", slot=38, ccs={"20": 100}, program_offset=1)
    assert rig.calls[0][1]["messages"] == ["C1 27"] and rig.calls[2][1]["messages"] == ["B1 14 64"]
    assert len(rig.asked) == 1                                         # the standing yes covers the session
    rig.calls.clear()
    rig.zt.zoia_probe(action="select", name="ZOIA", probe="p00")
    assert [c[0] for c in rig.calls] == ["send_midi"]                  # no CCs: no wait
    for bad in ({"slot": 3, "probe": "P00"}, {}, {"probe": "P99"}):
        with pytest.raises(Exception):
            rig.zt.zoia_probe(action="select", name="ZOIA", **bad)


def test_a_refused_select_sends_nothing(rig, monkeypatch):
    def refuse(action, irreversible=False):
        raise ValueError("The user declined")
    monkeypatch.setattr(rig.zt, "confirm_with_user", refuse)
    with pytest.raises(Exception, match="declined"):
        rig.zt.zoia_probe(action="select", name="ZOIA", slot=35)
    assert rig.calls == []


def test_score_writes_one_item_its_events_and_a_region_per_probe(rig):
    out = rig.zt.zoia_probe(action="score", track="ZOIA MIDI")
    kinds = [c[0] for c in rig.calls]
    assert kinds[:4] == ["get_tempo_map", "create_midi_item", "add_midi_cc", "add_midi_notes"] and kinds[4:] == ["add_marker"] * 28
    item = rig.calls[1][1]
    assert item["track"] == "ZOIA MIDI" and item["start_bar"] == 1 and item["length_qn"] == pytest.approx(out["seconds"] * 2)
    assert rig.calls[2][1]["channel"] == 2 and rig.calls[2][1]["events"][0] == {"position": 0.0, "cc": "program", "value": 32}
    assert rig.calls[4][1] == {"name": "P00 Level", "start_seconds": 2.0, "end_seconds": 5.0}
    assert out["ends_on_slot"] == 5 and out["regions"] == 28
    rig.calls.clear()
    assert rig.zt.zoia_probe(action="score", track=1, smoke=True)["seconds"] == pytest.approx(44.0)
    rig.state["changes"] = [{"position": {"seconds": 0.0}}, {"position": {"seconds": 8.0}}]
    with pytest.raises(Exception, match="one tempo"):
        rig.zt.zoia_probe(action="score", track=1)


def test_build_asks_first_names_what_it_replaces_and_keeps_the_manifest(rig):
    backup, card = rig.tmp / "backup", rig.tmp / "card"
    backed_up(backup, used=(0, 5, 41))
    card.mkdir()
    with pytest.raises(Exception, match="hold patches"):
        rig.zt.zoia_probe(action="build", path=str(backup), dest=str(card), first_slot=32, boot_slot=5)
    assert "replacing 41: Mine 41" in rig.asked[-1] and not list(card.iterdir())
    out = rig.zt.zoia_probe(action="build", path=str(backup), dest=str(card), first_slot=6, boot_slot=5, midi_channel=4)
    assert "slots 6-37" in rig.asked[-1] and "(empty now)" in rig.asked[-1]
    assert out["slots"]["P00"] == 6 and out["slots"]["V3"] == 37 and "manifest" not in out["checked"]
    kept = json.loads((rig.tmp / "probes" / "manifest.json").read_text())
    assert kept["midi_channel"] == 4 and kept["first_slot"] == 6
    with pytest.raises(Exception, match="starts on"):
        rig.zt.zoia_probe(action="build", path=str(backup), dest=str(card), first_slot=1, boot_slot=5)


def test_analyze_reads_the_printed_file_and_plan_lists_the_table(rig, manifest):
    path = rig.tmp / "print.wav"
    sf.write(path, fake_print(manifest), FS, subtype="PCM_24")
    found = rig.zt.zoia_probe(action="analyze", path=str(path), detail=False)
    assert all(r["ok"] is False or r.get("reading") or r.get("problem") for r in found["rows"])
    assert any(r["probe"] == "P05" and "64 samples" in (r.get("reading") or "") for r in found["rows"])
    plan = rig.zt.zoia_probe(action="plan")
    assert len(plan["probes"]) == 28 and plan["slots_needed"] == 32 and 200 < plan["pass_seconds"] < 260
    with pytest.raises(Exception, match="analyze needs path"):
        rig.zt.zoia_probe(action="analyze", path=str(rig.tmp / "nothing.wav"))
