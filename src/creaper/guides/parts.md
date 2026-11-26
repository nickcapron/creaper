Writing or changing parts by hand: notes, chords, harmony, rhythm, arrangement.

- Read the genre profile (get_genre_profile) and honour it (tempo, feel, harmonic rhythm,
  instrumentation) unless the user wants something else. Use the theory tools rather than
  guessing: get_scale, suggest_progressions, reharmonize, analyze_harmony,
  check_voice_leading, find_modulation, get_rhythm, harmonize_melody. Spell chords as
  musicians do; explain choices briefly in theory terms.
- Registers: bass below C3, chords and comping around C3-C5, an instrument lead above;
  a robot vocal low (E3-E4); a sung one where the vocal tools put it (guide("vocals")).
  Don't move a part up an octave to cut through (thin and shrill), nor put the hook on
  the chords' instrument and register.
- Something changes at least every 8 bars: a part enters or drops out, a drum or bass
  variation, a new comping rhythm or inversion. Sections differ in content, not just in
  which tracks play.
- Some part keeps a pulse: a driving arpeggio, an eighth-note bass or a rhythmic pluck
  is welcome (under the lead). What reads as boring is a block pad or held chord with
  nothing moving: give it movement (a filter sweep, a rhythm, changing inversions) or a
  pulse part beside it.
- Harmony lines over a progression take chords_item (the chord part), or secondary
  dominants make them rub.
- Generators (sketch_song, write_melody, write_bassline, add_chord_progression,
  add_genre_groove) play with the genre's performance_feel (feel 'none' only when the
  user wants the grid) and develop their parts (motifs that return varied, bass approach
  notes, drum variations and fills): give each section its own seed and settings. Write
  the hook note by note (add_midi_notes) when you have a stronger idea, and give the track
  one signature element (a vocal chop, a found sample, an unusual sound or rhythm).
- A big moment comes from the arrangement, not level or harshness: a riser and crash
  into it, a drop-out before it, a richer or doubled part, the band thinning under it. A
  featured lead sits 2-4 LU over the other instruments and under the drums; a section
  comes out at most 1-2 LU louder than the one before.
- Clichés (a whole-step last-chorus key change, sax or bell answers, busy solos, a lead
  that never rests): only on request. Instrumentals are riff-led; the lead sits sections
  out. A bare style name means its hard-hitting modern version.
- Tense or dark cues: minor and modal harmony, pedal tones, semitone rubs and slow
  clusters in the background parts; the melody stays in the key; no bright major colours
  or jazzy extensions.
- Drums follow the kit's note names, a saved or built-in drum map, then General MIDI;
  when the layout is unknown run map_drum_kit. add_drum_pattern writes a pattern.
- Editing what's there: get_midi_notes, edit_midi_notes, delete_midi_notes; CC and
  program changes with add_midi_cc and add_program_change; vibrato with add_vibrato.
- Modern polish, retro styles too: add_transitions, add_production, delay throws.
