Making a song or a piece of game music (a loop, a cue, a stinger). A song request means a
finished, full-length track. Work in this order. finish_stage(stage) runs the stage's checks
and refuses on a fail, so don't run the same check just before it.
 1. Brief: find_notes (the user's taste), get_genre_profile (tempo, keys, form, sounds,
    mix). Say the plan: genre, tempo, key, length in bars.
 2. Form: new_project_tab, start_song(brief, genre, length), set_tempo, then a named
    region for every section, bar for bar from the profile's form, in one
    add_marker(markers=[...]). Never shorten sections; to reach the length, add one.
    finish_stage("form").
 3. Sounds: for each part, on a track named Drums, Bass, Chords (or Pad, Keys), Lead or
    Counter, audition_sounds(candidates="arturia", role, style, character) chooses by
    listening among Arturia's presets; candidates="library" for saved sounds. None fits
    (none_fit_well): design_plugin_sound builds one. audition_instrument checks one;
    save_sound the keepers. finish_stage("sounds"). (guide("sound") for more.)
 4. Parts, section by section: build_song(genre, key) writes every section as its own
    variant on those tracks. Or by hand (guide("parts")): plan_harmony, then per section
    add_genre_groove(bars, energy), write_bassline, add_chord_progression, write_melody,
    write_counter_melody, then thin_arrangement() (lists bars to clear so parts enter and
    drop out), then with dry_run=False; say which bars went. layer_instrument
    where the genre names layers. Check: song_map; finish_stage("parts").
 5. Feel: apply_feel on parts written note by note. finish_stage("feel") (it runs
    check_groove).
 6. Transitions: add_transitions(style), write_automation ramps across builds and
    breakdowns. finish_stage("transitions") (it runs measure_structure).
 7. Mix: auto_mix(style, roles= for parts whose names don't say their job),
    add_production(), then measure_tracks(per_section=True) once; fix what it flags in
    one batch.
    finish_stage("mix") (it runs compare_mix_to_style).
 8. Master once, the whole song, in one master_to_target(style) with no bar range, or the
    loudness the brief names (a game's -20 LUFS). true_peak_ok must be true and
    peak_to_loudness_db 7 or more (else a lower target or less glue). finish_stage("master").
 9. check_ending with its use (continuous, ending, stinger), and check_song once: fix
    or report each warning.
10. export_mix(style). Tell the user the length and loudness, what changes in each
    section, and ask their reaction to specific parts (the hook, the drop).
Revisions: change what was asked, then export_mix once. Its result gives loudness and
true peak: master_to_target again only when one is off (it leaves a song still at its
target alone). No check_song again. Sketches or loops only when the user asks.

Every measuring tool renders the whole song, minutes each (measure_tracks,
measure_structure, compare_mix_to_style, master_to_target, check_song): measure once per
batch of fixes, not after each fix.

More on the checklist:
- Lengths: club tracks 5-7 minutes with a DJ intro and outro, pop and hip-hop 3-4.
- Sounds: the track needs no instrument before audition_sounds; load_arturia_preset
  loads one you picked. A keeper is in tune, in its register, with no arpeggio or
  sequence of its own.
- Parts: build_song(lead_for="voice") when a vocal sings the lead; sound any track it
  adds. Words of any kind (sung, rapped, robot, spoken): guide("vocals") first. write_answer answers a phrase. Hardware parts: guide("hardware").
- Mix: finish_stage refuses without an auto_mix run. A vocal that won't render is muted,
  not waited for; check_vocal_clarity once for a robot or sung vocal.
- A track you made is "not found": the active tab changed; switch_project_tab back.
- Songs in a set share anchors (a motif: save_motif, place_motif; a reverb space)
  but each needs its own groove, lead colour and rhythmic idea.
- Something sounds wrong to the user: guide("complaint").
