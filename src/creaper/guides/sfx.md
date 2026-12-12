Sound effects for a game or an app.

- The spec first: each sound's file name, how many variations, how loud by kind, mono or
  stereo, sample rate and bit depth. Ask for it, or read it from the game's own files if
  you can see them. find_notes for what the user said about the game's sounds before.
- Pick the source per sound, and say why. Noise and physics (explosions, impacts, gunfire,
  debris, engines, whooshes): when you can write and run code, write them in code (numpy,
  seeded, in a work folder): sound_design_guide("coded sounds") has the rules. A full
  battle set synthesised here from stock synths and noise bursts was heard in a real
  game's scenes as "Atari or 80s arcade", against a code-made set the player called great
  (2026-11-26). What made it arcade, and code can do it too: tones that hold or step in
  pitch, noise bursts with one decay, little under 80 Hz, tails nearly the same left and
  right. Bring code-made sounds here (insert_audio_file) for what REAPER adds: a project
  the user can open and change by ear, their own effect plugins or hardware, the levelled
  export. Stock effects do nothing code can't: don't process for show.
  Without code: the noise layers here are add_fx 'JS: creaper/noise_hit.jsfx' (one burst
  per note, decay from 1 ms, filters and a sweep in Hz); tell the user the result may
  sound synthetic. Played sounds (interface sounds, horns, chimes, anything with a note in
  it), a hardware synth, an effects chain: build them here.
- The ZOIA pedal is never the source for weapons, impacts or explosions: it plays
  code-made sounds through its effects (kind="processor"), and makes continuous textures
  and interface tones (guide("hardware")).
- One project per family (new_project_tab). Each sound in its own region named as its
  file, all the regions in one add_marker(markers=[...]). 2-4 variations of each, named as
  the game expects (e.g. name, name_2, name_3): each differs (another layer, 1-2 semitones, another envelope);
  the game picks one at random. duplicate_track copies a built layer with its chain.
- Build by layers, each its own track, never one patch: sound_design_guide("battle
  sounds") for weapons, impacts and explosions, sound_design_guide("game sounds") for an
  interface set (one key, one reverb, quiet frequent clicks). design_plugin_sound per
  layer (audition_instrument to check it), or a hardware synth (guide("hardware")).
  Balance the layers with track volume, not velocity (a designed patch may ignore it) or
  the master.
- Noise differs on every render: give the Noise Hit a seed, or freeze_tracks other noise
  layers before measuring or levelling, or each export moves.
- Targets: when the game already has sounds the user likes, those are the target, not
  outside numbers. analyze_sample on the folder gives each kind's level, low end,
  brightness, tail and width: stay close and improve inside them (a set built to a
  "professional" balance, less sub and more 80-300 Hz, lost by ear to the user's own
  sub-heavy set). Take levels from the files, not from numbers in the game's scripts: a
  game's own meter can differ from the standard one creaper uses (one game's read booms
  up to 2.6 dB louder).
- Export once: export_regions(folder, sample_rate=, loudness_lu={'bolt_*': -14.5,
  'hit_*': -15.5}) levels each file by its loudest 300 ms (K-weighted, as games do) with
  its peaks held under peak_db. Every file reports loudest_300ms_lu, so don't measure them
  again. Fix what its problems name (a cut tail, a boom that is only a low sine, a sound
  too short or spiky to reach its level), not the levels. stereo= and loops= for beds.
- Files made anywhere else (code, another tool, a library): analyze_sample on the folder
  measures every file in one call.
- write_automation clears every earlier point between its first and last point:
  separate moves go in separate calls.
- Real-world sounds (crowds, footsteps, voices) need recordings: say so rather than fake
  them (guide("record")).
- Build from synth oscillators and noise or the user's own recordings: factory sample
  content (Arturia's included) is licensed for music made with it, usually not for
  shipping as a game's raw sound files.
- save_project, and say where the files went.
