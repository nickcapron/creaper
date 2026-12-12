"""The zoia_patch tool: designs of every kind kept by name, a preview on the software
twin that measures and judges them against their builder's check, battle sounds left to
code, and the card folder, which asks first with the slots up front and never writes
into a folder that exists. And zoia_probe's backup and compare, which bracket the card
session."""

import json
import typing
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from creaper import zoia
from creaper import zoia_design as zd
from creaper import zoia_probe as zp


@pytest.fixture
def rig(tmp_path, monkeypatch):
    from creaper import zoia_tools as zt
    asked = []
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(zt, "confirm_with_user", lambda action, irreversible=False: asked.append(action))
    monkeypatch.setattr(zt, "_store", lambda: store)
    return SimpleNamespace(zt=zt, asked=asked, tmp=tmp_path, store=store)


def _export(folder, names):
    folder.mkdir()
    for slot, name in names.items():
        (folder / zoia.file_name(slot, name)).write_bytes(b"\x01" * zoia.PATCH_BYTES)


def test_a_voice_is_kept_listed_and_previewed(rig):
    out = rig.zt.zoia_patch(action="voice", sound="acid bass")
    assert out["name"] == "Acid Bass" and out["cc_snapshot"]
    assert [p["name"] for p in rig.zt.zoia_patch(action="list")["patches"]] == ["Acid Bass"]
    again = rig.zt.zoia_patch(action="voice", sound="acid bass")
    assert "replaced" in again
    prev = rig.zt.zoia_patch(action="preview", name="Acid Bass", notes=[["C2", 100, 0, 0.4]])
    audio, fs = sf.read(prev["wav"])
    assert fs == 48000 and audio.shape[1] == 2 and abs(audio).max() > 0.01
    assert not prev["twin"].get("over_full_scale") and prev["twin"]["assumptions"]
    assert prev["kind"] == "subtractive" and prev["notes"][0]["name"] == "C2"


@pytest.mark.parametrize("kind, sound", [("subtractive", "string pad"), ("fm", "fm tine"), ("resonator", "clank"),
                                         ("bed", "radio wash"), ("processor", "tail")])
def test_each_kind_builds_is_kept_listed_and_previewed(rig, kind, sound):
    out = rig.zt.zoia_patch(action="voice", kind=kind, sound=sound)
    assert out["kind"] == kind and out["macros"]
    record = json.loads((rig.store / f"{out['name']}.json").read_text(encoding="utf-8"))
    assert record["kind"] == kind and record["notes"]["cc_snapshot"]
    assert record["notes"]["kind"] == kind and record["notes"]["check"]
    assert record["notes"]["play"] or kind == "processor"       # a processor plays audio in, not notes
    assert [(p["name"], p["kind"]) for p in rig.zt.zoia_patch(action="list")["patches"]] == [(out["name"], kind)]
    prev = rig.zt.zoia_patch(action="preview", name=out["name"])
    audio, fs = sf.read(prev["wav"])
    assert fs == 48000 and abs(audio).max() > 0.001
    assert prev["kind"] == kind and prev["measures"] and isinstance(prev["judge"], list)
    assert [m["name"] for m in prev["macros"]] == [m["name"] for m in out["macros"]]
    if kind == "bed":
        assert "correlation" in prev["measures"] and "prints" in prev


def test_a_library_voice_previews_with_its_own_phrase_and_check(rig):
    """The subtractive builder keeps the contract: preview plays its phrase (a bass line here)
    and judges its check, with no phrase or checks of zoia_tools' own."""
    rig.zt.zoia_patch(action="voice", sound="saw bass")
    record = json.loads((rig.store / "Saw Bass.json").read_text(encoding="utf-8"))
    prev = rig.zt.zoia_patch(action="preview", name="Saw Bass")
    assert [n["name"] for n in prev["notes"]][:2] != ["C3", "E3"]
    assert len(prev["notes"]) == len(record["notes"]["play"])
    assert prev["judge"] == []


def test_a_voice_stored_without_a_phrase_asks_to_be_designed_again(rig):
    rig.zt.zoia_patch(action="voice", sound="saw bass")
    path = rig.store / "Saw Bass.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["notes"]["play"]
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="design it again"):
        rig.zt.zoia_patch(action="preview", name="Saw Bass")


