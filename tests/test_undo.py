"""Taking back a whole turn or tool call: the bridge names every undo step after the turn and
the tool call that made it, undo_group reads them back from REAPER's history, and neither
ever undoes an edit of the user's."""

import json
import os
import threading
import time

import pytest

from creaper import chat, server, timing
from creaper.bridge import Bridge, BridgeError as CallError

if os.environ.get("CI"):
    import lupa.lua54  # noqa: F401
else:
    pytest.importorskip("lupa.lua54", reason="the Lua runtime tests need lupa (pip install -e '.[dev]')")

from lua_harness import Rig  # noqa: E402


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def request(bridge, cmd, turn=None, job=None, **params):
    body = {"id": "t", "cmd": cmd, "params": params, "turn": turn, "job": job}
    answer = json.loads(bridge.parts.request(json.dumps({k: v for k, v in body.items() if v is not None})))
    assert answer["ok"], answer
    return answer.get("result")


def act(bridge, rig, name, turn=None, job=None):
    """One change through the bridge: a REAPER action called `name`."""
    rig.f.action_names[50000] = rig.table({"name": name})
    request(bridge, "run_action", turn, job, command="50000")


def history(rig, project="project A"):
    steps = rig.f.undo[project]
    return list(steps.values()) if steps else []


def undo(bridge, scope, group=None):
    params = {"scope": scope, **({"group": group} if group else {})}
    return request(bridge, "undo_group", **params)


def test_steps_are_named_after_their_turn_and_tool_call(rig):
    bridge = rig.start_bridge()
    act(bridge, rig, "a", "T1", "j1")
    act(bridge, rig, "b", "T1", "j1")
    act(bridge, rig, "c", "T1", "j2")
    act(bridge, rig, "d", None, "j3")       # outside the panel: a tool call is a turn of its own
    act(bridge, rig, "e")                   # an older server sends neither
    assert history(rig) == ["creaper #1.1: a", "creaper #1.1: b", "creaper #1.2: c", "creaper #2.1: d", "creaper: e"]


def test_the_turn_count_goes_on_in_the_next_bridge(rig):
    act(rig.start_bridge(), rig, "a", "T1", "j1")
    act(rig.start_bridge(), rig, "b", "T2", "j1")
    assert history(rig) == ["creaper #1.1: a", "creaper #2.1: b"]
    assert rig.f.ext["creaper/undo_turn"][2]    # over a restart of REAPER too: a project can keep its history


def test_a_turn_is_undone_whole_and_nothing_under_it(rig):
    bridge = rig.start_bridge()
    rig.f.edit("Move item")
    act(bridge, rig, "old", "T1", "j1")
    for n in range(120):
        act(bridge, rig, f"step {n}", "T2", f"j{n // 60}")
    done = undo(bridge, "turn")
    assert len(done["undone"]) == 120 and done["undone"][0] == "step 119"
    assert done["complete"] is True and "more" not in done
    assert history(rig) == ["Move item", "creaper #1.1: old"]


def test_a_tool_call_is_undone_without_the_rest_of_its_turn(rig):
    bridge = rig.start_bridge()
    act(bridge, rig, "a", "T1", "j1")
    act(bridge, rig, "b", "T1", "j2")
    act(bridge, rig, "c", "T1", "j2")
    done = undo(bridge, "tool")
    assert done["undone"] == ["c", "b"] and done["complete"] is True
    assert history(rig) == ["creaper #1.1: a"]


def test_the_users_edit_on_top_is_left_alone(rig):
    bridge = rig.start_bridge()
    act(bridge, rig, "a", "T1", "j1")
    rig.f.edit("Adjust track volume")
    done = undo(bridge, "turn")
    assert not done["undone"] and done["next_step"] == "Adjust track volume"
    assert history(rig) == ["creaper #1.1: a", "Adjust track volume"]


def test_the_users_edit_in_the_middle_stops_it_and_is_said(rig):
    bridge = rig.start_bridge()
    act(bridge, rig, "a", "T1", "j1")
    rig.f.edit("Adjust track volume")
    act(bridge, rig, "b", "T1", "j1")
    done = undo(bridge, "turn")
    assert done["undone"] == ["b"] and done["complete"] is False and done["next_step"] == "Adjust track volume"


