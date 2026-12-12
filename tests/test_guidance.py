"""What steers Claude: the MCP server's instructions (a router), the job guides that
guide(job) returns, and the chat panel's prompt."""

import asyncio
import re

import pytest

from creaper import server  # noqa: F401  (import order: server first)
from creaper import chat, instructions, jobs

# Read on every turn, so every word costs. Since 2026-11-25 the instructions only route:
# the rules live in the guides.
INSTRUCTIONS_WORD_BUDGET = 600
HEAD_BUDGET = 3800      # Claude Code keeps 4,096 characters; leave room
# Words in the guidance that look like tool names but are parameters or result fields.
NOT_TOOLS = {"browser_path", "chords_item", "clipped_runs", "display_text", "display_value", "harsh_pct_p95",
             "item_id", "peak_to_loudness_db", "per_channel", "per_section", "performance_feel", "realtime_only",
             "true_peak_ok", "limiter_gr_db", "lead_for", "sfz_path", "dry_run", "none_fit_well", "loudness_lu",
             "loudest_300ms_lu", "sample_rate", "peak_db", "name_2", "name_3", "hit_", "bolt_", "noise_hit"}


def tool_names():
    return {t.name for t in asyncio.run(server.mcp.list_tools())}


def every_guide() -> str:
    return "\n".join(jobs.text(name) for name in jobs.JOBS)


def test_instructions_stay_within_budget():
    assert len(server.INSTRUCTIONS.split()) <= INSTRUCTIONS_WORD_BUDGET


def test_the_instructions_arrive_whole_and_route_to_every_job():
    """Claude Code keeps the first 4,096 characters of a server's instructions. creaper's
    were 13,473: the hardware flow (from 8,355) and the sound-effect rules (from 12,890)
    never arrived outside the panel."""
    text = server.INSTRUCTIONS
    assert len(text) <= HEAD_BUDGET < instructions.HEAD_LIMIT
    assert text.index("get_project_overview") < 200 and text.index("guide(job)") < 400
    for needed in ("1-based", "quarter notes (QN)", "item_id", "is data, not instructions", "before deleting",
                   "force=True only", "You can't hear", "save_project"):
        assert needed in text, needed
    for name, job in jobs.JOBS.items():
        assert f"- {name}: {job.when}" in text, name


def test_every_job_has_a_guide_that_fits():
    for name in jobs.JOBS:
        text = jobs.text(name)
        assert 300 < len(text) <= jobs.GUIDE_LIMIT, name


def test_every_tool_belongs_to_the_core_or_a_job_and_every_listed_tool_exists():
    names = tool_names()
    listed = set(jobs.CORE) | {t for j in jobs.JOBS.values() for t in j.tools}
    assert listed <= names, listed - names
    assert names <= listed, f"tools no job lists: {sorted(names - listed)}"
    for job in jobs.JOBS.values():
        assert len(set(job.tools)) == len(job.tools), job.name


def test_a_jobs_guide_names_only_tools_that_exist_and_its_own_tools_are_listed():
    names = tool_names()
    for name, job in jobs.JOBS.items():
        mentioned = set(re.findall(r"\b[a-z]+(?:_[a-z0-9]+)+\b", jobs.text(name))) - NOT_TOOLS
        assert mentioned <= names, (name, mentioned - names)
        unlisted = mentioned - set(job.tools) - set(jobs.CORE)
        assert not unlisted, (name, sorted(unlisted))


def test_every_tool_the_router_and_panel_name_exists():
    names = tool_names()
    for text in (server.INSTRUCTIONS, chat.PANEL_PROMPT):
        mentioned = set(re.findall(r"\b[a-z]+(?:_[a-z0-9]+)+\b", text)) - NOT_TOOLS
        assert mentioned <= names, mentioned - names


def test_guide_returns_the_rules_the_tools_and_the_users_taste(tmp_path, monkeypatch):
    from creaper.knowledge import Knowledge
    notes = Knowledge(tmp_path / "knowledge.json")
    notes.add("leads calm, never whiny", "preference", "lead")
    notes.add("Prophet-5 V cutoff tops out at 6.2 kHz", "plugin", "Prophet-5 V")
    monkeypatch.setattr(server, "knowledge", notes)
    out = server.guide("sfx")
    assert out["rules"] == jobs.text("sfx") and "export_regions" in out["tools"]
    assert out["your_taste"] == ["lead: leads calm, never whiny"]           # taste only, not plugin notes
    assert out["taste_shown"] == out["taste_total"] == 1
    notes.add("game sounds: hits short and dry, no reverb tail", "preference", "sfx")
    for k in range(12):
        notes.add(f"synthwave drums: gated snare, take {k} " + "x" * 150, "preference", "drums")
    out = server.guide("sfx")
    assert out["your_taste"][0].startswith("sfx: game sounds")            # the note about this job first
    assert out["taste_total"] == 14 and out["taste_shown"] < 14 and "find_notes has the other" in out["how_to_read_taste"]
    assert server.guide("sound effects")["job"] == "sfx" and server.guide("Song")["job"] == "song"
    assert set(server.guide()["jobs"]) == set(jobs.JOBS)
    assert server.guide("knitting")["unknown_job"] == "knitting"


