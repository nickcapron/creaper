A hardware synth or effects device, played by creaper through the user's audio interface.

- Start with setup_hardware when the user mentions one: it checks REAPER's audio and MIDI
  settings and walks the user through fixing them. scan_hardware finds connected devices,
  save_hardware keeps one (list_hardware, forget_hardware); test_hardware checks a note
  gets through; midi_panic stops stuck notes; calibrate_hardware_latency once per setup.
- Ask the user for one physical action per message (a cable, a knob, a button) and wait.
- Before any recording, set the interface's input level with the user:
  setup_hardware(action="level").
- The synth's sound: sound_design_guide(sound, synth=) first (the method and recipe, in the
  synth's own values when it has a profile: hardware_profile). Then write_hardware_program
  or set_hardware_params; read_hardware_patch reads what's on it; load_hardware_sound and
  save_hardware_sound move sounds in and out of creaper's library.
- After every change to the synth's sound (set_hardware_params, load_hardware_sound) run
  audition_hardware: it records the synth, the only way you hear it.
- In a song the part lives on a create_hardware_track pair, and load_hardware_sound with
  track and bar writes the sound into the song so the part recalls it.
- Before mixing, measuring or exporting, print_hardware every hardware part: offline
  renders can't hear the synth, so an unprinted part is silent in every measurement and
  in the export.
- Recording settings and inputs: list_inputs, set_record_settings (guide("record")).
- The Empress ZOIA (a modular synth and effects pedal) takes patches only from its microSD
  card, and Program Change and CCs over MIDI. zoia_patch(action="voice", kind=, sound=)
  builds one: "subtractive" (a sound_design_guide sound: basses, leads, pads), "fm" (bells,
  tines, alien tones), "resonator" (tuned percussion, struck metal), "bed" (an ambience,
  printed at three Tension settings), "processor" (a sound made elsewhere, played through
  the pedal); action="design" any other patch. Then, in this order:
  1. action="preview" plays it on creaper's model of the pedal and judges it: fix what its
     judge lines name before a card trip.
  2. action="card" writes the folder the user imports (Config > Patches from SD), their
     own exported patches as the base so no slot is lost. creaper remembers the slots.
  3. On a create_hardware_track pair, action="part" (track=, bar=) at the part's first bar
     writes the slot's Program Change and, after the settle time, its CC snapshot (the
     designed sound). Then the notes, from the time it gives.
  4. print_hardware. Print dry: delay and reverb in time with the song go in REAPER.
  Shape the sound with the macro CCs (add_midi_cc), not new card trips.
- Nothing about the ZOIA is confirmed on a pedal until its first card session:
  zoia_probe(action="plan") lists the test batch; build, select, score and analyze run it, in
  that tool's order. zoia_probe(action="select") also puts any slot and its CC snapshot under
  the user's hands before a level check or an audition.
