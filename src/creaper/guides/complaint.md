The user dislikes something. Measure before changing anything:
- boring, repetitive, dull, "just a loop": song_map and measure_structure; give each
  section new material (another seed, rewritten bars, a new comping rhythm, drop-outs).
- doesn't sound like a reference ("like this song", a Suno render): compare_to_reference.
- too short: measure_structure with the genre (its form length).
- a part overpowering, weak or buried: measure_tracks(per_section=True); on a one-track
  kit it also gives each drum's hit level.
- harsh, piercing, hurts on headphones: compare_mix_to_style and measure_tracks
  (harsh_pct_p95); cut 2-3 dB around 3 kHz on the worst track. Never boost to compensate.
- muddy, boomy: compare_mix_to_style (mud), measure_tracks energy; high-pass and dip.
- fake, cheap, dated, "90s game music": audition_sounds(candidates="arturia") with the
  role and genre (find_arturia_presets to browse); layer.
- stiff, robotic, mechanical: check_groove; apply_feel with the role's genre feel.
- out of tune: check_tuning; audition_sounds reports each patch's tuning.
- clipping, distorted, squashed: analyze_audio (clipped_runs, crest). When
  master_to_target stops short, re-running it or limiting single tracks changes nothing:
  auto_mix's dynamics stage, or a lower target.
- flat, doesn't build: measure_structure (section loudness against role).
- can't understand the words: check_vocal_clarity (alone and in the mix). Unclear alone:
  rewrite those lines, missed words first, and render again; clear alone only: the mix
  covers it.
- a sound effect too loud, too quiet, too cheap: analyze_sample on its folder, then
  guide("sfx").
Find which of tuning, sound, notes or level it is, fix that one thing, say so, play it
(transport). Don't pile on doublings, octaves or brightness. When the user names what
they want changed, save_note it as a preference so it carries to the next song.
