# Stream Cutter

Drop in a VOD, click **Build**. You get a full YouTube edit and 3 to 5 Shorts, plus a report of every decision.
You add the memes, captions and sound effects.

## How the edit works (an editor, not a highlight reel)
It does **not** pick the loudest moments and throw the rest away. It starts from the whole stream, splits it into
natural scenes (at dead stretches and wherever the kind of content changes), and cuts only what is dead or dull.

- **Dialogue and interactions stay whole.** Scenes are never cut in the middle of a conversation, and clips start
  and end on whole sentences. This needs **speech reading** (use the speech build). Without it, quiet dialogue looks
  like quiet gameplay and can be cut, and the app warns you.
- **Dead time goes:** loading, menus, AFK, frozen screens, silent stretches.
- **No huge losses:** it never skips more than about 5 minutes of real content in a row; the best skipped scene is
  put back instead, so the gameplay stays followable.
- **Length is decided by the content.** Whatever is worth keeping stays. Only a sanity limit applies (75 percent of
  the footage or 90 minutes). If nothing stands out it keeps the most interesting quarter, never nothing.
- **Opening:** a premise-first 10 s cold open, an optional "PART n" title card with a recap line, and a short setup
  clip so someone who missed Part 1 is not lost.
- Soft audio fades, volume leveled to about -14 LUFS, YouTube chapters.

## AI director (optional, free, on your PC)
Uses Ollama, llama.cpp's server or LM Studio (found automatically). It rates every scene (idle chatter and repeated
attempts go, dialogue and story stay), then reads the kept story as a whole and **restores whatever a later scene
needs**, writes chapter titles and the recap line, and ranks the Shorts. Nothing leaves your computer. Without an AI
the automatic edit is more cautious: it keeps idle chatter, because chatter and dialogue look the same to a signal.
A 3-hour VOD needs about 5 AI requests; on a CPU that takes minutes, not seconds. Any failure falls back to the
automatic edit.

## Shorts (3 to 5)
Vertical 1080 x 1920, 12 to 59 s, blur-fill or centre-crop. Funny interactions, unexpected moments and intense
action, varied and from different minutes. Each starts on the setup right before the reaction (the premise in the
first second), ends when the reaction has played out with a soft fade so it loops cleanly, and comes with an `.srt`
and a line in `shorts_plan.txt`. If nothing stands out it still picks the best few and marks them low confidence.

## The report
Every build writes `rough_cut_<date>_report.txt`: each scene with its time, score, decision (KEEP, cut, RESTORED),
the AI's opinion and what is said in it, plus the Shorts candidates and why. If a cut looks wrong, open the report
(or the "Open report" button) and send it to whoever is tuning this.

## Limits
- It sees loudness, picture change and words, not true meaning. Scores are estimates tuned on synthetic footage,
  not yet on a large amount of real VODs.
- "Funny / unexpected / action" labels are estimates.
- Keyword and continuity rules assume English speech-to-text output.
- On-screen text needs a bold system font (Windows has one).
- Memes, zooms, music, titles and thumbnails are yours to add.

## Get the app (no Python needed)
Open the **Actions** tab on GitHub, pick the latest run, download `StreamCutter-speech-run<N>` (everything) or
`StreamCutter-lite-run<N>`. Unzip into a fresh folder and run `StreamCutter.exe`. The title bar shows the version.
First launch downloads ffmpeg (about 100 MB); first speech use downloads a speech model (about 150 MB). Results are
saved per file, so reruns and setting changes are instant.

## Run from source
```
pip install -r requirements.txt
pip install -r requirements-speech.txt   # optional, enables speech reading
python main.py
```

## Output (Videos\StreamCutter\<project>\output)
`rough_cut_<date>.mp4`, `.edl`, `_cuts.txt`, `_chapters.txt`, `_report.txt`, and `rough_cut_<date>_shorts\`
(`short_01_<kind>.mp4`, `.srt`, `shorts_plan.txt`).

## Repo layout check
After pushing, the **top level** of the repo must show `.github`, `stream_cutter`, `main.py` and `requirements.txt`.
