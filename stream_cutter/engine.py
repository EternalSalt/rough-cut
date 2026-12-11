"""Stream Cutter engine: audio, video and speech analysis, automatic moment picking, rendering. No GUI code."""
import bisect, hashlib, json, os, queue, re, shutil, subprocess, textwrap, threading, time, urllib.error, urllib.request, zipfile
from dataclasses import dataclass
from pathlib import Path
import numpy as np

SR, WIN = 16000, 0.5          # audio sample rate, seconds per analysis window (audio, video, speech share it)
VW, VH = 64, 36               # video frames are shrunk to this size for motion tracking
W, H, FPS = 1920, 1080, 60    # format of the rendered rough cut
CLIP_KEEP_ALL = 90            # files shorter than this (sec) are treated as pre-picked clips and kept whole
MIN_SCORE = 1.5               # lowest bar (sigmas above the local norm) a moment can clear
AUTO_CEIL = 0.5               # auto length never exceeds this share of the footage...
AUTO_MAX_SEC = 2400           # ...or this many seconds, unless you set Max length yourself
VIDEO_EXT = {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".avi", ".m4v"}
NOWIN = 0x08000000 if os.name == "nt" else 0
ROOT = Path.home() / "Videos" / "StreamCutter"
APPDIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "StreamCutter"
FFBIN, MODELS, CONFIG = APPDIR / "ffmpeg", APPDIR / "models", APPDIR / "config.json"
FFURLS = ["https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
          "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"]
DIRECTOR_MODEL = "claude-sonnet-5-5"          # only used if you choose the Claude API option
SPEECH_MODELS = {"Fast": "tiny", "Balanced": "base", "Best": "small"}
TIGHT = ("Off", "Light", "Tight")


class Cancelled(Exception):
    pass


def mmss(t):
    t = int(t)
    return f"{t // 3600}:{t // 60 % 60:02}:{t % 60:02}" if t >= 3600 else f"{t // 60}:{t % 60:02}"


def load_config():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(d):
    try:
        APPDIR.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps(d, indent=2), encoding="utf-8")
    except OSError:
        pass


# ---------- ffmpeg ----------
def ffmpeg_ready():
    if (FFBIN / "ffmpeg.exe").exists():
        os.environ["PATH"] = str(FFBIN) + os.pathsep + os.environ["PATH"]
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def download_ffmpeg(progress):
    """First-run download. progress(fraction) or progress(None) when the size is unknown."""
    FFBIN.mkdir(parents=True, exist_ok=True)
    zp, last = FFBIN / "download.zip", None
    for url in FFURLS:
        try:
            with urllib.request.urlopen(url, timeout=30) as r, open(zp, "wb") as fh:
                total, got = int(r.headers.get("Content-Length") or 0), 0
                while chunk := r.read(1 << 18):
                    fh.write(chunk)
                    got += len(chunk)
                    progress(got / total if total else None)
            with zipfile.ZipFile(zp) as z:
                for n in z.namelist():
                    if n.endswith(("/bin/ffmpeg.exe", "/bin/ffprobe.exe")):
                        (FFBIN / Path(n).name).write_bytes(z.read(n))
            zp.unlink()
            if ffmpeg_ready():
                return
        except Exception as e:
            last = e
    raise RuntimeError(f"Could not download ffmpeg ({last}). Check your internet connection and retry.")


def ff(cmd):
    r = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, creationflags=NOWIN)
    if r.returncode:
        raise RuntimeError(r.stderr.decode(errors="ignore")[-400:])
    return r.stdout


def probe(f):
    """(duration in seconds, rounded fps) of a video file."""
    d = json.loads(ff(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                       "stream=r_frame_rate:format=duration", "-of", "json", str(f)]))
    n, m = d["streams"][0]["r_frame_rate"].split("/")
    return float(d["format"]["duration"]), round(int(n) / int(m))


# ---------- raw analysis: audio, video, speech ----------
def loudness(path, track, dur, on_frac, cancel):
    """Loudness in dB per WIN-second window of one audio track, streamed so memory stays small."""
    n = int(SR * WIN)
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:a:{track}", "-ac", "1",
           "-ar", str(SR), "-f", "s16le", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, creationflags=NOWIN)
    out, buf, done = [], b"", 0
    try:
        while chunk := p.stdout.read(n * 2 * 60):
            if cancel.is_set():
                raise Cancelled()
            buf += chunk
            k = len(buf) // (n * 2)
            if k:
                x = np.frombuffer(buf[: k * n * 2], np.int16).astype(np.float32).reshape(k, n) / 32768
                out.append(20 * np.log10(np.sqrt((x * x).mean(1)) + 1e-6))
                buf = buf[k * n * 2:]
                done += k
                on_frac(min(1.0, done * WIN / dur))
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
    return np.concatenate(out) if out else np.zeros(0)


def watch(path, dur, on_frac, cancel):
    """Motion per WIN-second window: how much the picture changed since the previous sample.
    Frames are shrunk to 64x36 grey, so big or sudden changes stand out and a frozen screen reads ~0."""
    fsz = VW * VH
    for hw in (["-hwaccel", "auto"], []):          # try GPU decoding first, fall back to CPU
        cmd = ["ffmpeg", "-v", "error", *hw, "-i", str(path), "-an", "-sn", "-vf",
               f"fps={1 / WIN:g},scale={VW}:{VH}:flags=fast_bilinear,format=gray", "-f", "rawvideo", "-"]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, creationflags=NOWIN)
        out, buf, prev, done = [], b"", None, 0
        try:
            while chunk := p.stdout.read(fsz * 120):
                if cancel.is_set():
                    raise Cancelled()
                buf += chunk
                k = len(buf) // fsz
                if k:
                    x = np.frombuffer(buf[: k * fsz], np.uint8).reshape(k, fsz).astype(np.float32)
                    buf = buf[k * fsz:]
                    d = np.abs(np.diff(x if prev is None else np.vstack([prev, x]), axis=0)).mean(1)
                    out.append(np.concatenate([[0.0], d]) if prev is None else d)
                    prev = x[-1:]
                    done += k
                    on_frac(min(1.0, done * WIN / dur))
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()
        if out:
            return np.concatenate(out)
    return np.zeros(0)