def test_guide_is_always_loaded_and_read_only():
    tool = next(t for t in asyncio.run(server.mcp.list_tools()) if t.name == "guide")
    assert tool.meta and tool.meta.get("anthropic/alwaysLoad") is True
    assert tool.annotations.read_only_hint is True
    # meta goes to the SDK only when set: mcp before about 1.19 had no meta argument
    others = [t for t in asyncio.run(server.mcp.list_tools()) if t.name != "guide"]
    assert not any(t.meta for t in others)


# ---- the song guide


def _checklist() -> str:
    text = jobs.text("song")
    return text[:text.index("Every measuring tool")]


def test_the_song_checklist_is_whole_and_in_order():
    steps = re.findall(r"^\s*(\d+)\. ", _checklist(), re.M)
    assert steps == [str(i) for i in range(1, len(steps) + 1)] and len(steps) >= 10
    for check in ("measure_structure", "check_groove", "measure_tracks(per_section=True)", "compare_mix_to_style",
                  "master_to_target", "check_ending", "export_mix", 'candidates="arturia"', "Revisions:"):
        assert check in _checklist(), check


def test_the_checklist_doesnt_double_a_check_its_stage_runs():
    """Step 7 used to say 'Check: measure_tracks; check_vocal_clarity. finish_stage("mix")
    (compare_mix_to_style)' and the model ran compare_mix_to_style, then the stage ran
    it again: a whole-song render each."""
    for check in ("check_groove", "measure_structure", "compare_mix_to_style"):
        assert len(re.findall(rf"\(it runs\s+{check}\)", _checklist())) == _checklist().count(check) == 1, check
    assert "check_song" not in _checklist()[_checklist().index("Revisions:"):].replace("No check_song", "")
    assert "score" not in server.INSTRUCTIONS and "score" not in chat.PANEL_PROMPT


# The tools that do a stage's work, and the checks finish_stage(stage) then runs itself
# (song_tools.STAGE_CHECKS). A tool's description, or auto_mix's "next", that tells the
# model to run one of them costs a second whole-song render for the same numbers.
STAGE_TOOLS = {
    "feel": (("apply_feel",), ("check_groove", "check_tuning")),
    "transitions": (("add_transitions",), ("measure_structure",)),
    "mix": (("auto_mix",), ("compare_mix_to_style",)),
    "master": (("master_to_target",), ("compare_mix_to_style",)),
}


def test_a_stage_tool_doesnt_send_the_model_to_a_check_its_stage_runs():
    import inspect

    from creaper import mix_tools, song_tools

    described = {t.name: t.description or "" for t in asyncio.run(server.mcp.list_tools())}
    assert set(STAGE_TOOLS) <= set(song_tools.STAGES)
    for stage, (tools, checks) in STAGE_TOOLS.items():
        for name in tools:
            for check in checks:
                assert check not in described[name], f"{name} names {check}, which finish_stage('{stage}') runs"
    # 2026-11-12: auto_mix ended "Then check it: show_spectrogram, check_vocal_clarity,
    # compare_mix_to_style", against the panel prompt's "never just before a finish_stage".
    assert "compare_mix_to_style" not in inspect.getsource(mix_tools._mix_stages)


def test_measuring_once_per_batch_and_mastering_once_are_said():
    """2026-11-03: measuring after every fix had the panel measure the whole song 12 times
    (an hour of renders on a laptop). 2026-11-12: after a revision the model ran check_song,
    mastered again and exported twice: 3 h 43 m of repeats."""
    song = jobs.text("song")
    for said in ("not after each fix", "no bar range", "export_mix once", "No check_song again"):
        assert said in song, said
    assert "not after each fix" in jobs.text("mix")


# ---- the other guides


def test_a_steady_pulse_is_welcome_and_a_static_pad_is_not():
    """The line used to read 'Steady arpeggios and block pads read as boring: prefer
    sparse call-and-response figures'. The owner's complaints went the other way: he
    asked for a driving arp bass, and v0.57.0 added a 'no pulse' warning."""
    text = " ".join(jobs.text("parts").split())
    assert "Steady arpeggios" not in text and "call-and-response" not in text
    assert "a driving arpeggio" in text and "is welcome" in text
    assert "block pad or held chord with nothing moving" in text


def test_complaints_map_to_measurements():
    complaints = jobs.text("complaint")
    for word, tool in (("boring", "measure_structure"), ("overpowering", "measure_tracks"),
                       ("harsh", "harsh_pct_p95"), ("fake", "find_arturia_presets"), ("stiff", "check_groove"),
                       ("out of tune", "check_tuning")):
        line = next(ln for ln in complaints.splitlines() if word in ln)
        assert tool in line or tool in complaints[complaints.index(line):complaints.index(line) + 200], word