def test_a_preset_that_meets_its_own_check_previews_with_measures_and_no_judge_lines(rig):
    rig.zt.zoia_patch(action="voice", kind="fm", sound="fm bell")
    prev = rig.zt.zoia_patch(action="preview", name="Fm Bell")
    assert prev["judge"] == []
    assert prev["measures"]["stolen_notes"] == 1 and len(prev["measures"]["centroid_over_f0@#1"]) == 2
    assert prev["snapshot"]["passes"] and all(m["moved"] for m in prev["macros"])


def test_an_unknown_preset_names_its_kinds_presets(rig):
    with pytest.raises(ValueError, match="kalimba, bar, struck metal, clank"):
        rig.zt.zoia_patch(action="voice", kind="resonator", sound="gong")
    with pytest.raises(ValueError, match="kind='resonator'"):
        rig.zt.zoia_patch(action="voice", sound="kalimba")


@pytest.mark.parametrize("sound, kind", [("zap", "subtractive"), ("laser", "subtractive"), ("explosion", "subtractive"),
                                         ("laser", "fm")])
def test_battle_sounds_are_left_to_code(rig, sound, kind):
    with pytest.raises(ValueError, match="coded sounds"):
        rig.zt.zoia_patch(action="voice", kind=kind, sound=sound)
    assert rig.zt.zoia_patch(action="list")["patches"] == []


def test_a_riser_builds_as_a_music_transition(rig):
    out = rig.zt.zoia_patch(action="voice", sound="riser")
    assert "music transition" in out["use"] and "game sound" in out["use"]


def test_a_processor_takes_the_users_sound_at_any_rate(rig):
    rig.zt.zoia_patch(action="voice", kind="processor", sound="smear")
    t = np.arange(int(0.5 * 44100)) / 44100
    wav = rig.tmp / "hit.wav"
    sf.write(str(wav), 0.5 * np.sin(2 * np.pi * 220 * t) * np.exp(-6 * t), 44100)
    prev = rig.zt.zoia_patch(action="preview", name="Smear", audio=str(wav))
    assert "hit.wav" in prev["input"] and prev["macros"] == [] and prev["measures"]["input_peak_dbfs"] == pytest.approx(-6.0, abs=0.1)
    rig.zt.zoia_patch(action="voice", kind="resonator", sound="bar")
    with pytest.raises(ValueError, match="played by notes"):
        rig.zt.zoia_patch(action="preview", name="Bar", audio=str(wav))


def test_the_text_takes_its_counts_from_the_code(rig):
    hints = typing.get_type_hints(rig.zt.zoia_probe, include_extras=True)
    n = len(zp.probe_table())
    assert f"the first of the {n + 4} slots ({n + 1} with voice_copies=1)" in hints["first_slot"].__metadata__[0].description
    cc = typing.get_type_hints(rig.zt.zoia_patch, include_extras=True)["first_cc"].__metadata__[0].description
    assert "0, 32, 60-64 skipped" in cc


def test_the_card_question_leads_with_the_slots_and_what_they_replace(rig):
    rig.zt.zoia_patch(action="voice", sound="acid bass")
    base = rig.tmp / "export_folder_with_a_long_name_copied_off_the_card_on_the_desktop"
    _export(base, {0: "Start", 40: "My Looper"})
    out = rig.zt.zoia_patch(action="card", slots={"40": "Acid Bass"}, path=str(base), dest=str(rig.tmp / "to_zoia"))
    assert out["replaces"] == {"40": "My Looper"}
    assert rig.asked[0].startswith("ZOIA card, slots 40: Acid Bass (replaces My Looper)")


