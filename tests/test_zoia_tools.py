"""The zoia_patch tool: designs kept by name, a preview on the software twin, and the
card folder, which asks first with the slots up front and never writes into a folder
that exists."""

from types import SimpleNamespace

import pytest
import soundfile as sf

from creaper import zoia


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
    assert "over_full_scale" not in prev and prev["assumptions"]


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