def test_a_click_on_an_item_does_not_stand_in_the_way(rig):
    bridge = rig.start_bridge()
    act(bridge, rig, "a", "T1", "j1")
    rig.f.edit("Change media item selection")
    act(bridge, rig, "b", "T1", "j1")
    rig.f.edit("Change media item selection")
    done = undo(bridge, "turn")
    assert done["undone"] == ["b", "a"] and done["complete"] is True and history(rig) == []


def test_a_click_above_the_users_own_edit_is_put_back(rig):
    bridge = rig.start_bridge()
    rig.f.edit("Adjust track volume")
    rig.f.edit("Change media item selection")
    assert not undo(bridge, "turn")["undone"]
    assert history(rig) == ["Adjust track volume", "Change media item selection"]


def test_a_long_undo_works_in_pieces(rig):
    bridge = rig.start_bridge()
    act(bridge, rig, "old", "T1", "j1")
    for n in range(10):
        act(bridge, rig, f"step {n}", "T2", "j1")
    rig.f.undo_seconds = 1.0
    total, pieces, group = 0, 0, None
    while True:
        part = undo(bridge, "turn", group)
        total, pieces, group = total + len(part["undone"]), pieces + 1, part["group"]
        if not part.get("more"):
            break
    assert total == 10 and pieces > 2 and part["complete"] is True
    assert history(rig) == ["creaper #1.1: old"]


def test_an_action_that_changes_nothing_leaves_no_step_and_undo_itself_is_not_wrapped(rig):
    bridge = rig.start_bridge()
    rig.f.changed = False
    act(bridge, rig, "Transport: Stop", "T1", "j1")
    rig.f.changed = True
    rig.f.action_names[40029] = rig.table({"name": "Edit: Undo"})
    request(bridge, "run_action", "T1", "j1", command="40029")
    assert history(rig) == []


def test_reaper_is_told_about_midi_edits_or_they_would_leave_no_undo_step(rig):
    bridge = rig.start_bridge()
    rig.lua.execute("""
      touch = function(F, reaper)
        local item = reaper.CreateNewMIDIItemInProj(F.tracks[1], 0, 4, true)
        local take = reaper.GetActiveTake(item)
        reaper.MIDI_InsertNote(take, false, false, 0, 480, 0, 60, 100, false)
        return item.guid
      end
    """)
    rig.lua.eval("function(F) F.new_track('Keys') F.new_track('A') F.new_track('B') end")(rig.f)
    guid = rig.lua.eval("function(F) return touch(F, reaper) end")(rig.f)
    act(bridge, rig, "an action isn't a place for it", "T1", "j1")
    assert list(rig.f.marked.values()) == []
    request(bridge, "delete_track", "T1", "j2", track="A")
    assert list(rig.f.marked.values()) == [guid]                 # once, however many edits
    request(bridge, "delete_track", "T1", "j3", track="B")
    assert list(rig.f.marked.values()) == [guid]


def test_a_turn_that_changed_two_tabs_says_so(rig):
    bridge = rig.start_bridge()
    act(bridge, rig, "a", "T1", "j1")
    rig.f.project = "project B"
    act(bridge, rig, "b", "T1", "j1")
    done = undo(bridge, "turn")
    assert done["undone"] == ["b"] and done["other_tabs"] is True
    assert history(rig) == ["creaper #1.1: a"]


def test_a_save_under_a_new_name_in_the_turn_is_never_a_whole_undo(rig, tmp_path, monkeypatch):
    bridge = rig.start_bridge()
    act(bridge, rig, "a", "T1", "j1")
    target = tmp_path / "song.rpp"
    rig.lua.execute("""
      function reaper.CountTracks() return 0 end
      function reaper.GetMasterTrack() return nil end
      function reaper.TrackFX_GetCount() return 0 end
      function reaper.Main_SaveProjectEx(_, path) io.open(path, "w"):close() end
      function reaper.IsProjectDirty() return 0 end
      function reaper.GetProjectName() return "song.rpp" end
    """)
    rig.lua.eval("function(F) reaper.Main_openProject = function() F.undo = {} end end")(rig.f)   # as REAPER does
    request(bridge, "save_project", "T1", "j2", mode="as", path=target.as_posix())
    act(bridge, rig, "b", "T1", "j3")
    done = undo(bridge, "turn")
    assert done["undone"] == ["b"] and done["complete"] is False and "next_step" not in done


