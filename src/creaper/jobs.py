"""What creaper does, as jobs: each a guide (guides/<job>.md, its rules and order of work)
and the tools it uses. guide(job) hands both to the model when a job starts.

Why (2026-11-25): Claude Code keeps the first 4,096 characters of a server's
instructions. creaper's were 13,473, so outside the chat panel everything after the song
checklist never arrived: the sound-effect rules started at character 12,890 and the
hardware flow at 8,355. A tool's result isn't cut that way, so the instructions became a
router (instructions.py) and the rules moved here, one home per job (the same advice had
been kept in six places and drifted apart: Fable's review, notes/fable-direction-2026-11-24.md).

The growth rule that goes with it: a new skill is a guide and a check, not a new tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

GUIDES = Path(__file__).with_name("guides")
GUIDE_LIMIT = 6000          # characters in one guide: it's read whole when the job starts


@dataclass(frozen=True)
class Job:
    name: str
    when: str                    # one line, for the router and for guide() with no job
    tools: tuple[str, ...]       # what the job uses beyond the core


# Every job may use these.
CORE = (
    "guide", "get_project_overview", "get_track_details", "find_notes", "save_note", "delete_note", "undo",
    "new_project_tab", "switch_project_tab", "save_project", "create_track", "duplicate_track", "set_track_properties",
    "delete_track",
    "transport", "add_marker", "edit_marker", "delete_marker", "get_fx_parameters", "set_fx_parameter",
    "set_fx_parameters", "add_fx", "remove_fx", "update_fx", "list_installed_fx", "get_plugin_profile", "run_action",
    "insert_audio_file", "edit_item", "split_item", "duplicate_item", "delete_item", "create_midi_item",
    "analyze_audio", "reveal_exports", "set_time_selection",
)

JOBS = {j.name: j for j in (
    Job("song", "a song or a piece of game music (a loop, a cue, a stinger), start to finish", (
        "get_genre_profile", "list_genres", "start_song", "set_tempo", "get_tempo_map", "set_tempo_map",
        "finish_stage", "song_status", "song_map", "audition_sounds", "find_arturia_presets", "load_arturia_preset",
        "audition_instrument", "design_plugin_sound", "save_sound", "list_sounds", "load_sound", "build_song",
        "plan_harmony", "add_genre_groove", "write_bassline", "add_chord_progression", "write_melody",
        "write_counter_melody", "write_answer", "thin_arrangement", "layer_instrument", "apply_feel",
        "add_transitions", "write_automation", "auto_mix", "add_production", "measure_tracks",
        "compare_mix_to_style", "master_to_target", "check_ending", "check_song", "export_mix", "export_stems",
        "check_groove", "measure_structure",
        "save_motif", "list_motifs", "place_motif", "check_vocal_clarity", "sketch_song")),
    Job("parts", "writing or changing notes, chords, harmony and arrangement by hand", (
        "get_genre_profile", "get_scale", "list_scales", "identify_chord", "analyze_progression",
        "suggest_progressions", "reharmonize", "analyze_harmony", "check_voice_leading", "find_modulation",
        "get_rhythm", "harmonize_melody", "plan_harmony", "add_chord_progression", "write_bassline", "write_melody",
        "write_counter_melody", "write_answer", "add_genre_groove", "sketch_song", "add_midi_notes",
        "get_midi_notes", "edit_midi_notes", "delete_midi_notes", "add_midi_cc", "get_midi_cc", "delete_midi_cc",
        "add_program_change", "get_instrument_notes", "add_vibrato", "add_drum_pattern", "map_drum_kit",
        "apply_feel", "add_transitions", "add_production", "thin_arrangement", "song_map")),
    Job("sound", "choosing, designing or adjusting an instrument, a patch or a drum kit", (
        "audition_sounds", "find_arturia_presets", "load_arturia_preset", "audition_instrument",
        "design_plugin_sound", "sound_design_guide", "layer_instrument", "save_sound", "list_sounds", "load_sound",
        "update_sound", "delete_sound", "list_fx_presets", "scan_plugins", "get_plugin_catalog", "build_drum_kit",
        "map_drum_kit", "save_drum_map", "list_drum_maps", "delete_drum_map", "build_sampled_instrument",
        "find_samples")),
    Job("mix", "mixing, mastering and exporting", (
        "auto_mix", "add_part_fx", "add_production", "measure_tracks", "compare_mix_to_style", "show_spectrogram",
        "compare_to_reference", "check_tuning", "master_to_target", "export_mix", "export_stems", "get_routing",
        "set_send", "create_bus", "create_folder", "set_master_send", "setup_sidechain", "add_parallel_compression",
        "split_instrument_outputs", "add_vocal_chain", "write_automation", "read_automation", "clear_automation",
        "freeze_tracks", "measure_structure", "check_song")),
    Job("complaint", "the user dislikes something about a song, a mix or a sound: measure first", (
        "song_map", "measure_structure", "compare_to_reference", "measure_tracks", "compare_mix_to_style",
        "audition_sounds", "find_arturia_presets", "check_groove", "apply_feel", "check_tuning",
        "check_vocal_clarity", "show_spectrogram", "master_to_target", "auto_mix", "analyze_sample")),
    Job("sfx", "sound effects for a game or an app", (
        "export_regions", "analyze_sample", "sound_design_guide", "design_plugin_sound", "audition_instrument",
        "add_midi_notes", "write_automation", "read_automation", "freeze_tracks", "create_hardware_track")),
    Job("hardware", "a hardware synth or effects device played through the audio interface", (
        "setup_hardware", "scan_hardware", "save_hardware", "list_hardware", "forget_hardware", "test_hardware",
        "midi_panic", "calibrate_hardware_latency", "hardware_profile", "sound_design_guide", "read_hardware_patch",
        "set_hardware_params", "write_hardware_program", "load_hardware_sound", "save_hardware_sound",
        "audition_hardware", "create_hardware_track", "print_hardware", "list_inputs", "set_record_settings",
        "zoia_patch", "zoia_probe", "add_program_change", "add_midi_cc")),
    Job("vocals", "words in a song or a game: sung, rapped, robot or spoken", (
        "find_samples", "chop_vocal", "place_loop", "write_vocal_melody", "render_vocalvst", "add_vocal_harmony",
        "export_vocal_midi", "add_robot_vocal", "list_speech_voices", "set_default_voice", "add_spoken_lines",
        "build_sampled_instrument", "add_vocal_chain", "check_vocal_clarity", "build_song")),
    Job("samples", "the user's sample library: loops, one-shots, kits, sampled instruments", (
        "sample_folders", "find_samples", "analyze_sample", "place_loop", "build_drum_kit",
        "build_sampled_instrument")),
    Job("record", "recording audio, takes and track templates", (
        "list_inputs", "set_record_settings", "record", "recording_status", "list_takes", "choose_take",
        "explode_takes", "save_track_template", "list_track_templates", "apply_track_template", "freeze_tracks",
        "setup_hardware", "print_hardware")),
)}


def text(job: str) -> str:
    return (GUIDES / f"{job}.md").read_text(encoding="utf-8").strip()


def find(job: str | None) -> Job | None:
    if not job:
        return None
    key = job.strip().lower()
    return JOBS.get(key) or JOBS.get(ALIASES.get(key, ""))


ALIASES = {"music": "song", "cue": "song", "loop": "song", "stinger": "song", "compose": "song",
           "arrange": "parts", "melody": "parts", "harmony": "parts", "theory": "parts", "drums": "sound",
           "instrument": "sound", "patch": "sound", "preset": "sound", "master": "mix", "export": "mix",
           "fix": "complaint", "feedback": "complaint", "sound effects": "sfx", "sound effect": "sfx",
           "game sounds": "sfx", "synth": "hardware", "microkorg": "hardware", "vocal": "vocals",
           "voice": "vocals", "voiceover": "vocals", "sample": "samples", "recording": "record"}
_SMALL = {"the", "and", "for", "with", "that", "this", "from", "about", "start", "finish", "writing",
          "changing", "something", "user", "dislikes", "first", "through", "played", "their"}


def words_in(text: str) -> set[str]:
    return {w for w in "".join(c if c.isalnum() else " " for c in text.lower()).split()
            if len(w) >= 3 and w not in _SMALL}


def words(job: str) -> set[str]:
    """The words that say a note is about this job: its name, its line and its aliases."""
    j = JOBS[job]
    return words_in(" ".join([j.name, j.when, *(a for a, to in ALIASES.items() if to == job)]))


def router_lines() -> str:
    return "\n".join(f"- {j.name}: {j.when}" for j in JOBS.values())
