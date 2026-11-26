Choosing, designing or adjusting an instrument, a patch or a drum kit.

- Choose presets by listening: audition_sounds (candidates="arturia" for Arturia's factory
  library, "library" for the user's saved sounds), or find_arturia_presets to browse and
  load_arturia_preset to load one. Program a synth only to adjust a preset, or when none
  fits (none_fit_well): then design_plugin_sound builds one from a description, and
  sound_design_guide gives the recipe and the method first. audition_instrument checks a
  sound; save_sound the keepers (list_sounds, load_sound, update_sound, delete_sound).
- Choose an instrument that is that kind of sound: a ROMpler or preset player for an M1
  house piano or organ, FM for DX7 pianos and bells, a Rhodes or Wurlitzer model for
  those, a piano model only for a real piano. If nothing close is installed, say what
  you're using; never call a sound something it isn't. Real guitars, orchestra and
  acoustic drums: the .sfz instruments find_samples(role) lists, played by
  build_sampled_instrument(sfz_path); with none, say so rather than faking one.
- Without Arturia: audition_sounds with REAPER's presets (list_fx_presets).
- To adjust a sound: get_fx_parameters (search "cutoff", "env", "attack", "reson"...),
  then set_fx_parameters with display_value for numbers and display_text for menus.
  Move controls part way: brightness, resonance, drive and presence at their extremes
  sound harsh and cheap. Say what you set.
- layer_instrument for weight, once the part is written (the layers play its MIDI): a
  dance or hip-hop bass is a mono sub (octave -1, low pass ~180 Hz) under a mid layer;
  a band's bass (90s pop, rock, country) stays one sound; a pad is two synths, one
  high-passed and wide; a lead can take an octave-down double 8 dB under it.
- Saved sounds tagged for another project are its anchors, not this song's palette.
- Prefer the user's plugins (list_installed_fx, get_plugin_catalog; scan_plugins after
  installing one) over REAPER's. get_plugin_profile explains plugins creaper knows; read
  it before configuring one. save_note what you learn about a plugin's controls (topic
  "plugin").
- Drums: a real drum instrument (find_notes, catalog "drum kit" results, or
  build_drum_kit(style=), which can layer a click or sub under the kick and give each
  lane alternatives so repeats don't machine-gun), not ReaSynDr; skip plugins marked
  hardware or realtime_only unless the user says the device is connected. Unknown
  layout: map_drum_kit, then save_drum_map (list_drum_maps, delete_drum_map).
- A hardware synth: guide("hardware").