# ------------------------------------------------------------------- the server's side

def test_a_tool_inside_a_tool_is_the_same_job_and_the_panel_names_the_turn(monkeypatch):
    monkeypatch.delenv("CREAPER_TURN", raising=False)
    assert timing.undo_group() == {}
    outer = timing.begin("auto_mix")
    job = timing.undo_group()["job"]
    inner = timing.begin("add_fx")
    assert timing.undo_group() == {"job": job}
    timing.finish(inner, True)
    monkeypatch.setenv("CREAPER_TURN", "abc")
    assert timing.undo_group() == {"job": job, "turn": "abc"}
    timing.finish(outer, True)
    second = timing.begin("add_fx")
    assert timing.undo_group()["job"] != job
    timing.finish(second, True)


def test_the_undo_tool_asks_until_it_is_done(monkeypatch):
    asked, answers = [], [{"group": "4", "undone": ["b"] * 20, "more": True},
                          {"group": "4", "undone": ["a"], "complete": True, "next_step": "Move item"}]
    monkeypatch.setattr(server, "call", lambda cmd, timeout=30.0, **p: asked.append((cmd, p)) or answers.pop(0))
    out = server.undo(scope="turn")
    assert asked == [("undo_group", {"scope": "turn", "group": None}), ("undo_group", {"scope": "turn", "group": "4"})]
    assert out["steps_undone"] == 21 and len(out["undone"]) == 13 and "note" not in out


@pytest.mark.parametrize("answer, said", [
    ({"undone": [], "next_step": "Adjust track volume"}, "Ask the user"),
    ({"undone": []}, "nothing to undo"),
    ({"group": "4", "undone": ["a"], "complete": False, "next_step": "Adjust track volume"}, "stopped at \"Adjust"),
    ({"group": "4", "undone": ["a"], "complete": False}, "history ends"),
])
def test_the_undo_tool_says_what_stopped_it(monkeypatch, answer, said):
    monkeypatch.setattr(server, "call", lambda cmd, timeout=30.0, **p: answer)
    assert said in server.undo(scope="turn")["note"]


def test_each_panel_turn_has_its_own_name_and_claude_hears_about_an_undo(tmp_path, monkeypatch):
    prompts, turns = [], []

    def fake_run(cmd, prompt, cwd, translator, cancel):
        prompts.append(prompt)
        turns.append(json.loads((cwd / "mcp.json").read_text())["mcpServers"]["creaper"]["env"]["CREAPER_TURN"])
        translator.got_result = True
        return 0, "", False

    monkeypatch.setattr(chat, "find_claude", lambda configured=None: "claude")
    monkeypatch.setattr(chat, "run_claude", fake_run)
    chat._turn({"prompt": "hi"}, tmp_path, None, lambda **e: None)
    chat._turn({"prompt": "hi", "undone_steps": 97}, tmp_path, None, lambda **e: None)
    assert turns[0] and turns[0] != turns[1]
    assert prompts[0] == "hi" and prompts[1].startswith("hi\n") and "97 undo step(s)" in prompts[1]


# ------------------------------------------------------------------- a command out of time

@pytest.mark.parametrize("taken", [False, True])
def test_a_timeout_says_whether_reaper_had_started(tmp_path, taken):
    (tmp_path / "bridge.json").write_text(json.dumps({"protocol": 2, "time": time.time()}))
    stop = threading.Event()

    def claim():
        while not stop.is_set():
            for path in (tmp_path / "requests").glob("*.json"):
                path.rename(path.with_suffix(".claimed"))
            time.sleep(0.005)

    if taken:
        threading.Thread(target=claim, daemon=True).start()
    try:
        with pytest.raises(CallError) as error:
            Bridge(tmp_path).call("add_fx", timeout=0.4)
    finally:
        stop.set()
    assert ("may still finish" in str(error.value)) is taken
    assert ("safe to try again" in str(error.value)) is not taken