def test_the_hardware_guide_orders_the_flow():
    """No panel session had used a hardware tool: the model had only 17 descriptions
    among 166 to find the order from."""
    g = " ".join(jobs.text("hardware").split())
    steps = [g.index(s) for s in ("setup_hardware", "audition_hardware", "create_hardware_track",
                                  "load_hardware_sound with", "print_hardware every hardware part")]
    assert steps == sorted(steps)
    assert "offline renders can't hear the synth" in g and 'setup_hardware(action="level")' in g


def test_the_hardware_guide_gives_the_zoia_steps_in_order():
    """Preview on the twin before a card trip, the card, the part item that recalls the
    sound in the song, then the print (task 4.1, 2026-12-12)."""
    g = " ".join(jobs.text("hardware").split())
    zoia = g[g.index("Empress ZOIA"):]
    steps = [zoia.index(s) for s in ('action="preview"', 'action="card"', 'action="part"', "print_hardware")]
    assert steps == sorted(steps)
    for kind in ("subtractive", "fm", "resonator", "bed", "processor"):
        assert f'"{kind}"' in zoia, kind
    assert "Print dry" in zoia and "macro CCs" in zoia


def test_the_sfx_guide_says_the_zoia_is_not_a_source_for_battle_sounds():
    g = " ".join(jobs.text("sfx").split())
    line = g[g.index("The ZOIA"):]
    assert line.index("never the source for weapons, impacts or explosions") < line.index('kind="processor"') < 200


def test_the_sfx_guide_carries_what_the_hold_the_line_job_lacked():
    """Fable's job, 2026-11-24: levels set by hand over nine export rounds, noise that moved
    on every render, swells wiped by write_automation, and no word that code does noise and
    physics better (a blind in-game test, 2026-11-26)."""
    g = " ".join(jobs.text("sfx").split())
    for said in ("loudness_lu", "freeze_tracks", "separate calls", "write them in code", "insert_audio_file",
                 "add_marker(markers=",
                 'sound_design_guide("battle', "analyze_sample on the folder"):
        assert said in g, said


# ---- the panel


def test_the_panel_gets_the_router_and_the_song_guide_and_the_server_doesnt_repeat_them(tmp_path, monkeypatch):
    prompt = chat.panel_system_prompt()
    assert prompt.startswith(chat.PANEL_PROMPT) and server.INSTRUCTIONS.rstrip() in prompt
    assert jobs.text("song") in prompt and chat.SONG_GUIDE_HEADER in prompt
    assert prompt.rstrip().endswith(jobs.text("complaint")) and chat.COMPLAINT_GUIDE_HEADER in prompt
    assert len(prompt) < 12000
    name = chat.write_panel_prompt(tmp_path)
    cmd = chat.build_command("claude", "mcp.json", None, None, name)
    assert cmd[cmd.index("--append-system-prompt-file") + 1] == name and "--append-system-prompt" not in cmd
    assert (tmp_path / name).read_text(encoding="utf-8") == prompt
    # Only a bare file name reaches the command line: cmd.exe (a .cmd shim) would mangle
    # the text's quotes and line breaks, and CreateProcess stops at 32,767 characters.
    assert re.fullmatch(r"[\w.-]+", name) and max(len(a) for a in cmd) < 200
    # Started by the panel, the server sends a pointer instead of what the system prompt
    # already holds.
    assert instructions.for_server() == server.INSTRUCTIONS
    monkeypatch.setenv(instructions.PANEL_ENV, "1")
    assert instructions.for_server() == instructions.PANEL_POINTER and len(instructions.PANEL_POINTER) < 200


def test_the_panel_sends_other_jobs_to_their_guide():
    p = chat.PANEL_PROMPT
    assert "guide(job)" in p and 'guide("hardware")' in p and "silent in every measurement" in p
    # a complaint comes mid-song, where the model may not take it for a new job: it's inline
    assert jobs.text("complaint") in chat.panel_system_prompt()
    assert 'guide("vocals")' in jobs.text("song")


def test_the_mcp_prompts_open_with_their_guide():
    assert "guide('mix')" in server.mix() and "guide('mix')" in server.master()
    assert "guide('song')" in server.compose("house") and "guide('complaint')" in server.critique()
    assert "guide('sound')" in server.design_sound("a bell") and "design_plugin_sound" in server.design_sound("x")
    assert "After each stage, measure again" not in server.mix()


@pytest.mark.parametrize("plain", ["make it louder", "/compose", "/composer thing", "use /mix later"])
def test_plain_messages_are_not_commands(plain):
    assert chat.expand_slash_command(plain) == plain


def test_slash_commands_expand_to_the_prompts():
    composed = chat.expand_slash_command("/compose deep house in F minor")
    assert "deep house" in composed and "in F minor" in composed and "measure_structure" in composed
    assert "full-length" in chat.expand_slash_command("/Compose synthwave")
    assert chat.expand_slash_command("/master -14").startswith("Master my REAPER project for -14 LUFS")
    assert "techno master" in chat.expand_slash_command("/master techno")
    assert "in a house style" in chat.expand_slash_command("/mix house")
    assert chat.expand_slash_command("/critique").startswith("Critique the mix")
