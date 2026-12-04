# Stream Cutter

Turn stream VODs into two things: a **full video** and **3 to 5 Shorts**. Drop in footage, name the project, click
**Build**. It decides the cut itself and tells you why. You add the memes, captions and sound effects.

## Full video
- **Opens with a hook:** a premise-first teaser (never over 12 s) of the best moment that makes sense on its own.
- **Understandable without Part 1:** an optional "PART n" title card with a one-line recap (type your own, or the AI
  director writes one from your opening minutes), then a short **setup clip** from your early footage where you
  explain the goal or what happened last time. Set this under **Series & Shorts**.
- **No long intros:** slow stretches before the first real moment are dropped. The setup clip covers the context.
- **Cuts that make sense:** clips start and end on whole phrases, never mid-sentence. A clip that begins "and then..."
  or "that was..." pulls in the sentence before it. Clips from one continuous scene are joined instead of jump-cut.
  Cuts that still look risky are marked with a warning in the `_cuts.txt` review list. With the AI director on, a
  continuity pass reads the finished sequence and adds lead-in where a cut is confusing.
- Soft audio fades on every cut, volume leveled to about -14 LUFS, YouTube chapters (`_chapters.txt`).

## Shorts (3 to 5 per project)
- Vertical **1080 x 1920**, up to 59 s, blurred-fill or centre-crop layout.
- **Picks:** funny interactions, unexpected moments, intense on-screen action, varied and never two from the same
  minute. Put one week of VODs in one project to get that week's 3 to 5.
- **Premise in the first second:** each Short starts on the setup right before the reaction, not earlier, and never
  mid-sentence. Old setup is cut. With the AI director it also gets a premise caption on screen for the first 3 s.
- **Satisfying end / clean loop:** it ends when the reaction has played out, with a short fade-out so the restart is
  not jarring. A perfect loop depends on the content, so this is "loop-friendly", not guaranteed.
- Each Short comes with a `.srt` subtitle file and a line in `shorts_plan.txt` (source time, opening line, hook
  caption, title idea).

## How it decides
It tracks audio (yelling, laughing), video (sudden movement, screen changes; frozen screens are dead air) and speech
(reaction words, laughter), balances them automatically, and tunes pacing from the footage. Length is automatic: an
eventful stream gives a longer video. **Fine-tune** overrides it.

## AI director (optional, free)
A model on your own PC (Ollama, llama.cpp's server, or LM Studio, found automatically) can rate moments from their
transcripts, pick the teaser, write chapter titles, the recap line and Short hook captions, rank the Shorts, and
check cut continuity. No account, no key, nothing leaves your computer. Embedding models and Ollama "cloud" models are
never used. If Ollama has no model it asks before downloading a small one. It needs speech reading and is slow on a
CPU. Any failure falls back to the automatic picks. Optional paid choice: your own Claude API key (stored in plain
text in `%LOCALAPPDATA%\StreamCutter\config.json`).

## What it does not do
- It sees loudness, screen change and keywords, not true meaning. Review `_cuts.txt` and `shorts_plan.txt`.
- "Funny / unexpected / action" labels are estimates. Action is judged by on-screen change, not skill.
- On-screen text needs a bold system font (Windows has one). Without it the title card and captions are skipped.
- Keyword and continuity rules assume English speech-to-text output (capitalized, punctuated).
- Memes, zooms, music, titles and thumbnails are yours to add.

## Get the app (no Python needed)
Open the **Actions** tab on GitHub, pick the latest run, download `StreamCutter-speech-run<N>` (everything) or
`StreamCutter-lite-run<N>` (audio and visual only; use it if the speech build is missing). Unzip, run
`StreamCutter.exe`. First launch downloads ffmpeg (about 100 MB); first speech use downloads a speech model
(about 150 MB). Results are saved per file, so reruns and slider changes are instant.

## Run from source
```
pip install -r requirements.txt
pip install -r requirements-speech.txt   # optional, enables speech reading
python main.py
```

## Output (Videos\StreamCutter\<project>\output)
- `rough_cut_<date>.mp4`, `.edl`, `_cuts.txt`, `_chapters.txt`
- `rough_cut_<date>_shorts\` with `short_01_<kind>.mp4`, `.srt`, and `shorts_plan.txt`

## Repo layout check
After pushing, the **top level** of the repo must show `.github`, `stream_cutter`, `main.py` and `requirements.txt`.
