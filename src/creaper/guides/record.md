Recording audio (the user's voice, a guitar, a hardware synth), takes, and track templates.

- list_inputs shows the interface's inputs; set_record_settings sets the track's input,
  monitoring and format. Before recording, set the input level with the user (a hardware
  synth: setup_hardware(action="level")), one physical action per message.
- record starts and stops a take over a time range (set_time_selection), recording_status
  says what's happening.
- Takes: list_takes, choose_take, explode_takes.
- Track templates: save_track_template, list_track_templates, apply_track_template.
- freeze_tracks renders heavy tracks to audio (and back with unfreeze).
- A hardware synth's parts: guide("hardware") (print_hardware records them).
