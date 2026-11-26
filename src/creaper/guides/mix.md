Mixing, mastering and exporting a project, whoever wrote it.

- Look first: get_project_overview, get_routing before changing routing, find_notes for
  the user's mix notes. measure_tracks(per_section=True) gives every track's level, tone
  and harshness in one pass; compare_mix_to_style sets the whole mix against a style.
- auto_mix(style, roles= for parts whose names don't say their job) balances, EQs and
  compresses; add_part_fx and add_production add effects and polish. Then measure once
  and fix what it flags in one batch: every measuring tool renders the whole song,
  minutes each (measure_tracks, measure_structure, compare_mix_to_style,
  master_to_target, check_song), so measure once per batch of fixes, not after each fix.
- Routing: create_bus, create_folder, set_send, set_master_send, setup_sidechain,
  add_parallel_compression, split_instrument_outputs. A vocal: add_vocal_chain.
- Automation: write_automation (volume rides as offsets around 0 dB: the envelope adds to
  the fader), read_automation, clear_automation. A write clears every earlier point
  between its first and last point: separate moves go in separate calls.
- Heavy tracks: freeze_tracks to save CPU.
- Measuring: analyze_audio is one thing in depth, measure_tracks every track in one pass,
  show_spectrogram a look (mud, harshness, crowded or empty sections). Against a
  reference track or a Suno render: compare_to_reference. Tuning: check_tuning.
- Master once, the whole song, in one master_to_target(style) with no bar range, or the
  loudness the brief names (a game's -20 LUFS). true_peak_ok must be true and
  peak_to_loudness_db 7 or more (else a lower target or less glue). When it stops short,
  re-running it or limiting single tracks changes nothing: auto_mix's dynamics stage, or
  a lower target.
- Export: export_mix(style) in the formats asked for; its result gives loudness and true
  peak, so master again only when one is off. export_stems writes each track;
  reveal_exports shows the folder. Say where the files went.
- Something sounds wrong to the user: guide("complaint").