def test_the_card_refuses_before_asking(rig):
    rig.zt.zoia_patch(action="voice", sound="acid bass")
    _export(rig.tmp / "exported", {40: "Mine"})
    empty = rig.tmp / "card_root"
    empty.mkdir()
    for kwargs, msg in (({"dest": str(rig.tmp / "exported")}, "already exists"),
                        ({"dest": str(rig.tmp / "new"), "path": str(empty)}, "no exported patches"),
                        ({"dest": str(rig.tmp / "new"), "path": str(rig.tmp / "nowhere")}, "not a folder")):
        with pytest.raises(ValueError, match=msg):
            rig.zt.zoia_patch(action="card", slots={"40": "Acid Bass"}, **kwargs)
    with pytest.raises(ValueError, match="named twice"):
        rig.zt.zoia_patch(action="card", slots={"40": "Acid Bass", "040": "Acid Bass"}, dest=str(rig.tmp / "new"))
    assert rig.asked == [] and (rig.tmp / "exported" / "040_zoia_Mine.bin").exists()


def test_describe_reads_only_patch_files(rig):
    other = rig.tmp / "notes.bin"
    other.write_bytes(b"x" * 100)
    with pytest.raises(ValueError, match="isn't a ZOIA patch file"):
        rig.zt.zoia_patch(action="describe", path=str(other))


def test_windows_device_names_are_not_file_names(rig):
    assert rig.zt._safe("NUL") == "NUL_" and rig.zt._safe("com1.x") == "com1.x_" and rig.zt._safe("Bass") == "Bass"


def _user_export(folder, used=(0, 5, 12)):
    """A folder as the ZOIA exports it: 64 files, most empty."""
    folder.mkdir()
    for slot in range(64):
        patch = zoia.Patch()
        if slot in used:
            patch, _ = zd.compile_patch({"name": f"Mine {slot}", "modules": [{"id": "n", "type": "noise"},
                                                                             {"id": "out", "type": "audio_output"}],
                                         "connections": [["n.out", "out.in_l", "-20 dB"]]})
        (folder / zoia.file_name(slot, patch.name or "zoia")).write_bytes(zoia.build(patch))


def test_backup_refuses_an_existing_folder_before_it_asks_then_asks_before_it_writes(rig):
    _user_export(rig.tmp / "export")
    (rig.tmp / "taken").mkdir()
    for copies, msg in (([str(rig.tmp / "taken")], "already exists"), ([str(rig.tmp / "export" / "in")], "inside the export")):
        with pytest.raises(ValueError, match=msg):
            rig.zt.zoia_probe(action="backup", path=str(rig.tmp / "export"), copies=copies)
    assert rig.asked == []
    copies = [str(rig.tmp / "copy_a"), str(rig.tmp / "copy_b")]
    seen = []          # the question, and whether each copy existed when it was asked
    rig.zt.confirm_with_user = lambda action, irreversible=False: seen.append((action, [Path(c).exists() for c in copies]))
    out = rig.zt.zoia_probe(action="backup", path=str(rig.tmp / "export"), copies=copies)
    assert seen and seen[0][1] == [False, False] and all(c in seen[0][0] for c in copies)
    assert out["safe"] and [c["verified"] for c in out["copies"]] == [True, True]


def test_compare_names_a_user_slot_the_session_changed(rig):
    _user_export(rig.tmp / "export")
    rig.zt.zoia_probe(action="backup", path=str(rig.tmp / "export"), copies=[str(rig.tmp / "backup")])
    (rig.tmp / "card").mkdir()
    built = rig.zt.zoia_probe(action="build", path=str(rig.tmp / "backup"), dest=str(rig.tmp / "card"), first_slot=32,
                              boot_slot=5)
    words = {r["module"]: r["word"] for r in built["saved_words"] if r["slot"] == built["slots"]["P04"]}
    assert words == {"Saved A": 32, "Saved B": 32768}
    after = rig.tmp / "after"
    after.mkdir()
    for f in (rig.tmp / "card" / "cr_probes").glob("*.bin"):
        (after / f.name).write_bytes(f.read_bytes())
    mine = next(after.glob("012_*"))
    patch = zoia.parse(mine.read_bytes())
    patch.connections[0].strength -= 100
    mine.write_bytes(zoia.build(patch))
    found = rig.zt.zoia_probe(action="compare", path=str(after), before=str(rig.tmp / "backup"))
    assert [c["slot"] for c in found["user_slots_changed"]] == [12] and not found["user_slots_ok"]
