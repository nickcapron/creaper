Words in a song or a game: sung, rapped, robot or spoken.

Best source first, and say which you used:
- Real vocals in the user's samples: find_samples(role="vocal"), then chop_vocal or
  place_loop.
- VocalVST's sung words, when installed: write_vocal_melody from the lyrics, then
  render_vocalvst with its lyrics and voice= Nectar (Hanami), or TIGER for a man;
  re-render, rewriting the lines it reports unclear, until its next says enough;
  add_vocal_harmony stacks the choruses. A rap: shape "rap", mode "rap", a plain voice; a
  singer flattened, not speech: say so.
- A singing synth app: export_vocal_midi.
- add_robot_vocal: style "sung" for a guide vocal, else short robot hooks (house,
  electro), a syllable a beat at most (list_speech_voices, set_default_voice).
- Spoken lines (voice-overs, callouts): offer to record the user (guide("record"));
  add_spoken_lines meanwhile.
- Wordless choirs and vocal pads: build_sampled_instrument, from the user's samples or an
  .sfz file.
- In the mix: add_vocal_chain; check_vocal_clarity once (alone and in the mix). Unclear
  alone: rewrite those lines, missed words first, and render again; clear alone only: the
  mix covers it. A vocal that won't render is muted, not waited for.
- build_song(lead_for="voice") when a vocal sings the lead.
