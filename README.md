# Stream Cutter

Drop in a VOD, click **Build**. You get a finished-style YouTube edit and 3 to 5 Shorts, plus a report of every
decision. The goal is that you only add memes, captions and sound effects.

## The edit
It is an editor, not a highlight reel: it splits the whole stream into scenes (at dead stretches and wherever the kind
of content changes) and keeps the best of them, like a YouTube video, not a recording.

- **A tight, consistent edit.** A finished video keeps roughly 14 to 30 percent of the stream (richer footage keeps a
  little more; "How picky" in Fine-tune moves it). The same budget is enforced on every part of the stream, and an
  even-pacing check stops a slow first half that speeds up later.
- **Gameplay and real moments only.** Dead air, menus, maps, inventory, loading and desktop stretches, idle chatter,
  repeated attempts and silent lulls inside scenes (walking, waiting) are cut.
- **Moments stay whole.** A short reaction scene that follows a kept moment goes with it (a joke keeps its punchline),
  clips start and end on whole sentences, and no clip is shorter than 3 seconds.
- **No big losses.** It never skips more than about 5 minutes of real gameplay in a row.
- **Opening.** A cold open of 12 seconds or less taken only from the LATER part of the finished video (never the first
  minutes, so you do not watch it twice); a PART n title card with a recap line; a short setup clip.
- Soft audio fades, volume leveled to about -14 LUFS, YouTube chapters. Speech reading is needed to protect dialogue.

## AI director (optional, free, on your PC via Ollama / llama.cpp / LM Studio)
It acts as the channel's editor making a finished video: it is told viewers leave at the first boring moment, to keep
only gameplay or story that is entertaining or essential, and what share of the stream to keep. For each batch of
scenes it ranks what is worth keeping; the program then applies the keep budget so every batch is judged equally. It
is told what each scene looked and sounded like (screen motion, loudness, how much was said), which is how it tells a
menu or chat from gameplay. A second pass reads the finished story and puts back only what a later scene truly needs.
It also writes chapter titles, the recap line and ranks the Shorts. Nothing leaves your computer. A 3-hour VOD takes
about 5 requests. Any failure falls back to the automatic edit.

## Shorts (3 to 5)
Vertical 1080 x 1920, 12 to 59 s. Funny, unexpected or intense moments from different minutes, starting on the setup
right before the reaction, ending with a soft fade, each with an `.srt` and a line in `shorts_plan.txt`. If nothing
stands out it still picks the best few and marks them low confidence.

## The report
Every build writes `rough_cut_<date>_report.txt`: each scene with its score, decision (KEEP, cut, RESTORED, WITH PREV),
the AI's rank and what is said in it. If a cut looks wrong, open it (or the "Open report" button).

## Limits
- The AI cannot see the screen. It infers menus and chatter from motion, loudness and speech. A vision-capable Ollama
  model could check frames directly; that is not built yet.
- Scores are estimates tuned on synthetic footage. Small local models can judge sloppily.
- Keyword and continuity rules assume English speech-to-text output. Memes, music, titles and thumbnails are yours.

## Get the app (no Python needed)
Open the **Actions** tab on GitHub, pick the latest run, download `StreamCutter-speech-run<N>` (or `-lite`). Unzip into
a fresh folder and run `StreamCutter.exe`. The title bar shows the version. First launch downloads ffmpeg (about
100 MB); first speech use downloads a speech model (about 150 MB). Results are saved per file.

## Run from source
```
pip install -r requirements.txt
pip install -r requirements-speech.txt   # optional, enables speech reading
python main.py
```

## Output (Videos\StreamCutter\<project>\output)
`rough_cut_<date>.mp4`, `.edl`, `_cuts.txt`, `_chapters.txt`, `_report.txt`, and `rough_cut_<date>_shorts\`.

## Repo layout check
After pushing, the **top level** of the repo must show `.github`, `stream_cutter`, `main.py` and `requirements.txt`.
