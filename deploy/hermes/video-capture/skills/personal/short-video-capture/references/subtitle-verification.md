# Verifying names against burned-in subtitles

Chinese ASR on short video mangles proper nouns systematically: model and product names
become phonetic near-misses (`Claude` → "Cloud", `Opus` → "OPS", `Mobbin` → "摩饼",
`Pachat.ai` → "pachet.app"). One garbled word changes what the recap claims the creator
recommended, so a recap that leads to a purchase or a tool evaluation must resolve every
tool, model, and product name against visible text, not against what the audio sounded
like.

Douyin and TikTok creators burn the subtitle into the frame. That burned-in line is the
creator's own wording and is the cheapest ground truth available.

## Procedure

1. Read `transcription.segments` and pick the timestamps that contain the uncertain name.
   Segment boundaries are not subtitle boundaries — subtitles change every 2–4 s, so also
   try `t ± 1s` when the first frame shows a neighbouring phrase.
2. Extract the frame at native resolution, writing to scratch (`/opt/data/cache/scratch/`),
   never into the retained work item:

   ```bash
   ffmpeg -v error -ss 20.0 -i VIDEO.mp4 -frames:v 1 -y frame_20.0.png
   ```

3. Crop the subtitle band and upscale before sending it to vision. A portrait Douyin frame
   is 1080x1920 with the subtitle band around y 1300–1600 (roughly 68–83% down); confirm the
   band once on a full frame, then reuse the numbers:

   ```bash
   ffmpeg -v error -i frame_20.0.png -vf "crop=1080:200:0:1300,scale=2160:400:flags=lanczos" -y frame_20.0_z.png
   ```

   A pre-upscaled crop reads more reliably than a `region` crop alone, and both together
   (`region=[0,1300,1080,1600]` on the original) are fine for a quick first pass.
4. Ask the vision tool for a literal transcription — "transcribe exactly, character for
   character, including English words and numbers" — and require the same name from a second
   frame or a second timestamp before adopting it. Single-frame reads of small text fail in
   predictable ways: digits and the last letter drift (`Opus3.5` vs `Opus5.5`).
5. For a product name still unresolved, search the candidate rendering plus what the video
   says it does (`"<name>" agent group chat`, `"<name>" MCP design`) and check that a real
   site matches the described behaviour. Adopt the corrected spelling only when the on-screen
   text and an independent source agree.
6. State the basis in the recap: "corrected against the burned-in subtitle at 1:56". Keep the
   garbled ASR rendering out of the answer unless the user is asking about ASR quality.

## Pitfalls

- Do not promote a phonetic guess because it sounds plausible. A model name the transcript
  renders as a brand you recognise may still be a different product; the burned-in line
  decides, and a public source confirms.
- Creator claims about a model being ahead, cheaper, or better are the creator's opinion.
  The subtitle verifies what was named, not that the comparison is true; label it as a claim.
- Issue vision reads one or two at a time. Configured providers enforce low per-minute
  limits, and a parallel batch of frame reads returns 429s that look like quota exhaustion;
  wait and re-issue serially instead of concluding the provider is unusable.
- A talking-head video has no screens. Burned-in subtitles are the only on-screen evidence it
  carries, and their presence does not verify anything about the tools being described — say
  so when the recap claims a workflow.