def transcribe(path, track, dur, model_name, on_frac, cancel, on_status):
    """Speech to text with faster-whisper on the CPU, 10 minutes of audio at a time.
    Returns [(start, end, text)], or None when the speech library is not part of this build."""
    try:
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        from faster_whisper import WhisperModel
    except Exception:
        return None
    on_status("Loading the speech model (the first run downloads it, about 150 MB)…")
    MODELS.mkdir(parents=True, exist_ok=True)
    model = WhisperModel(model_name, device="cpu", compute_type="int8",
                         cpu_threads=min(8, os.cpu_count() or 4), download_root=str(MODELS))
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:a:{track}", "-ac", "1",
           "-ar", str(SR), "-f", "s16le", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, creationflags=NOWIN)
    out, off, lang = [], 0.0, None
    try:
        while True:
            data = p.stdout.read(SR * 2 * 600)
            data = data[: len(data) // 2 * 2]
            if not data:
                break
            x = np.frombuffer(data, np.int16).astype(np.float32) / 32768
            segs, info = model.transcribe(x, language=lang, beam_size=1, vad_filter=True,
                                          condition_on_previous_text=False)
            if lang is None and getattr(info, "language_probability", 0) >= 0.6:
                lang = info.language                      # lock the language once it is clear
            for sg in segs:
                if cancel.is_set():
                    raise Cancelled()
                text = sg.text.strip()
                if text and sg.no_speech_prob <= 0.7 and sg.avg_logprob >= -1.3:   # drop likely hallucinations
                    out.append((float(off + sg.start), float(off + sg.end), text))
                on_frac(min(1.0, (off + sg.end) / dur))
            off += len(x) / SR
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
    return out


# ---------- turning raw analysis into "how exciting is each half second" ----------
STRONG = {"omg", "wtf", "lmao", "lmfao", "holy", "bruh", "fuck", "fucking", "shit", "damn", "dammit", "dude",
          "bro", "god", "wow", "oof", "ow", "ahh", "ahhh", "yooo", "jesus", "goddamn"}
MILD = {"no", "what", "wait", "oh", "yes", "yeah", "stop", "help", "nope", "yo", "dang", "hell", "ah", "ha",
        "hey", "whoa", "ooh", "uh"}
LAUGH = re.compile(r"^(ha|he|hah|heh|haha|hehe)+h?$")
TOKEN = re.compile(r"[a-z']+")


@dataclass
class Sc:
    a: np.ndarray            # audio excitement (sigmas above the local norm, -99 = dead air)
    v: object = None         # visual excitement, or None if the video was not scanned
    s: object = None         # speech excitement, or None if speech was not read
    tr: object = None        # transcript [(start, end, text)] or None
    talk: object = None      # share of the footage with someone talking, or None
    vraw: object = None      # raw motion per window (how much the picture changed), or None
    araw: object = None      # raw loudness per window (dB)


def _avg(x, k):
    """Moving average that stays honest at the start and end of the file (no zero-padding bias)."""
    ones = np.ones(k)
    return np.convolve(x, ones, "same") / np.convolve(np.ones(len(x)), ones, "same")


def _excess(x, live, floor_sigma):
    """How far each window sits above its local norm (the surrounding minute), in 'sigmas'.
    Dead windows (silence / frozen picture / nobody talking) score -99 and never drag the norm around."""
    if not live.any():
        return np.full(len(x), -99.0)
    flat = np.where(live, x, np.median(x[live]))
    e = _avg(flat - _avg(flat, 120), 3)
    sig = max(1.4826 * np.median(np.abs(e[live] - np.median(e[live]))), floor_sigma)
    return np.where(live, e / sig, -99.0)


def _seg_excite(text):
    toks = TOKEN.findall(text.lower())
    if not toks:
        return 0.0, 0
    s = sum(1.0 if t in STRONG or LAUGH.match(t) else 0.4 if t in MILD else 0.0 for t in toks)
    s += 0.5 * text.count("!") + 0.1 * text.count("?")
    s += 0.5 * sum(1 for a, b in zip(toks, toks[1:]) if a == b)          # "no no no no"
    return s, len(toks)


def _speech(tr, n):
    """Reaction words, laughter, exclamations and repetition in each spoken phrase, spread over the windows it covers."""
    x, covered = np.zeros(n), np.zeros(n, bool)
    for st, en, text in tr:
        a, b = int(st / WIN), min(n, int(np.ceil(en / WIN)))
        v, words = _seg_excite(text)
        if a >= n or b <= a or not words:
            continue
        x[a:b] = np.maximum(x[a:b], min(v, 6.0))        # per phrase, so a short burst is not diluted
        covered[a:b] = True
    return _excess(x, covered, 0.5), float(covered.mean()) if n else 0.0


def scores(db, vis=None, tr=None):
    n = len(db) if vis is None or not len(vis) else min(len(db), len(vis))
    db = db[:n]
    sc = Sc(_excess(db, db > np.percentile(db, 10) + 6, 2.0), araw=db)
    if vis is not None and len(vis):
        v = vis[:n]
        sc.v = _excess(np.log1p(v), v > 0.5, 0.35)
        sc.vraw = v
    if tr is not None:
        sc.tr = sorted(tr)
        sc.s, sc.talk = _speech(sc.tr, n)
    return sc


# ---------- weights, picking, planning ----------
def _peak(x):
    live = None if x is None else x > -98
    return float(np.percentile(x[live], 99.5)) if live is not None and live.sum() > 20 else 0.0


def calibrate(sc):
    """Automatic balance: scale each signal so its strongest moments are comparable, and ignore a signal
    that has no real peaks at all. Returns weights for (audio, visual, speech)."""
    return tuple(0.0 if _peak(x) < 2.2 else float(np.clip(5.0 / _peak(x), 0.6, 1.6)) for x in (sc.a, sc.v, sc.s))


def manual_weights(sc, balance):
    wa = min(1.5, 2 * (1 - balance)) if sc.v is not None else 1.0
    return wa, (min(1.5, 2 * balance) if sc.v is not None else 0.0), (1.0 if sc.s is not None else 0.0)


def bar_for(picky):
    """'How picky' slider 0..1 -> how many sigmas a moment must stand out by to make the cut."""
    return MIN_SCORE + 3.0 * picky


def _signals(sc, w):
    n = len(sc.a)
    parts = [np.where(x > -98, wt * x, -99.0) if x is not None and wt > 0 else np.full(n, -99.0)
             for x, wt in zip((sc.a, sc.v, sc.s), w)]
    return parts, np.maximum.reduce(parts)


def best_moment(sc, w):
    """(score, seconds) of the single strongest moment. Used for the cold open."""
    score = _signals(sc, w)[1]
    i = int(np.argmax(score))
    return float(score[i]), (i + 0.5) * WIN


def _merge(segs):
    segs = sorted(segs)
    out = [list(segs[0])] if segs else []
    for s, e, k in segs[1:]:
        if s <= out[-1][1] + 0.5:
            out[-1][1] = max(out[-1][1], e)
            out[-1][2] = "".join(c for c in "avs" if c in out[-1][2] + k)
        else:
            out.append([s, e, k])
    return [(float(s), float(e), k) for s, e, k in out]


def _snap(segs, tr, dur):
    """Never start or end a clip in the middle of a sentence: pull edges out to the nearest spoken-phrase edge."""
    if not tr or not segs:
        return segs
    starts = [t[0] for t in tr]

    def at(t):
        i = bisect.bisect_right(starts, t) - 1
        return tr[i] if i >= 0 else None

    out = []
    for s, e, k in segs:
        a, b = at(s), at(e)
        if a and a[0] < s < a[1] and s - a[0] <= 8:
            s = max(0.0, a[0] - 0.15)
        if b and b[1] > e and b[1] - e <= 8:
            e = min(dur, b[1] + 0.3)
        out.append((s, e, k))
    return _merge(out)


def pick(sc, w, bar, max_sec, pre, post, gap=5.0, min_len=6.0, tighten=0):
    """Choose moments as (start, end, kind); kind is a mix of 'a' audio, 'v' visual, 's' speech.
    Length is automatic: every moment that clears `bar` (in sigmas) is kept, so an eventful stream gives a
    longer video and a quiet one a shorter video. max_sec > 0 adds a hard cap by raising the bar.
    tighten 1/2 removes low-energy stretches (4 s / 2 s or longer) between peaks inside one moment."""
    dur = len(sc.a) * WIN
    if dur < CLIP_KEEP_ALL:
        return [(0.0, dur, "a")] if dur else []
    parts, score = _signals(sc, w)
    if not (score > -98).any():
        return []
    low = np.maximum.reduce([x for x in (sc.a, sc.v, sc.s) if x is not None]) < -0.5   # calmer than the norm
    minrun = {1: 8, 2: 4}.get(tighten, 0)
    pw, qw = int(np.ceil(post / WIN)), int(np.ceil(pre / WIN))

    def cut(thr):
        groups = []
        for i in np.flatnonzero(score >= thr):
            flags = [bool(p[i] >= thr) for p in parts]
            if groups and i * WIN - pre - ((groups[-1][1] + 1) * WIN + post) <= gap:
                g = groups[-1]
                g[1], g[2] = i, [x or y for x, y in zip(g[2], flags)]
                g[3].append(i)
            else:
                groups.append([i, i, flags, [i]])
        segs = []
        for a, b, flags, idx in groups:
            s, e = max(0.0, a * WIN - pre), min(dur, (b + 1) * WIN + post)
            if e - s < min_len:
                continue
            kind = "".join(c for c, f in zip("avs", flags) if f)
            gone = []
            if minrun:
                for p, q in zip(idx, idx[1:]):            # the stretch between two peaks of the same moment
                    i, end = p + 1 + pw, q - qw           # keep the wind-down and run-up around each peak
                    while i < end:
                        if low[i]:
                            j = i
                            while j < end and low[j]:
                                j += 1
                            if j - i >= minrun:
                                gone.append((i * WIN + 0.3, j * WIN - 0.3))
                            i = j
                        else:
                            i += 1
            pos = s
            for c0, c1 in gone + [(e, e)]:
                if c0 - pos >= 1.5:
                    segs.append((pos, c0, kind))
                pos = c1
        return _snap(segs, sc.tr, dur)

    length = lambda segs: sum(e - s for s, e, _ in segs)
    cap = min(max_sec if max_sec > 0 else dur, AUTO_CEIL * dur)
    segs = cut(bar)
    if length(segs) <= cap:
        return segs
    lo, hi, best = bar, float(score.max()), []
    for _ in range(10):                                    # raise the bar until the cap is met
        mid = (lo + hi) / 2
        trial = cut(mid)
        if length(trial) <= cap:
            hi, best = mid, trial
        else:
            lo = mid
    return best


def plan(sc, cfg):
    """Everything about HOW to cut one file. Auto mode tunes it from the footage itself; manual mode uses
    the person's own settings. Returns dict(segs, w, params, notes)."""
    dur = len(sc.a) * WIN
    if cfg.get("manual"):
        w = manual_weights(sc, cfg["balance"])
        p = dict(bar=bar_for(cfg["select"]), cap=cfg["max_min"] * 60, pre=round(cfg["breathe"]),
                 post=max(1, round(cfg["breathe"] * 0.7)), gap=5.0, min_len=6.0, tighten=cfg["tighten"])
        segs = pick(sc, w, *[p[k] for k in ("bar", "cap", "pre", "post", "gap", "min_len", "tighten")])
        notes = ["Using your own settings"]
    else:
        w = calibrate(sc)
        talk = sc.talk if sc.talk is not None else 0.4
        heavy = talk >= 0.45
        pre = round(2 + 4 * talk)
        p = dict(bar=2.8, cap=(cfg["max_min"] * 60) or min(AUTO_CEIL * dur, AUTO_MAX_SEC), pre=pre,
                 post=max(1, round(pre * 0.7)), gap=8.0 if heavy else 4.0, min_len=8.0 if heavy else 5.0,
                 tighten=1 if heavy else 2)
        args = ("cap", "pre", "post", "gap", "min_len", "tighten")
        segs = pick(sc, w, p["bar"], *[p[k] for k in args])
        floor = 0.04 * dur if dur >= 1200 else 0                 # long footage should not come out nearly empty
        for b in (2.4, 2.0, 1.7):
            if sum(e - s for s, e, _ in segs) >= floor:
                break
            p["bar"] = b
            segs = pick(sc, w, b, *[p[k] for k in args])
        used = [n for n, x in zip(("audio", "visual", "speech"), w) if x > 0]
        notes = [f"Watching: {', '.join(used) or 'nothing stands out here'}",
                 (f"{'Talk-heavy' if heavy else 'Action-heavy'} footage ({round(talk * 100)}% speech)"
                  if sc.talk is not None else "Pacing set from audio and video (speech reading is off)"),
                 f"Run-up {p['pre']} s, trimming {TIGHT[p['tighten']]}, bar {p['bar']:.1f}"]
    return dict(segs=segs, w=w, params=p, notes=notes)


# ---------- optional AI director: a model on this PC (free) or the Anthropic API ----------
LOCAL_BASES = ["http://127.0.0.1:11434", "http://127.0.0.1:8080", "http://127.0.0.1:1234"]   # Ollama, llama.cpp, LM Studio
PULL_CHOICES = ["phi3.5", "llama3.2:3b"]       # small models with commercial-friendly licenses, for a one-time download
NOT_CHAT = ("embed", "nomic", "bge", "minilm", "rerank", "whisper", "clip")
_local = urllib.request.build_opener(urllib.request.ProxyHandler({}))          # localhost must never go via a proxy
SCHEMA = {"type": "object", "properties": {
    "moments": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "integer"}, "score": {"type": "number"}, "title": {"type": "string"}},
        "required": ["id", "score", "title"]}},
    "hook_id": {"type": "integer"}, "context": {"type": "string"}}, "required": ["moments", "hook_id", "context"]}
SHORTS_SCHEMA = {"type": "object", "properties": {"shorts": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "integer"}, "score": {"type": "number"}, "type": {"type": "string"}, "hook": {"type": "string"},
    "title": {"type": "string"}}, "required": ["id", "score", "type", "hook", "title"]}}}, "required": ["shorts"]}
PICK_SCHEMA = {"type": "object", "properties": {"keep": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "integer"}, "title": {"type": "string"}}, "required": ["id", "title"]}}}, "required": ["keep"]}
STORY_SCHEMA = {"type": "object", "properties": {"restore": {"type": "array", "items": {"type": "integer"}},
                                                 "context": {"type": "string"}}, "required": ["restore", "context"]}


def _get_json(url, timeout=1.5):
    try:
        with _local.open(url, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def _params_b(m):
    ps = str(m.get("details", {}).get("parameter_size", "")).upper().strip()
    try:
        return float(ps[:-1]) * {"B": 1.0, "M": 0.001}.get(ps[-1:])
    except (TypeError, ValueError):
        return m.get("size", 0) / 0.6e9          # rough: a 4-bit model is about 0.6 GB per billion parameters


def usable_models(tags):
    """Chat models in an Ollama /api/tags reply that really run on this PC: [(name, billions of parameters)].
    Ollama 'cloud' models run on someone else's servers, and embedding models cannot chat, so both are skipped."""
    out = []
    for m in tags.get("models", []):
        name = m.get("name") or m.get("model") or ""
        low = name.lower()
        if (not name or m.get("remote_host") or m.get("remote_model") or "cloud" in low
                or any(k in low for k in NOT_CHAT) or m.get("details", {}).get("family") in ("bert", "nomic-bert")):
            continue
        out.append((name, _params_b(m)))
    return out


def choose_model(models, prefer=""):
    """Best installed model for rating moments: big enough to judge, small enough to be quick on a PC."""
    if prefer in [n for n, _ in models]:
        return prefer
    mid = [x for x in models if 2.5 <= x[1] <= 8.5]
    small = [x for x in models if x[1] < 2.5]
    if mid or small:
        return max(mid or small, key=lambda x: x[1])[0]
    return min(models, key=lambda x: x[1])[0] if models else ""          # only big ones installed: the smallest


def ollama_exe():
    p = shutil.which("ollama")
    if p:
        return p
    d = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    return str(d) if d.exists() else None


def find_local_ai(start=False, wait=15):
    """Look for a local AI server: Ollama, llama.cpp's server or LM Studio. Returns dict(kind, base, models) or None.
    start=True also launches Ollama if it is installed but closed."""
    def probe():
        for b in LOCAL_BASES:
            j = _get_json(b + "/api/tags")
            if isinstance(j, dict) and "models" in j:
                return dict(kind="ollama", base=b, models=usable_models(j))
            j = _get_json(b + "/v1/models")
            if isinstance(j, dict) and "data" in j:
                ids = [m["id"] for m in j["data"] if not any(k in str(m["id"]).lower() for k in NOT_CHAT)]
                return dict(kind="openai", base=b, models=[(i, 0.0) for i in ids] or [("local-model", 0.0)])
        return None

    found, exe = probe(), ollama_exe()
    if found is None and start and exe:
        try:
            subprocess.Popen([exe, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, creationflags=NOWIN)
        except OSError:
            return None
        for _ in range(int(wait * 2)):
            time.sleep(0.5)
            found = probe()
            if found:
                break
    return found


def _stream_lines(url, payload, cancel, on_json, sse=False):
    """POST JSON to a local server and feed every streamed JSON line to on_json, staying cancellable."""
    q, box = queue.Queue(), {}

    def worker():
        try:
            req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                         headers={"content-type": "application/json"})
            box["r"] = r = _local.open(req, timeout=1800)
            for raw in r:
                line = raw.decode("utf-8", "ignore").strip()
                if sse:
                    if not line.startswith("data:"):
                        continue
                    line = line[5:].strip()
                    if line == "[DONE]":
                        break
                if line:
                    q.put(("j", json.loads(line)))
            q.put(("end", None))
        except Exception as e:
            q.put(("err", e))

    def stop():                                     # closing the connection also makes the server stop generating
        try:
            box["r"].close()
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()
    while True:
        try:
            kind, val = q.get(timeout=0.25)
        except queue.Empty:
            if cancel.is_set():
                stop()
                raise Cancelled()
            continue
        if cancel.is_set():
            stop()
            raise Cancelled()
        if kind == "j":
            on_json(val)
        elif kind == "end":
            return
        else:
            stop()
            raise val


def pull_model(info, cancel, on_frac):
    """One-time download of a small model into Ollama (it must have been confirmed by the person first)."""
    if info["kind"] != "ollama":
        raise RuntimeError("no model is loaded in your local AI server")
    last = None
    for name in PULL_CHOICES:
        def line(j):
            if j.get("error"):
                raise RuntimeError(str(j["error"]))
            if j.get("total", 0) > 50e6:                # ignore the tiny manifest layers
                on_frac(min(1.0, j.get("completed", 0) / j["total"]))
        try:
            _stream_lines(info["base"] + "/api/pull", {"model": name, "name": name, "stream": True}, cancel, line)
            return name
        except Cancelled:
            raise
        except Exception as e:
            last = e
    raise RuntimeError(f"could not download a model ({last})")


def _text(tr, s, e, limit):
    return " ".join(t for a, b, t in (tr or []) if b > s and a < e)[:limit]


def _json_of(text):
    try:
        return json.loads(text[text.index("{"): text.rindex("}") + 1])
    except ValueError:
        raise RuntimeError("its reply was not in the expected format")


def _director_prompt(cands, opening=""):
    lines = [f'[{c["id"]}] {c["where"]}, {c["e"] - c["s"]:.0f}s, driven by {c["why"]}\n'
             f'    just before: "{c["before"] or "(nothing)"}"\n    moment: "{c["text"] or "(no speech)"}"' for c in cands]
    return ("You edit a successful YouTube gaming channel. Below are candidate moments cut from a long stream, in "
            "stream order. Transcripts are automatic and may be wrong or empty. Judge each moment the way a viewer "
            "would, including a viewer who has not seen the earlier parts: funny, surprising, great reactions, clear "
            "setup and payoff, or story progress is good; dead air, repetitive chatter, fragments that make no sense "
            "without missing context, technical trouble and meandering talk are bad. Be selective: most moments "
            "should score below 6.\n\n" + "\n".join(lines) +
            (f'\n\nThe stream opens like this: "{opening}"' if opening else "") +
            '\n\nReply with ONLY JSON like {"moments":[{"id":1,"score":7,"title":"Three to six word title"}],'
            '"hook_id":1,"context":"One sentence for a new viewer"}. Score each moment 0 to 10 and include every id. '
            "hook_id is the single moment that works best as a teaser at the very start for someone who knows nothing "
            "about this stream: clear premise, strong payoff. context is one sentence of at most 20 words telling a "
            "viewer who missed earlier parts what is going on (use the opening).")


def _parse_director(text):
    j = _json_of(text)
    try:
        rated = {int(m["id"]): (float(m["score"]), str(m.get("title", "")).strip()) for m in j["moments"]}
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("its reply was not in the expected format")
    try:
        hook = int(j.get("hook_id"))
    except (TypeError, ValueError):
        hook = None
    return rated, hook, str(j.get("context") or "").strip()[:220]


def _claude_text(prompt, key):
    body = json.dumps({"model": DIRECTOR_MODEL, "max_tokens": 4000,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, method="POST", headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError({401: "the API key was rejected", 404: f"model {DIRECTOR_MODEL} was not found",
                            429: "rate limited or out of credit"}.get(e.code, f"HTTP {e.code}"))
    except (urllib.error.URLError, TimeoutError, OSError):
        raise RuntimeError("could not reach the Anthropic API")
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


def _local_text(prompt, items, schema, info, model, cancel, on_progress):
    """Ask a model on this PC (Ollama native API, or any OpenAI-style local server) and return its raw reply."""
    ollama = info["kind"] == "ollama"
    msgs, state = [{"role": "user", "content": prompt}], {"text": "", "n": -1}

    def feed(piece):
        state["text"] += piece
        n = state["text"].count('"id"')                      # one per rated item: a progress signal
        if n != state["n"]:
            state["n"] = n
            on_progress(min(1.0, n / max(1, items)))

    def attempt(strict):
        state["text"], state["n"] = "", -1
        if ollama:
            def line(j):
                if j.get("error"):
                    raise RuntimeError(str(j["error"]))
                feed(j.get("message", {}).get("content", ""))
            body = {"model": model, "messages": msgs, "stream": True, "format": schema if strict else "json",
                    "options": {"temperature": 0.2, "num_ctx": min(16384, max(4096, len(prompt) // 3 + 2500))}}
            _stream_lines(info["base"] + "/api/chat", body, cancel, line)
        else:
            body = {"model": model, "messages": msgs, "stream": True, "temperature": 0.2, "max_tokens": 3000}
            if strict:
                body["response_format"] = {"type": "json_object"}
            _stream_lines(info["base"] + "/v1/chat/completions", body, cancel,
                          lambda j: feed((j.get("choices") or [{}])[0].get("delta", {}).get("content") or ""), sse=True)

    try:
        try:
            attempt(True)
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            attempt(False)                                   # an older server that does not know structured output
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode("utf-8", "ignore")).get("error", "")
            detail = detail.get("message", "") if isinstance(detail, dict) else str(detail)
        except Exception:
            pass
        raise RuntimeError(f"model {model} was not found" if e.code == 404 else
                           f"the local AI said: {detail or 'HTTP ' + str(e.code)}")
    except (urllib.error.URLError, OSError):
        raise RuntimeError("could not reach the local AI")
    return state["text"]


class AI:
    """One door to whichever AI the person chose: a model on this PC (free) or the Anthropic API."""
    def __init__(s, mode, key="", info=None, model="", cancel=None, label=""):
        s.mode, s.key, s.info, s.model, s.cancel, s.label = mode, key, info, model, cancel, label

    def text(s, prompt, items, schema, on_progress=lambda x: None):
        if s.mode == "claude":
            return _claude_text(prompt, s.key)
        return _local_text(prompt, items, schema, s.info, s.model, s.cancel, on_progress)


def rank_shorts(cands, ai, on_progress=lambda x: None):
    """AI opinion on Short candidates: {id: (score 0-10, type, hook caption, title)}."""
    lines = [f'[{c["id"]}] {c["where"]}, {c["e"] - c["s"]:.0f}s\n    "{c["text"] or "(no speech)"}"' for c in cands]
    prompt = ("You run a YouTube Shorts channel for a gaming streamer. Below are clips cut from a long stream. A viewer "
              "has never heard of this channel or seen the game, so a clip has to be funny, surprising or skillful on "
              "its own, with the premise clear in the first second and a satisfying end. Funny interactions, "
              "unexpected moments and impressive gameplay score high. Clips that need earlier context, have a slow "
              "setup or have no payoff score low. Transcripts are automatic and may be wrong.\n\n" + "\n".join(lines) +
              '\n\nReply with ONLY JSON like {"shorts":[{"id":1,"score":7,"type":"funny","hook":"At most 8 words stating '
              'the premise","title":"Short title"}]}. type is funny, unexpected or skill. Score 0 to 10 and include every id.')
    j = _json_of(ai.text(prompt, len(cands), SHORTS_SCHEMA, on_progress))
    try:
        return {int(m["id"]): (float(m["score"]), str(m.get("type", "")).lower(), str(m.get("hook", "")).strip(),
                               str(m.get("title", "")).strip()) for m in j["shorts"]}
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("its reply was not in the expected format")


def quick_title(tr, s, e):
    """A free, no-AI chapter title: the most reactive phrase in the moment, trimmed, with strong swearing masked."""
    segs = [x for x in (tr or []) if x[1] > s and x[0] < e]
    if not segs:
        return ""
    best = max(segs, key=lambda x: (_seg_excite(x[2])[0], len(x[2])))
    if _seg_excite(best[2])[0] < 1.0:                  # ordinary chatter makes a bland chapter, so leave it unnamed
        return ""
    words = re.findall(r"[\w']+", best[2])
    while words and words[0].lower() in {"okay", "ok", "so", "um", "uh", "like", "and", "but", "well", "yeah", "alright"}:
        words.pop(0)
    mask = {"fuck": "f***", "fucking": "f***ing", "shit": "s***", "dammit": "d***it", "goddamn": "g****mn"}
    title = " ".join(mask.get(w.lower(), w) for w in words[:6])
    return title[:1].upper() + title[1:]


def chapters(cuts, hook):
    """YouTube chapter lines for the finished video, from the director's titles (none without a director)."""
    t, lines = 0.0, []
    for i, (f, s, e, title) in enumerate(cuts):
        name = "Cold open" if i == 0 and hook else title
        if name and (not lines or (e - s >= 10 and lines[-1][1] != name)):
            lines.append((t, name))
        t += e - s
    if len(lines) < 3:
        return ""
    if lines[0][0] > 0:
        lines.insert(0, (0.0, "Intro"))
    return "\n".join(f"{mmss(t)} {n}" for t, n in lines)


# ---------- editing: premise-first windows, continuity, setup clip, Shorts ----------
SW, SH = 1080, 1920                   # Shorts are vertical
SHORT_MAX = 59.0                      # seconds
CARD_SECS = 3.5
DANGLE = {"and", "but", "because", "cause", "which", "or", "then", "also", "anyway", "plus"}      # "so" often opens a new sentence
REFER = {"it", "its", "that", "this", "those", "these", "they", "he", "she", "them", "him", "her", "there"}
EXPLAIN = {"today", "welcome", "trying", "goal", "previously", "basically", "mission", "challenge", "series", "episode",
           "objective", "plan", "need", "building", "build", "going", "gonna"}
EXPLAIN_RX = re.compile(r"\b(today|this video|this episode|last time|previously|our goal|welcome|we('re| are| will)? "
                        r"(going|gonna|trying))\b")


def _first_word(text):
    w = TOKEN.findall(text.lower())
    return w[0] if w else ""


def _opens_dangling(text):
    return _first_word(text) in DANGLE or _first_word(text) in REFER


def _ends_open(text):
    t = text.rstrip()
    return bool(t) and not t.endswith((".", "?", "!", '"', ")", "…"))


def _fix_edges(tr, s, e, lo, hi, dur, late=False):
    """Pull a clip's edges to whole phrases and out of dangling thoughts. Returns (start, end, warnings).
    late=True (Shorts, cold open): if only the tail of a phrase is left at the start, begin on the next phrase."""
    flags, starts = [], [x[0] for x in tr]

    def seg_at(t):
        i = bisect.bisect_right(starts, t) - 1
        return i if i >= 0 and tr[i][1] > t else None

    i = seg_at(s + 0.01)
    if i is not None and s - tr[i][0] <= 8.0:                 # inside a phrase: step back to where it begins
        nxt = tr[i + 1] if i + 1 < len(tr) else None
        if late and tr[i][1] - s <= 2.5 and nxt and nxt[0] - tr[i][1] <= 1.5 and nxt[0] - s <= 3.5 and nxt[0] < e - 4:
            s = nxt[0] - 0.1                                      # skip the tail of old setup, open on the premise
        else:
            s = tr[i][0] - 0.15
    k = bisect.bisect_right(starts, s + 0.3) - 1
    k = k if k >= 0 and tr[k][1] > s else k + 1               # the first phrase of the clip
    hops = 0
    while 0 <= k < len(tr):                                   # begin on a thought that makes sense by itself
        text, prev = tr[k][2], (tr[k - 1] if k > 0 else None)
        w0 = _first_word(text)
        cont = text[:1].islower() or (prev is not None and _ends_open(prev[2]))      # continues the sentence before
        need = 2 if cont or w0 in DANGLE else 1 if w0 in REFER else 0                # "and then...", "that was..."
        if hops >= min(need, 2):
            break
        if prev is None or tr[k][0] - prev[1] > 2.0 or s - prev[0] > 12.0:
            flags.append("starts mid-thought")
            break
        s, k, hops = prev[0] - 0.15, k - 1, hops + 1
    m = seg_at(e - 0.01)
    if m is not None and tr[m][1] - e <= 5.0:                 # ends inside a phrase: let it finish
        e = tr[m][1] + 0.3
    else:
        m = bisect.bisect_right(starts, e) - 1
    hops = 0
    while 0 <= m < len(tr) and _ends_open(tr[m][2]):          # "...and then he" needs the rest of the thought
        if m + 1 >= len(tr) or hops >= 2 or tr[m + 1][0] - tr[m][1] > 1.0 or tr[m + 1][1] - e > 7.0:
            if m + 1 < len(tr) and tr[m + 1][0] - tr[m][1] <= 1.0:
                flags.append("ends mid-thought")
            break
        e, m, hops = tr[m + 1][1] + 0.3, m + 1, hops + 1
    return max(lo, s), min(hi, e, dur), flags


def _explain_score(text):
    low = text.lower()
    toks = TOKEN.findall(low)
    return sum(1 for t in toks if t in EXPLAIN) + 2.0 * bool(EXPLAIN_RX.search(low)) + 0.5 * (len(toks) >= 10)


def context_clip(tr, window=900.0, max_len=18.0):
    """The phrase early in the footage that best explains what is going on (a goal, 'last time...'), as (start, end)."""
    best, top = None, 0.0
    for i, (a, b, text) in enumerate(tr or []):
        if a > window:
            break
        if _explain_score(text) > top:
            best, top = i, _explain_score(text)
    if best is None or top < 3:
        return None
    s, e, j = tr[best][0], tr[best][1], best
    while j + 1 < len(tr) and e - s < max_len and tr[j + 1][0] - e <= 1.2:
        j += 1
        e = tr[j][1]
    return max(0.0, s - 0.15), e + 0.3


def moment_window(sc, w, t_peak, max_len, lo=0.0, hi=None):
    """Premise-first window around a peak: it starts on the phrase that sets the moment up (no earlier), and ends
    when the reaction has played out, on a phrase boundary. Too long? The setup is cut, the payoff is kept."""
    _, score = _signals(sc, w)
    n = len(score)
    dur = n * WIN
    hi = dur if hi is None else hi
    i = min(n - 1, max(0, int(t_peak / WIN)))
    pk = float(score[i])
    floor = max(1.0, 0.3 * pk)
    j = i
    while j > 0 and i - j < 12 and score[j - 1] >= floor:         # where the energy started to climb
        j -= 1
    k, dips = i, 0
    while k < n - 1 and k - i < 24:                               # until the reaction dies down and stays down
        if score[k + 1] >= max(0.8, 0.22 * pk):
            k, dips = k + 1, 0
        elif dips < 2:
            k, dips = k + 1, dips + 1
        else:
            break
    s, e = max(lo, j * WIN - 1.5), min(hi, (k + 1) * WIN + 0.8)
    while s < j * WIN - 0.5 and e - s > 6 and score[min(n - 1, int(s / WIN))] < -0.5:
        s += 0.5                                                  # never open on dead air
    if sc.tr:
        s, e, _ = _fix_edges(sc.tr, s, e, lo, hi, dur, late=True)
    if e - s > max_len:
        s = max(s, e - max_len)
        if sc.tr:                                                 # restart on the next phrase, not mid-word
            nxt = [x[0] for x in sc.tr if s - 0.01 <= x[0] <= s + 4.0]
            s = nxt[0] - 0.1 if nxt else s
    return max(lo, s), min(hi, e)


def shorts_candidates(plans, order, info, per_file=10):
    """Standalone Short candidates, premise first, each with a local score. The AI can re-rank them later."""
    out = []
    for f in order:
        sc, pl = plans[f]
        w = pl["w"] if any(pl["w"]) else manual_weights(sc, 0.5)       # flat footage: still look for its best bits
        parts, score = _signals(sc, w)
        n = len(score)
        if n * WIN < 20:
            continue
        ranked_i = np.argsort(-score)
        for thr in (max(2.2, pl["params"]["bar"] - 0.4), 1.8, 1.2, 0.6, -50):    # relax the bar until there is a choice
            taken = []
            for i in ranked_i:
                if score[i] < thr or len(taken) >= per_file:
                    break
                if all(abs(int(i) - t) * WIN >= 30 for t in taken):
                    taken.append(int(i))
            if len(taken) >= 3 or n * WIN < 150:
                break
        for i in taken:
            t = (i + 0.5) * WIN
            s, e = moment_window(sc, w, t, SHORT_MAX - 14)
            if e - s < 12:                                            # too thin to be worth posting: play out the aftermath
                e = min(n * WIN, s + 12)
                if sc.tr:
                    s, e, _ = _fix_edges(sc.tr, s, e, 0.0, n * WIN, n * WIN, late=True)
            pre = score[max(0, i - 24): max(0, i - 6)]
            pre = pre[pre > -98]
            peak = float(score[i])
            surprise = peak - (float(np.median(pre)) if len(pre) else 0.0)
            at = [float(p[i]) for p in parts]
            segs = [x for x in (sc.tr or []) if x[1] > s and x[0] < e]
            words = sum(len(TOKEN.findall(x[2].lower())) for x in segs) if sc.tr is not None else None
            laughs = sum(1 for x in segs for tok in TOKEN.findall(x[2].lower()) if LAUGH.match(tok))
            kind = ("funny" if at[2] >= 2.0 or laughs >= 2 else
                    "action" if at[1] >= 2.0 and at[1] >= at[0] else "unexpected")           # driven by what is on screen
            standalone = words is None or words >= 6 or kind == "action"
            loc = (0.5 * min(1, max(0, peak / 8)) + 0.3 * min(1, max(0, surprise / 8)) +
                   {"funny": 0.2, "unexpected": 0.18, "action": 0.15}[kind] - (0 if standalone else 0.15))
            out.append(dict(f=f, s=s, e=e, t=t, peak=peak, surprise=surprise, kind=kind, standalone=standalone,
                            loc=loc, w=w, weak=peak < 1.8, text=_text(sc.tr, s, e, 350), why=" + ".join(
                                n_ for n_, v in zip(("audio", "visual", "speech"), at) if v >= 1.5) or "audio",
                            where=f"{Path(f).name} @ {mmss(s)}", hook="", title=""))
    for i, c in enumerate(out, 1):
        c["id"] = i
    return out


def select_shorts(cands, ai=None, order=()):
    """Pick the best 3 to 5 Shorts: strongest first, varied in kind, never two from the same minute or so."""
    kmap = {"skill": "action", "funny": "funny", "unexpected": "unexpected", "action": "action"}
    for c in cands:
        c["final"] = c["loc"]
        if ai and c["id"] in ai:
            sc_, typ, hook, title = ai[c["id"]]
            c["final"] = 0.4 * c["loc"] + 0.6 * min(10.0, max(0.0, sc_)) / 10
            c["kind"], c["hook"], c["title"] = kmap.get(typ, c["kind"]), hook, title
    ranked = sorted(cands, key=lambda c: -c["final"])
    n = min(5, max(3, sum(1 for c in ranked if c["final"] >= 0.55)))
    chosen, kinds = [], {}

    def ok(c):
        return all(not (c["f"] == d["f"] and abs(c["t"] - d["t"]) < 90) for d in chosen)

    for c in ranked:                                              # first pass keeps the mix varied
        if len(chosen) < n and ok(c) and (kinds.get(c["kind"], 0) < 2 or len(cands) <= 6):
            chosen.append(c)
            kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
    for c in ranked:                                              # then fill up to the minimum if it came up short
        if len(chosen) < min(3, len(ranked)) and c not in chosen and all(c["s"] >= d["e"] or c["e"] <= d["s"] or c["f"] != d["f"] for d in chosen):
            chosen.append(c)
    return chosen


def _srt_time(t):
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def write_srt(path, tr, s, e):
    """Subtitles for a Short, timed from the start of the clip (for captions in your editor). Returns lines written."""
    n, rows = 0, []
    for a, b, text in tr or []:
        if b > s and a < e:
            n += 1
            rows.append(f"{n}\n{_srt_time(max(0, a - s))} --> {_srt_time(min(e - s, b - s))}\n{text}\n")
    if rows:
        Path(path).write_text("\n".join(rows), encoding="utf-8")
    return n


def find_font():
    """A bold font for on-screen text, or None."""
    for p in ("C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/arial.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"):
        if os.path.exists(p):
            return p
    return None


def _drawtext_ok():
    try:
        return b" drawtext " in ff(["ffmpeg", "-hide_banner", "-filters"])
    except Exception:
        return False


def _fp(path):
    """A path inside an ffmpeg filter: forward slashes, escaped drive colon."""
    return str(path).replace("\\", "/").replace(":", "\\:")


def _text_file(path, text, width):
    Path(path).write_text("\n".join(textwrap.wrap(text, width)[:4]), encoding="utf-8")
    return path


def render_card(out, part, line, font, enc, fps, w, h, dur=CARD_SECS):
    """A short title card: 'PART n' and one line telling a new viewer what is going on."""
    out = Path(out)
    draw = []
    if part:
        draw.append(f"drawtext=fontfile='{_fp(font)}':textfile='{_fp(_text_file(out.with_suffix('.a.txt'), f'PART {part}', 20))}'"
                    f":fontsize={h // 11}:fontcolor=white:x=(w-text_w)/2:y=h/2-{h // 5}")
    if line:
        draw.append(f"drawtext=fontfile='{_fp(font)}':textfile='{_fp(_text_file(out.with_suffix('.b.txt'), line, 36))}'"
                    f":fontsize={h // 22}:fontcolor=0xdfe3ee:line_spacing=14:x=(w-text_w)/2:y=h/2-{h // 14}")
    vf = ",".join(draw + [f"fade=t=in:d=0.4,fade=t=out:st={dur - 0.4}:d=0.4", "format=yuv420p"])
    ff(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x14161b:s={w}x{h}:r={fps}:d={dur}",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", str(dur), "-vf", vf, *enc,
        "-c:a", "aac", "-b:a", "192k", "-shortest", str(out)])


def render_short(src, s, e, out, layout, enc, hook_text="", font=None, sw=SW, sh=SH):
    """One vertical Short: blurred-fill or centre-crop layout, optional premise caption in the first seconds,
    a soft fade-out so it loops without a jolt, and the volume leveled for YouTube."""
    dur = e - s
    cap = ""
    if hook_text and font:
        tf = _text_file(Path(out).with_suffix(".hook.txt"), hook_text, 18)
        cap = (f",drawtext=fontfile='{_fp(font)}':textfile='{_fp(tf)}':fontsize={sh // 30}:fontcolor=white:"
               f"box=1:boxcolor=black@0.6:boxborderw={sh // 80}:line_spacing=10:x=(w-text_w)/2:y=h*0.1:"
               f"enable='between(t,0,2.8)'")
    if layout == "crop":
        fc = f"[0:v]scale=-2:{sh},crop={sw}:{sh},fps=30{cap},format=yuv420p[v]"
    else:
        fc = (f"[0:v]split=2[bg][fg];[bg]scale={sw}:{sh}:force_original_aspect_ratio=increase,crop={sw}:{sh},"
              f"boxblur=24:4[b];[fg]scale={sw}:-2[f];[b][f]overlay=(W-w)/2:(H-h)/2,fps=30{cap},format=yuv420p[v]")
    ff(["ffmpeg", "-y", "-v", "error", "-ss", f"{s:.2f}", "-i", str(src), "-t", f"{dur:.2f}",
        "-filter_complex", fc, "-map", "[v]", "-map", "0:a:0?", *enc,
        "-af", f"loudnorm=I=-14:TP=-1.5:LRA=11,afade=t=in:d=0.03,afade=t=out:st={max(0.0, dur - 0.3):.2f}:d=0.3",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", str(out)])
    Path(out).with_suffix(".hook.txt").unlink(missing_ok=True)


def output_offset(cuts, f, t_):
    """Where, in the finished video, a moment of the source plays (None if it was cut out)."""
    pos = 0.0
    for cf, s, e, _ in cuts:
        if cf == f and s <= t_ <= e:
            return pos + (t_ - s)
        pos += e - s
    return None


def choose_hook(scands, plans, info, cuts, cap=12.0):
    """The cold open: a premise-first window around the best standalone moment that plays LATE in the finished
    video, so it is not the same footage as the opening minutes. Returns (clip or None, earliest allowed offset)."""
    total = sum(e - s for _, s, e, _ in cuts)
    early = min(480.0, 0.4 * total)
    pool = []
    for c in scands:
        off = output_offset(cuts, c["f"], c["t"])
        if off is not None and off >= early:
            pool.append(c)
    pool = [c for c in pool if c["standalone"]] or pool
    if not pool:
        return None, early
    best = max(pool, key=lambda c: c.get("final", c["loc"]))
    sc, pl = plans[best["f"]]
    s, e = moment_window(sc, best["w"], best["t"], cap)
    if e - s < 5:
        e = min(info.get(best["f"], (e + 5, 0))[0], s + 5)
    return (best["f"], s, e, ""), early


# ---------- scene editor: keep the stream, remove only what is dead or dull ----------
SCENE_GAP = 4.0       # a silent, static stretch this long separates two scenes
SCENE_MAX = 150.0     # a longer scene is split at its quietest moment
MAX_SKIP = 300.0      # never skip more than this much real content in a row, or the viewer loses the thread
KEEP_AT = 0.25        # a scene scoring at least this is kept
SURE_AT = 0.65        # a scene scoring at least this is always kept, whatever an AI says
RATE_FROM = 0.12      # scenes below this are obviously not worth an AI's time
FLOOR = 0.20          # the automatic edit never keeps a scene scoring below this
EDIT_CEIL, EDIT_MAX_SEC = 0.75, 5400    # only a sanity limit: length is meant to follow the content


def _runs(mask):
    d = np.diff(np.concatenate([[0], mask.astype(np.int8), [0]]))
    return list(zip(np.flatnonzero(d == 1).tolist(), np.flatnonzero(d == -1).tolist()))


def activity(sc):
    """True wherever something is going on: the picture is changing, someone is talking, or a real audio event."""
    n = len(sc.a)
    act = np.zeros(n, bool)
    if sc.vraw is not None:
        lv = np.log1p(sc.vraw[:n])
        act |= lv >= max(np.log1p(0.3), 0.5 * float(np.median(lv)))     # not frozen, and not far stiller than usual
    if sc.s is not None:
        act |= sc.s > -98                                   # somebody (streamer or game character) is talking
    act |= sc.a > 1.0                                       # a real audio event
    if sc.vraw is None and sc.s is None:
        act |= sc.a > -98
    for a, b in _runs(~act):                                # ignore blips shorter than 1.5 s
        if b - a < 3 and a > 0 and b < n:
            act[a:b] = True
    return act


def _change_points(sc, n, half=20, spacing=40):
    """Where the kind of content changes (gameplay -> cutscene -> menu ...): the natural cut points inside a long run."""
    feats = []
    if sc.vraw is not None:
        feats.append(np.log1p(sc.vraw[:n]))
    feats.append(np.clip(sc.araw[:n], -80, 0))
    if sc.s is not None:
        feats.append((sc.s > -98).astype(float))
    F = np.stack([(x - np.percentile(x, 10)) / max(np.percentile(x, 90) - np.percentile(x, 10), 1e-3) for x in feats])
    cs = np.concatenate([np.zeros((F.shape[0], 1)), np.cumsum(F, axis=1)], axis=1)
    i = np.arange(n)
    l0, r1 = np.maximum(0, i - half), np.minimum(n, i + half)
    d = np.sqrt((((cs[:, r1] - cs[:, i]) / np.maximum(1, r1 - i) - (cs[:, i] - cs[:, l0]) / np.maximum(1, i - l0)) ** 2).sum(0))
    d[:half], d[max(half, n - half):] = 0, 0
    thr, pts = max(0.5, float(np.percentile(d, 90))), []
    for k in np.argsort(-d):
        if d[k] < thr:
            break
        if all(abs(int(k) - q) >= spacing for q in pts):
            pts.append(int(k))
    return sorted(pts)


def _scene_value(sn):
    dialogue = min(1.0, sn["words"] / max(1.0, 0.6 * sn["dur"])) if sn["words"] else 0.0
    return (0.20 * sn["loud"] + 0.15 * sn["motion"] + 0.30 * dialogue + 0.15 * min(1, max(0, sn["spike"] / 6)) +
            0.20 * min(1, max(0, sn["react"] / 4)) - 0.3 * sn["dead"])        # talking outweighs silent movement


def make_scenes(sc, w, f="", first_id=1):
    """Split one file into its natural scenes (at dead gaps and where the content changes) and describe each:
    how loud, how much is happening, how much talking, how reactive. Scenes are judged against the whole stream."""
    n = len(sc.a)
    w = w if any(w) else manual_weights(sc, 0.5)           # nothing stands out: still describe what is there
    parts, score = _signals(sc, w)
    act = activity(sc)
    joined = act.copy()
    for a, b in _runs(~act):                                # a short quiet gap does not split a scene
        if b - a < int(SCENE_GAP / WIN) and a > 0 and b < n:
            joined[a:b] = True
    comp = _avg(np.clip(np.maximum.reduce([x for x in (sc.a, sc.v, sc.s) if x is not None]), -3, 6), 7)
    cps = _change_points(sc, n)
    lv = np.log1p(sc.vraw[:n]) if sc.vraw is not None else None
    mlo, mhi = (float(np.percentile(lv, 25)), float(np.percentile(lv, 90))) if lv is not None else (0.0, 1.0)
    db = np.clip(sc.araw[:n], -80, 0)
    llo, lhi = (float(np.percentile(db[act], 30)), float(np.percentile(db[act], 90))) if act.any() else (-60.0, -10.0)
    scenes, sid = [], first_id
    for a0, b0 in _runs(joined):
        edges = [a0] + [c for c in cps if a0 + 12 < c < b0 - 12] + [b0]          # split where the content changes
        spans = []
        for a, b in zip(edges, edges[1:]):
            while (b - a) * WIN > SCENE_MAX:                # and split anything still too long where it is quietest
                lo_i = a + int(90 / WIN)
                k = lo_i + int(np.argmin(comp[lo_i: a + int(SCENE_MAX / WIN)]))
                spans.append((a, k))
                a = k
            spans.append((a, b))
        for a, b in spans:
            dur = (b - a) * WIN
            if dur < 3:
                continue
            seg = score[a:b]
            live = seg[seg > -98]
            segs_tr = [x for x in (sc.tr or []) if x[1] > a * WIN and x[0] < b * WIN]
            words = sum(len(TOKEN.findall(x[2].lower())) for x in segs_tr) if sc.tr is not None else None
            means = [float(np.mean(np.clip(p[a:b], 0, None))) for p in parts]
            sn = dict(id=sid, f=f, a=a, b=b, s=a * WIN, e=b * WIN, dur=dur, words=words,
                      loud=float(np.clip((np.mean(db[a:b]) - llo) / max(lhi - llo, 1e-3), 0, 1)),
                      spike=float(live.max() - np.median(live)) if len(live) else 0.0,    # a burst above the scene's own level
                      react=float(sc.s[a:b].max()) if sc.s is not None else 0.0,
                      motion=float(np.clip((np.median(lv[a:b]) - mlo) / max(mhi - mlo, 1e-6), 0, 1)) if lv is not None else 0.5,
                      dead=1.0 - float(act[a:b].mean()),
                      kind="avs"[int(np.argmax(means))] if max(means) > 0 else ("s" if (words or 0) > 0.6 * dur else "a"),
                      text=_text(sc.tr, a * WIN, b * WIN, 220), vid=lv is not None, pick=None, rank=None, title="",
                      keep=False, bridge=False, attach=False)
            sn["heur"] = sn["value"] = _scene_value(sn)
            scenes.append(sn)
            sid += 1
    return scenes


def bridge(scenes):
    """Never skip more than MAX_SKIP seconds of real gameplay in a row: put the best skipped gameplay scene back."""
    for _ in range(60):
        stretches, cur, seen_keep = [], [], False
        for sn in scenes:
            if sn["keep"]:
                if cur and seen_keep:
                    stretches.append(cur)
                cur, seen_keep = [], True
            else:
                cur.append(sn)
        worst = next((st for st in stretches if sum(x["dur"] * (1 - x["dead"]) for x in st) > MAX_SKIP), None)
        cands = [x for x in (worst or []) if x["value"] >= RATE_FROM and (x["motion"] >= 0.25 or not x["vid"])]
        if not cands:
            break
        best = max(cands, key=lambda x: x["value"])
        best["keep"] = best["bridge"] = True


def engagement_ratio(scenes, cfg):
    """How much of the (non-dead) footage a finished YouTube video keeps. Tight, because viewers leave at the first
    boring moment. Richer footage keeps a little more. In manual mode 'How picky' sets it."""
    if cfg.get("manual"):
        return float(np.clip(0.35 - 0.25 * cfg["select"], 0.08, 0.40))
    active = sum(s["dur"] * (1 - s["dead"]) for s in scenes) or 1.0
    strong = sum(s["dur"] for s in scenes if s["heur"] >= 0.45) / active
    return float(np.clip(0.14 + 0.30 * strong, 0.14, 0.30))


def _budget(scenes, cfg):
    active = sum(s["dur"] * (1 - s["dead"]) for s in scenes)
    ratio = engagement_ratio(scenes, cfg)
    return min(ratio * active, (cfg["max_min"] * 60) or EDIT_MAX_SEC), ratio


def balance_density(scenes, ratio, window=600.0):
    """Even pacing: no ten-minute stretch may keep much more than the target share of the footage (a slow first half
    that speeds up later). The weakest scenes in an overstuffed stretch go."""
    cap = 1.3 * ratio
    wins, dropped = {}, 0
    for sn in scenes:
        wins.setdefault((sn["f"], int(sn["s"] // window)), []).append(sn)
    for sns in wins.values():
        act = sum(s["dur"] * (1 - s["dead"]) for s in sns)
        kept = sum(s["dur"] for s in sns if s["keep"])
        for sn in sorted((s for s in sns if s["keep"] and not s["attach"] and s["heur"] < SURE_AT), key=lambda s: s["value"]):
            if act < 120 or kept <= cap * act:
                break
            sn["keep"], kept, dropped = False, kept - sn["dur"], dropped + 1
    return dropped


def attach_payoffs(scenes):
    """A short scene that follows a kept scene directly is usually the reaction to what just happened. It goes with it:
    a joke without its punchline, or a fight without the aftermath, is not a finished moment."""
    n = 0
    for prev, sn in zip(scenes, scenes[1:]):
        if (prev["keep"] and not prev["attach"] and not sn["keep"] and prev["f"] == sn["f"] and prev["b"] == sn["a"]
                and sn["dur"] <= 45 and sn["dead"] < 0.5 and (sn["react"] >= 2.0 or sn["heur"] >= 0.2)):
            sn["keep"] = sn["attach"] = True
            n += 1
    return n


def _finish(scenes, budget, ratio):
    """Shared by the automatic edit and the AI edit: never come up empty, keep the pace even, never lose the thread."""
    notes = []
    have = sum(s["dur"] for s in scenes if s["keep"])
    if have < 0.6 * budget:                                  # nothing stood out: keep the best of what is there
        for sn in sorted((s for s in scenes if not s["keep"] and s["dead"] < 0.5), key=lambda s: -s["heur"]):
            if have >= 0.6 * budget:
                break
            sn["keep"], have = True, have + sn["dur"]
        notes.append("Not much stood out, so it kept the most interesting scenes rather than nothing")
    attach_payoffs(scenes)
    n = balance_density(scenes, ratio)
    if n:
        notes.append(f"Evened out the pacing ({n} scene(s) dropped from overstuffed stretches)")
    bridge(scenes)
    return notes


def decide(scenes, cfg, total):
    """The automatic edit (no AI): the strongest scenes, up to a YouTube-sized share of the footage."""
    budget, ratio = _budget(scenes, cfg)
    for sn in scenes:
        sn["keep"], sn["bridge"], sn["attach"], sn["value"] = False, False, False, sn["heur"]
    used = 0.0
    for sn in sorted(scenes, key=lambda s: -s["heur"]):
        if sn["dead"] >= 0.8 or sn["heur"] < FLOOR:
            continue
        if sn["heur"] >= SURE_AT or used < budget:
            sn["keep"], used = True, used + sn["dur"]
    return _finish(scenes, budget, ratio)


def scene_pieces(sc, scenes, cfg, dur):
    """Kept scenes -> cut spans (start, end, title, scene id): edges on whole phrases; dead stretches (and, on Tight,
    silent lulls with nothing happening) trimmed from inside a scene. Also returns warnings for edges that still
    start or end mid-thought."""
    act = activity(sc)
    tight = cfg.get("tighten", 1)
    minrun = {1: 6, 2: 4}.get(tight, 0)
    lull = None
    if tight >= 2 and sc.s is not None and sc.vraw is not None:     # silent, calm, no talking: dead air a viewer skips
        n = len(sc.a)
        lv = np.log1p(sc.vraw[:n])
        mot = np.clip((lv - np.percentile(lv, 25)) / max(np.percentile(lv, 90) - np.percentile(lv, 25), 1e-6), 0, 1)
        lull = (sc.s <= -98) & (sc.a < 1.0) & (mot < 0.45)
    keep = [sn for sn in scenes if sn["keep"]]
    spans, warn = [], {}
    for k, sn in enumerate(keep):
        touch_prev = k > 0 and keep[k - 1]["b"] == sn["a"]
        touch_next = k + 1 < len(keep) and keep[k + 1]["a"] == sn["b"]
        s, e = (sn["s"] if touch_prev else max(0.0, sn["s"] - 0.5)), (sn["e"] if touch_next else min(dur, sn["e"] + 0.5))
        cuts_ = []
        if minrun:
            for a, b in _runs(~act[sn["a"]: sn["b"]]):
                if b - a >= minrun:
                    cuts_.append(((sn["a"] + a) * WIN + 0.3, (sn["a"] + b) * WIN - 0.3))
        if lull is not None:
            for a, b in _runs(lull[sn["a"]: sn["b"]]):
                if b - a >= 8:
                    cuts_.append(((sn["a"] + a) * WIN + 0.5, (sn["a"] + b) * WIN - 0.5))
        cuts_.sort()
        pos = s
        for c0, c1 in cuts_ + [(e, e)]:
            if c1 <= pos:
                continue
            if c0 - pos >= 3.0:
                spans.append([pos, c0, sn["title"], sn["id"]])
            pos = max(pos, c1)
    pieces, prev_end = [], 0.0
    for s, e, title, sid in spans:
        fl = []
        if sc.tr:
            s, e, fl = _fix_edges(sc.tr, s, e, prev_end, dur, dur)
        s = max(s, prev_end)
        if pieces and s - prev_end <= 1.0:
            s = prev_end                                     # a tiny gap is not worth a cut
        if e - s < 3.0:                                      # a clip this short is a jarring flash, not an edit
            continue
        pieces.append((s, e, title or (quick_title(sc.tr, s, e) if e - s >= 20 else ""), sid))
        if fl:
            warn[s] = fl
        prev_end = e
    return pieces, warn


def ai_edit(scenes, cfg, total, ai, progress=lambda frac, label: None):
    """The AI director's edit. It ranks, batch by batch, the scenes worth keeping; this code enforces the same keep
    budget on every batch (so strictness cannot drift and the pace stays even), then the AI reads the kept story as a
    whole and puts back only what a later scene truly needs. Returns (scenes restored, context line for a new viewer)."""
    budget, ratio = _budget(scenes, cfg)
    for sn in scenes:
        sn["pick"], sn["rank"], sn["title"] = None, None, ""
    todo = [sn for sn in scenes if sn["heur"] >= RATE_FROM and sn["dead"] < 0.8]
    for i in range(0, len(todo), 30):
        batch = todo[i: i + 30]
        got = pick_scenes(batch, ai, ratio, lambda x, i=i, n=len(batch): progress((i + x * n) / max(1, len(todo)) * 0.8,
                                                                                 "AI director is picking scenes"))
        ids = {sn["id"]: sn for sn in batch}
        room = ratio * sum(sn["dur"] * (1 - sn["dead"]) for sn in batch)
        used = sum(sn["dur"] for sn in batch if sn["heur"] >= SURE_AT)
        for sn in batch:
            sn["pick"] = False
        for r, (k, title) in enumerate((k, t_) for k, t_ in got if k in ids):
            sn = ids[k]
            sn["rank"], sn["title"] = r, title
            if sn["heur"] >= SURE_AT:
                sn["pick"] = True
            elif used < room:                                # out of room: the model's weaker choices go
                sn["pick"], used = True, used + sn["dur"]
    for sn in scenes:
        sn["keep"] = bool(sn["pick"]) or (sn["heur"] >= SURE_AT and sn["dead"] < 0.8)
        sn["bridge"], sn["attach"] = False, False
        sn["value"] = (0.4 * sn["heur"] + 0.6 * (1 - sn["rank"] / 30)) if sn["pick"] else 0.4 * sn["heur"]
    _finish(scenes, budget, ratio)
    ids_, context = review_story(scenes, ai, lambda x: progress(0.8 + 0.2 * x, "AI director is checking the story"))
    byid, restored = {sn["id"]: sn for sn in scenes}, 0
    for k in ids_:
        if k in byid and not byid[k]["keep"]:
            byid[k]["keep"] = byid[k]["bridge"] = True
            restored += 1
    bridge(scenes)
    return restored, context


def scene_edit(sc, w, cfg, dur, f="", first_id=1):
    """The whole editing decision for one file without an AI: scenes, kept spans, and notes for the person."""
    scenes = make_scenes(sc, w, f, first_id)
    extra = decide(scenes, cfg, dur)
    pieces, warn = scene_pieces(sc, scenes, cfg, dur)
    by_id = {sn["id"]: sn for sn in scenes}
    kept = sum(e - s for s, e, _, _ in pieces)
    notes = [f"{len(scenes)} scenes: {sum(1 for s in scenes if s['keep'])} kept, "
             f"{sum(1 for s in scenes if not s['keep'])} cut",
             f"Keeps {mmss(kept)} of {mmss(dur)} ({kept / max(dur, 1) * 100:.0f}%): a tight, YouTube-style edit"]
    nb = sum(1 for s in scenes if s["bridge"])
    if nb:
        notes.append(f"Restored {nb} scene(s) so no big stretch of gameplay disappears")
    notes += extra
    return dict(scenes=scenes, pieces=pieces, warn=warn, notes=notes,
                spans=[(s, e, by_id[sid]["kind"]) for s, e, _, sid in pieces])


def _tags(sn):
    """What the scene looked and sounded like, in words, so the AI can tell gameplay from a menu or idle chatter."""
    bits = []
    if sn["vid"]:
        bits.append("busy motion on screen" if sn["motion"] >= 0.6 else "moderate motion" if sn["motion"] >= 0.3 else
                    "little motion on screen" if sn["motion"] >= 0.1 else "static screen")
    bits.append("loud" if sn["loud"] >= 0.66 else "normal volume" if sn["loud"] >= 0.33 else "quiet")
    bits.append("no talking" if not sn["words"] else "constant talking" if sn["words"] > sn["dur"] else "some talking")
    return ", ".join(bits)


def pick_scenes(batch, ai, ratio, on_progress=lambda x: None):
    """The AI's ranked picks for a batch: [(scene id, chapter title)], best first."""
    lines = [f'[{c["id"]}] {mmss(c["s"])}, {c["dur"]:.0f}s, {_tags(c)}\n    "{c["text"] or "(no speech)"}"' for c in batch]
    prompt = ("You are the editor of a successful YouTube gaming channel. You are turning a long stream into ONE FINISHED "
              "VIDEO that viewers watch to the end with no further editing. Viewers leave at the first boring moment, so "
              f"be ruthless: a finished video keeps only about {ratio * 100:.0f}% of the stream.\n\n"
              "KEEP a scene only if real gameplay or a story moment is on screen AND it is entertaining or essential: funny "
              "or surprising moments, great reactions, skillful or tense play, clear progress toward a goal, and a short "
              "setup that a later payoff needs. CUT everything else: dead air, quiet walking or waiting, menus, inventory, "
              "maps, loading, desktop or other screens, the streamer reading chat or chatting about unrelated things, "
              "repeated attempts (keep only the best or funniest one), slow explanations, and anything that would make "
              "a viewer reach for the skip button.\n\n"
              "Each scene says what the screen was doing, how loud it was and how much was said (the transcript mixes the "
              "streamer and the game and may be wrong). A scene with a static or low-motion screen where the streamer "
              "talks is usually a menu, map or chatter: cut it unless it is a story cutscene or something funny is "
              "said.\n\n" + "\n".join(lines) +
              '\n\nReply with ONLY JSON like {"keep":[{"id":12,"title":"Three to six word title"}]}. List only the '
              "scenes worth keeping, best first. Keep fewer rather than more.")
    j = _json_of(ai.text(prompt, len(batch), PICK_SCHEMA, on_progress))
    try:
        return [(int(m["id"]), str(m.get("title", "")).strip()) for m in j["keep"]]
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("its reply was not in the expected format")


def review_story(scenes, ai, on_progress=lambda x: None):
    """AI check that the kept scenes still make sense. Returns (ids of skipped scenes to restore, context line)."""
    lines, skipped, seen = [], [], False
    for sn in scenes:
        if sn["keep"]:
            if skipped and seen and sum(x["dur"] for x in skipped) >= 20:
                big = sorted(skipped, key=lambda x: -x["dur"])[:3]
                lines.append(f"    (skipped {mmss(sum(x['dur'] for x in skipped))} here: " +
                             "; ".join(f'[{x["id"]}] "{x["text"][:80] or "no speech"}"' for x in big) + ")")
            lines.append(f'[{sn["id"]}] {mmss(sn["s"])}, {sn["dur"]:.0f}s "{sn["title"]}": "{sn["text"][:110] or "no speech"}"')
            skipped, seen = [], True
        else:
            skipped.append(sn)
    cap = max(1, int(0.1 * sum(1 for s in scenes if s["keep"])))
    prompt = ("You are checking a TIGHT YouTube edit of a gaming stream for continuity. A viewer who has not seen the "
              "stream will watch only the kept scenes (the lines that start with a scene id). Skipped stretches are shown "
              "in parentheses with the scenes inside them. The video is meant to be short and fast, so restore a skipped "
              "scene ONLY if a later kept scene would be confusing without it (a goal, a setup, a cause) and it shows "
              "gameplay or a story beat.\n\n" + "\n".join(lines) +
              f'\n\nReply with ONLY JSON like {{"restore":[3,7],"context":"One sentence"}}. restore lists the ids of '
              f"skipped scenes that must be put back (at most {cap}; an empty list is the normal, good answer). context is "
              "one sentence of at most 20 words telling a viewer who missed earlier parts what is going on.")
    j = _json_of(ai.text(prompt, 1, STORY_SCHEMA, on_progress))
    try:
        ids = [int(x) for x in j.get("restore", [])][:cap]
    except (TypeError, ValueError):
        ids = []
    return ids, str(j.get("context") or "").strip()[:220]


# ---------- cache ----------
def cache_paths(proj, f, track, model="base"):
    k = hashlib.md5(f"{f}{os.path.getmtime(f)}".encode()).hexdigest()[:10]
    d = proj / "cache"
    return d / f"{k}_a{track}.npy", d / f"{k}_v.npy", d / f"{k}_t{track}_{model}.json"


def cached(proj, f, track, visual, speech, model):
    """(audio, visual-or-None, transcript-or-None) from an earlier analysis, or None if it was not done yet."""
    try:
        a, v, t = cache_paths(proj, f, track, model)
        if not a.exists() or (visual and not v.exists()) or (speech and not t.exists()):
            return None
        tr = [tuple(x) for x in json.loads(t.read_text(encoding="utf-8"))] if speech else None
        return np.load(a), (np.load(v) if visual else None), tr
    except (OSError, ValueError):
        return None


def merge_runs(items):
    """Pieces that continue each other are rendered as one run, so continuous gameplay has no cut inside it."""
    runs = []
    for f, s, e, title in items:
        if runs and f is not None and runs[-1][0] == f and abs(s - runs[-1][2]) < 0.02:
            runs[-1] = (f, runs[-1][1], e, runs[-1][3])
        else:
            runs.append((f, s, e, title))
    return runs


def report_text(proj, cfg, files, info, plans, scenes, scands, chosen, notes):
    """Everything the editor decided and why, for the person to check (and to send me when something looks wrong)."""
    L = [f"STREAM CUTTER REPORT   project: {proj.name}   {time.strftime('%Y-%m-%d %H:%M')}", "",
         f"Mode: {'your own settings' if cfg.get('manual') else 'automatic'} | AI director: {cfg['ai']} | speech: {cfg['speech']} | "
         f"video scan: {cfg['visual']} | Shorts: {cfg.get('shorts')}", ""]
    for f, (sc, pl) in plans.items():
        L.append(f"{Path(f).name}: {mmss(info[f][0])} | signal weights audio/visual/speech = "
                 f"{tuple(round(x, 2) for x in pl['w'])} | speech covers {'-' if sc.talk is None else format(sc.talk * 100, '.0f') + '%'}")
    kept = [s for s in scenes if s["keep"]]
    L += ["", f"{len(scenes)} scenes, {len(kept)} kept ({mmss(sum(s['dur'] for s in kept))} of {mmss(sum(s['dur'] for s in scenes))} of scene time)",
          "Legend: KEEP, cut, RESTORED (put back so no big stretch of gameplay disappears or the story makes sense), WITH PREV (the reaction that follows a kept moment)", "",
          f"{'id':>3}  {'time':>14} {'len':>5}  {'decision':9} {'score':>5} {'AI':>4}  what is in it"]
    for s in scenes:
        L.append(f"{s['id']:>3}  {mmss(s['s']):>6}-{mmss(s['e']):<7} {s['dur']:4.0f}s  "
                 f"{'RESTORED' if s['bridge'] else 'WITH PREV' if s['attach'] else 'KEEP' if s['keep'] else 'cut':9} {s['value']:5.2f} "
                 f"{'-' if s['pick'] is None else ('#' + str(s['rank'] + 1)) if s['pick'] else 'no':>4}  {s['title'] + ' | ' if s['title'] else ''}{s['text'][:90]}")
    L += ["", f"Short candidates found: {len(scands)}; chosen: {len(chosen)}"]
    if cfg.get("shorts") and len(chosen) < 3:
        L.append("  Fewer than 3 Shorts: " + ("no moment stood out from the rest of the footage even after relaxing the bar."
                                             if not scands else "too few separate moments to choose from."))
    L += [""] + [f"Note: {n}" for n in notes]
    return "\n".join(L)


# ---------- full pipeline ----------
def build(proj, files, cfg, emit, cancel):
    """Runs everything and reports through emit(tuple). Events:
    stage(i, run|done), prog(0-1), sub(0-1 or None, text), file(path, col, text), dur(path, sec),
    analysis(path, audio, visual, transcript), done(dict)."""
    out, tmp = proj / "output", proj / "output" / "_tmp"
    (proj / "cache").mkdir(parents=True, exist_ok=True)
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    vis_on, sp_on = cfg["visual"], cfg["speech"]
    wts = [1.0, 2.0 if vis_on else 0.0, 4.0 if sp_on else 0.0, {"off": 0.3, "claude": 0.8, "local": 4.0}[cfg["ai"]],
           4.0, 1.5 if cfg.get("shorts") else 0.0, 0.3]            # share of the progress bar for each stage
    cum = [0.0]
    for x in wts:
        cum.append(cum[-1] + x / sum(wts))
    S = lambda i, x: cum[i] + (cum[i + 1] - cum[i]) * x
    run_notes = []

    def chk():
        if cancel.is_set():
            raise Cancelled()

    try:
        info = {}
        for f in files:
            try:
                info[f] = probe(f)
            except Exception:
                raise RuntimeError(f"Couldn't read {Path(f).name}. Is it a valid video file?")
            emit(("file", f, "len", mmss(info[f][0])))
            emit(("dur", f, info[f][0]))
        total = sum(d for d, _ in info.values()) or 1

        # 1. listen
        emit(("stage", 0, "run"))
        dbs, base = {}, 0.0
        for f in files:
            chk()
            dur, name = info[f][0], Path(f).name
            apath = cache_paths(proj, f, cfg["track"], cfg["speech_model"])[0]

            def frac(x):
                emit(("prog", S(0, (base + x * dur) / total)))
                emit(("sub", x, f"Listening to {name}  ·  {x * 100:.0f}%"))
                emit(("file", f, "status", f"Listening {x * 100:.0f}%"))

            if apath.exists():
                db = np.load(apath)
                frac(1)
            else:
                db = loudness(f, cfg["track"], dur, frac, cancel)
                if not len(db) and cfg["track"]:
                    db = loudness(f, 0, dur, frac, cancel)
                if len(db):
                    np.save(apath, db)
            dbs[f] = db
            base += dur
        emit(("stage", 0, "done"))

        # 2. watch
        emit(("stage", 1, "run"))
        viss, base = {}, 0.0
        if vis_on:
            for f in files:
                chk()
                dur, name = info[f][0], Path(f).name
                vpath = cache_paths(proj, f, cfg["track"], cfg["speech_model"])[1]

                def frac(x):
                    emit(("prog", S(1, (base + x * dur) / total)))
                    emit(("sub", x, f"Watching {name}  ·  {x * 100:.0f}%"))
                    emit(("file", f, "status", f"Watching {x * 100:.0f}%"))

                if vpath.exists():
                    v = np.load(vpath)
                    frac(1)
                else:
                    v = watch(f, dur, frac, cancel)
                    if len(v):
                        np.save(vpath, v)
                viss[f] = v if len(v) else None
                base += dur
        emit(("stage", 1, "done"))

        # 3. read speech
        emit(("stage", 2, "run"))
        trs, base = {}, 0.0
        if sp_on:
            for f in files:
                chk()
                dur, name = info[f][0], Path(f).name
                tpath = cache_paths(proj, f, cfg["track"], cfg["speech_model"])[2]

                def frac(x):
                    emit(("prog", S(2, (base + x * dur) / total)))
                    emit(("sub", x, f"Reading speech in {name}  ·  {x * 100:.0f}%"))
                    emit(("file", f, "status", f"Reading speech {x * 100:.0f}%"))

                if tpath.exists():
                    trs[f] = [tuple(x) for x in json.loads(tpath.read_text(encoding="utf-8"))]
                    frac(1)
                else:
                    tr = transcribe(f, cfg["track"], dur, cfg["speech_model"], frac, cancel,
                                    lambda m: emit(("sub", None, m)))
                    if tr is None:
                        run_notes.append("Speech reading is not part of this build, so it went without it")
                        break
                    tpath.write_text(json.dumps(tr), encoding="utf-8")
                    trs[f] = tr
                base += dur
        emit(("stage", 2, "done"))

        # 4. pick: edit the stream (keep what is worth watching, cut what is dead or dull), then build the opening
        emit(("stage", 3, "run"))
        plans = {}
        for f in files:
            if not len(dbs[f]):
                emit(("file", f, "status", "No audio"))
                continue
            emit(("analysis", f, dbs[f], viss.get(f), trs.get(f)))
            plans[f] = (lambda sc: (sc, plan(sc, cfg)))(scores(dbs[f], viss.get(f), trs.get(f)))
        order = [f for f in files if f in plans]
        tr_of, dur_of = {f: plans[f][0].tr for f in order}, {f: info[f][0] for f in order}
        scenes = []
        for f in order:
            scenes += make_scenes(plans[f][0], plans[f][1]["w"], f, len(scenes) + 1)
        run_notes.extend(decide(scenes, cfg, total))
        if not any(tr_of.values()):
            run_notes.append("Speech was not read, so quiet dialogue and interactions cannot be recognized and may be cut. "
                             "Use the speech build with 'Read speech' on to protect them")
        scands = shorts_candidates(plans, order, info) if (cfg.get("shorts") or cfg["hook"]) else []
        context_line, sh_ai, ai = (cfg.get("series_note") or "").strip(), None, None

        def stepcb(lo, hi, label):
            def cb(x):
                emit(("prog", S(3, lo + (hi - lo) * x)))
                emit(("sub", x, f"{label}  ·  {x * 100:.0f}%"))
            return cb

        mode = cfg["ai"]
        if mode != "off" and not any(plans[f][0].tr for f in order):
            run_notes.append("The AI director needs speech reading, so it was skipped")
        elif mode != "off":
            try:
                if mode == "claude":
                    if not cfg.get("api_key"):
                        raise RuntimeError("no API key was entered")
                    emit(("sub", None, "Asking Claude to review the scenes…"))
                    ai = AI("claude", key=cfg["api_key"], cancel=cancel, label="Claude")
                else:
                    emit(("sub", None, "Looking for your local AI…"))
                    lai = find_local_ai(start=True)
                    if lai is None:
                        raise RuntimeError("no local AI was found. Is Ollama running?")
                    model = choose_model(lai["models"], cfg.get("ai_model", ""))
                    if not model:
                        if not cfg.get("ai_pull_ok"):
                            raise RuntimeError("no model is installed in your local AI")
                        model = pull_model(lai, cancel, stepcb(0.0, 0.3, "Downloading a small AI model, one time"))
                    ai = AI("local", info=lai, model=model, cancel=cancel, label=f"local AI, {model}")
            except Cancelled:
                raise
            except Exception as ex:
                run_notes.append(f"AI director skipped: {ex}. Used the automatic edit instead")
        if ai:
            try:
                emit(("sub", None, f"AI director ({ai.label}) is reading the scenes…"))
                restored, ctx = ai_edit(scenes, cfg, total, ai, lambda fr, label: stepcb(0.3, 0.8, label)(fr))
                run_notes.append(f"AI director ({ai.label}) picked {sum(1 for s in scenes if s['pick'])} of "
                                 f"{sum(1 for s in scenes if s['pick'] is not None)} scenes"
                                 + (f" and restored {restored} to keep the story whole" if restored else ""))
                context_line = context_line or ctx
            except Cancelled:
                raise
            except Exception as ex:
                for sn in scenes:
                    sn["pick"], sn["rank"], sn["title"] = None, None, ""
                decide(scenes, cfg, total)                                   # back to the automatic edit, consistently
                run_notes.append(f"AI director skipped: {ex}. Used the automatic edit instead")
            if cfg.get("shorts") and scands:
                try:
                    emit(("sub", None, "AI is judging the Short candidates…"))
                    sh_ai = rank_shorts(scands, ai, stepcb(0.8, 1.0, "AI is judging the Short candidates"))
                except Cancelled:
                    raise
                except Exception as ex:
                    run_notes.append(f"AI Short ranking skipped: {ex}")
        if scands:
            select_shorts(scands, sh_ai)                                    # annotates each candidate with its final score

        cuts, warn = [], {}
        for f in order:
            pcs, w_ = scene_pieces(plans[f][0], [sn for sn in scenes if sn["f"] == f], cfg, dur_of[f])
            cuts += [(f, s, e, title) for s, e, title, _ in pcs]
            warn.update({(f, s): fl for s, fl in w_.items()})
            by_id = {sn["id"]: sn for sn in scenes}
            emit(("final", f, [(s, e, by_id[sid]["kind"]) for s, e, _, sid in pcs]))
            emit(("file", f, "status", f"{sum(1 for sn in scenes if sn['f'] == f and sn['keep'])} of "
                                       f"{sum(1 for sn in scenes if sn['f'] == f)} scenes"))
            emit(("file", f, "kept", mmss(sum(e - s for s, e, _, _ in pcs))))
        nb = sum(1 for s in scenes if s["bridge"])
        run_notes.append(f"{len(scenes)} scenes: kept {sum(1 for s in scenes if s['keep'])}, cut {sum(1 for s in scenes if not s['keep'])}"
                         + (f" ({nb} restored so nothing big goes missing)" if nb else ""))
        hook_clip, early = choose_hook(scands, plans, info, cuts) if (cfg["hook"] and len(cuts) >= 3 and plans) else (None, 0)
        if hook_clip:
            run_notes.append(f"Cold open is from {mmss(output_offset(cuts, hook_clip[0], (hook_clip[1] + hook_clip[2]) / 2) or 0)} "
                             f"into the video, so you do not watch the same footage twice early on")
        elif cfg["hook"] and len(cuts) >= 3:
            run_notes.append("No strong moment from the later part of the video was found for a cold open, so it skipped "
                             "one rather than repeat the opening")
        font = find_font()
        can_text = bool(font) and _drawtext_ok()
        front, part = [], int(cfg.get("part") or 0)
        if cfg.get("card", True) and (part or context_line):
            if can_text:
                front.append((None, 0.0, CARD_SECS, ""))                      # the title card (rendered, not cut from footage)
                run_notes.append((f"Part {part}. " if part else "") + (f'Title card says: "{context_line}" (edit it in your editor if it is off)'
                                                                       if context_line else "Title card added"))
            else:
                run_notes.append("The title card was skipped: no font or text support was found")
        cc = context_clip(tr_of[order[0]]) if (cfg.get("setup", True) and order and tr_of.get(order[0])) else None
        if cc and not any(c[0] == order[0] and c[1] < cc[1] and c[2] > cc[0] for c in cuts):
            front.append((order[0], cc[0], cc[1], "Setup"))                   # so a new viewer is not lost
        hook = hook_clip is not None
        items = ([hook_clip] if hook else []) + front + cuts
        emit(("prog", S(3, 1)))
        emit(("stage", 3, "done"))
        if not cuts:
            raise RuntimeError("Nothing worth keeping was found in this footage. Try Fine-tune (lower 'How picky'), "
                               "turn on 'Read speech', or check the audio track.")

        # 5. render the full video
        emit(("stage", 4, "run"))
        stem = "rough_cut_" + time.strftime("%Y%m%d_%H%M")
        vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
              f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,fps={FPS},format=yuv420p")
        enc = (["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "21"] if cfg["gpu"]
               else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])
        runs = merge_runs(items)
        tot, done, parts = sum(e - s for _, s, e, _ in runs), 0.0, []
        for i, (f, s, e, _t) in enumerate(runs):
            chk()
            emit(("sub", done / tot, f"Rendering part {i + 1} of {len(runs)}"))
            emit(("prog", S(4, done / tot)))
            p = tmp / f"{i:04d}.mp4"
            if f is None:
                render_card(p, part, context_line, font, enc, FPS, W, H)
            else:
                ff(["ffmpeg", "-y", "-v", "error", "-ss", f"{s:.2f}", "-i", f, "-t", f"{e - s:.2f}",
                    "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf, *enc,
                    "-af", f"afade=t=in:d=0.04,afade=t=out:st={max(0.0, e - s - 0.04):.3f}:d=0.04",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", str(p)])
            done += e - s
            parts.append(p)
        emit(("stage", 4, "done"))

        # 6. Shorts
        emit(("stage", 5, "run"))
        made, sdir = [], out / f"{stem}_shorts"
        if cfg.get("shorts"):
            chosen = select_shorts(scands, sh_ai) if scands else []
            if not chosen:
                run_notes.append("No clearly Short-worthy moments were found in this footage")
            sdir.mkdir(parents=True, exist_ok=True)
            plan_lines = []
            for n, c in enumerate(chosen, 1):
                chk()
                emit(("sub", (n - 1) / len(chosen), f"Rendering Short {n} of {len(chosen)}"))
                emit(("prog", S(5, (n - 1) / len(chosen))))
                name = f"short_{n:02d}_{c['kind']}"
                hook_text = c["hook"] if cfg.get("shorts_hook", True) else ""
                render_short(c["f"], c["s"], c["e"], sdir / f"{name}.mp4", cfg.get("shorts_layout", "blur"), enc,
                             hook_text, font if can_text else None)
                tr = plans[c["f"]][0].tr
                write_srt(sdir / f"{name}.srt", tr, c["s"], c["e"])
                first = next((x[2] for x in (tr or []) if x[0] >= c["s"] - 0.3 and x[0] < c["e"]), "")
                made.append(name)
                plan_lines += [f"Short {n} · {c['kind']} · score {c['final']:.2f} · {c['e'] - c['s']:.0f} s",
                               f"  Source:   {Path(c['f']).name}  {mmss(c['s'])} - {mmss(c['e'])}",
                               f"  Opens on: \"{first[:70]}\"" if first else "  Opens on: the action itself (no speech)",
                               "  (low confidence: nothing in this footage stood out strongly)" if c.get("weak") else "",
                               f"  Hook caption: {c['hook']}" if c["hook"] else "  Hook caption: (none; turn on the AI director to write one)",
                               f"  Title idea:   {c['title']}" if c["title"] else "", ""]
            if chosen:
                (sdir / "shorts_plan.txt").write_text("\n".join(x for x in plan_lines if x != "" or True), encoding="utf-8")
        emit(("stage", 5, "done"))

        # 7. export
        emit(("stage", 6, "run"))
        emit(("sub", 0.5, "Joining clips and writing edit files"))
        label = lambda i, f, t: ("[title card]" if f is None else ("[cold open] " if i == 0 and hook else "") +
                                 ("[setup] " if t == "Setup" else ""))
        rows = []
        for i, (f, s, e, t) in enumerate(items):
            if f is None:
                rows.append(f"{label(i, f, t)}  {mmss(e - s)}")
                continue
            w_ = warn.get((f, s), [])
            rows.append(f"{label(i, f, t)}{Path(f).name}   {mmss(s)} - {mmss(e)}" + (f"   {t}" if t and t != "Setup" else "")
                        + (f"   ⚠ {'; '.join(w_)}" if w_ else ""))
        (out / f"{stem}_cuts.txt").write_text("\n".join(rows), encoding="utf-8")
        (out / f"{stem}_report.txt").write_text(report_text(proj, cfg, files, info, plans, scenes, scands,
                                                           select_shorts(scands, sh_ai) if scands else [], run_notes), encoding="utf-8")
        ch = chapters(items, hook)
        if ch:
            (out / f"{stem}_chapters.txt").write_text(ch, encoding="utf-8")
            run_notes.append("Wrote YouTube chapters")
        fps = info[files[0]][1]
        tc = lambda n: f"{n // (fps * 3600):02}:{n // (fps * 60) % 60:02}:{n // fps % 60:02}:{n % fps:02}"
        lines, rec = [f"TITLE: {proj.name}", "FCM: NON-DROP FRAME", ""], fps * 3600
        for i, (f, s, e, _t) in enumerate([x for x in runs if x[0] is not None], 1):
            a_, b_ = round(s * fps), round(e * fps)
            lines += [f"{i:03}  AX       AA/V  C        {tc(a_)} {tc(b_)} {tc(rec)} {tc(rec + b_ - a_)}",
                      f"* FROM CLIP NAME: {Path(f).name}", ""]
            rec += b_ - a_
        (out / f"{stem}.edl").write_text("\n".join(lines), encoding="utf-8")
        lst = tmp / "list.txt"
        lst.write_text("".join("file '" + q.as_posix().replace("'", "'\\''") + "'\n" for q in parts), encoding="utf-8")
        final = out / f"{stem}.mp4"
        post = (["-c:v", "copy", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "192k"]
                if cfg["normalize"] else ["-c", "copy"])          # level the volume for YouTube (-14 LUFS)
        ff(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), *post, str(final)])
        emit(("stage", 6, "done"))
        emit(("prog", 1.0))
        emit(("sub", 1.0, "Finished"))
        emit(("done", dict(video=final, folder=out, moments=len(items), kept=tot, src=total, hook=hook, notes=run_notes,
                           report=out / f"{stem}_report.txt",
                           shorts=len(made), shorts_dir=sdir if made else None)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
