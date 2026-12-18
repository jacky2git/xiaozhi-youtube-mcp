# server.py (MCP-enabled)
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
import subprocess, json, re, threading, tempfile, os, glob, html, time, urllib.request, urllib.parse
from fastapi_mcp import FastApiMCP  # 新增导入

app = FastAPI(title="XiaoZhi YouTube Server", version="0.6.0")

# Alarm scheduling + TTS (see alarm_server.py). Routes must be registered
# before FastApiMCP wraps the app so alarm_* become MCP tools.
from alarm_server import router as alarm_router, start_alarm_scheduler
app.include_router(alarm_router)
# Central Weather Administration open data (REST + file download).
from weather_cwa import router as weather_router
app.include_router(weather_router)
# Dify knowledge base retrieval (knowledge_search MCP tool).
from knowledge_dify import router as knowledge_router
app.include_router(knowledge_router)
start_alarm_scheduler()

# --- 原有代码（保持不变）---
state = {"current": None, "queue": [], "paused": False}
lock = threading.Lock()

def run_ytdlp(args, timeout=90):
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist", "--js-runtimes", "deno"] + args
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"yt-dlp timed out after {timeout}s: {args}", flush=True)
        raise HTTPException(status_code=504, detail=f"yt-dlp timed out after {timeout}s")
    except FileNotFoundError as exc:
        print(f"yt-dlp/deno missing: {exc}", flush=True)
        raise HTTPException(status_code=500, detail=f"yt-dlp/deno missing: {exc}")
    if p.returncode:
        detail = (p.stderr or p.stdout or "yt-dlp error")[-1500:]
        print(f"yt-dlp failed rc={p.returncode}: {detail}", flush=True)
        raise HTTPException(status_code=502, detail=detail)
    return p.stdout

def valid_id(video_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise HTTPException(status_code=400, detail="Invalid YouTube video ID")



def parse_vtt(content, max_cues=2000):
    """Convert WebVTT cues into compact millisecond-based subtitle entries."""
    def to_ms(value):
        parts = value.strip().replace(",", ".").split(":")
        try:
            if len(parts) == 3:
                hours, minutes, seconds = parts
            elif len(parts) == 2:
                hours = 0
                minutes, seconds = parts
            else:
                return None
            whole, dot, fraction = seconds.partition(".")
            millis = int((fraction + "000")[:3]) if dot else 0
            return ((int(hours) * 60 + int(minutes)) * 60 + int(whole)) * 1000 + millis
        except (TypeError, ValueError):
            return None

    text = content.lstrip("\ufeff")
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text):
        lines = block.splitlines()
        timing_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            continue
        timing = lines[timing_index]
        match = re.match(r"\s*(\S+)\s+-->\s+(\S+)", timing)
        if not match:
            continue
        start_ms, end_ms = to_ms(match.group(1)), to_ms(match.group(2))
        if start_ms is None or end_ms is None or end_ms <= start_ms:
            continue
        raw_text = " ".join(lines[timing_index + 1:])
        raw_text = re.sub(r"<\d{2}:\d{2}:\d{2}\.\d{3}>", "", raw_text)
        raw_text = re.sub(r"</?[^>]+>", "", raw_text)
        raw_text = html.unescape(raw_text)
        raw_text = re.sub(r"\s+", " ", raw_text).strip()
        if not raw_text:
            continue
        if cues and cues[-1]["text"] == raw_text and cues[-1]["start_ms"] + cues[-1]["duration_ms"] >= start_ms:
            previous = cues[-1]
            previous["duration_ms"] = max(previous["start_ms"] + previous["duration_ms"], end_ms) - previous["start_ms"]
            continue
        cues.append({"start_ms": start_ms, "duration_ms": end_ms - start_ms, "text": raw_text})
        if len(cues) >= max_cues:
            break
    return cues


def choose_subtitle_track(info):
    """Prefer Traditional Chinese, then other Chinese, then English, then any available track."""
    manual = info.get("subtitles") or {}
    automatic = info.get("automatic_captions") or {}
    preferred = ("zh-Hant", "zh-TW", "zh-Hans", "zh", "en")
    for tracks, is_auto in ((manual, False), (automatic, True)):
        if not tracks:
            continue
        keys = list(tracks.keys())
        for language in preferred:
            match = next((key for key in keys if key.lower() == language.lower()), None)
            if match:
                return match, is_auto
        for prefix in ("zh-", "zh_", "en-"):
            match = next((key for key in keys if key.lower().startswith(prefix)), None)
            if match:
                return match, is_auto
        return keys[0], is_auto
    return None, None

@app.get("/")
def root():
    return {"service":"XiaoZhi YouTube Server", "version":"0.4.0", "mcp_sse":"/sse", "docs":"/docs", "alarms":"/alarm/list"}

@app.get("/health")
def health():
    return {"ok": True}

@app.get("/youtube/search")
def search(q: str, limit: int = 5):
    limit=max(1,min(limit,10))
    out=run_ytdlp(["--flat-playlist", "--dump-json", f"ytsearch{limit}:{q}"], timeout=60)
    results=[]
    for line in out.splitlines():
        try:
            x=json.loads(line)
            results.append({
                "id": x.get("id"),
                "title": x.get("title"),
                "duration": x.get("duration"),
                "channel": x.get("channel") or x.get("uploader"),
                "thumbnail": x.get("thumbnail"),
                "url": x.get("webpage_url") or f"https://www.youtube.com/watch?v={x.get('id')}"
            })
        except json.JSONDecodeError:
            continue
    return {"query":q, "results":results}

@app.get("/youtube/info/{video_id}")
def info(video_id: str):
    valid_id(video_id)
    out=run_ytdlp(["--dump-single-json", f"https://www.youtube.com/watch?v={video_id}"])
    x=json.loads(out)
    return {"id":x.get("id"),"title":x.get("title"),"duration":x.get("duration"),
            "channel":x.get("channel") or x.get("uploader"),"thumbnail":x.get("thumbnail"),
            "url":x.get("webpage_url")}

# Resolved googlevideo source URLs, cached so replay/resume does not
# re-run the slow yt-dlp extraction. They expire after a few hours.
_source_cache = {}
_source_lock = threading.Lock()
_source_locks = {}

def _lock_for(video_id):
    with _source_lock:
        return _source_locks.setdefault(video_id, threading.Lock())

def resolve_source(video_id):
    # One extraction per video at a time: /youtube/play pre-extracts in a
    # background thread, and the device usually fetches /youtube/audio a
    # few seconds later, while that extraction is still running. Without
    # this lock the audio request started a second, competing yt-dlp run
    # instead of waiting for the first one to land in the cache.
    with _lock_for(video_id):
        with _source_lock:
            cached = _source_cache.get(video_id)
            if cached and time.time() - cached[1] < 4 * 3600:
                return cached[0]
        # android_vr extracts in ~15 s on this host vs ~68 s for the default
        # client chain (ios/web_safari lack the format, tv is DRM-blocked).
        source = run_ytdlp(["--extractor-args", "youtube:player_client=android_vr",
                            "--socket-timeout", "10",
                            "-f", "bestaudio/best", "-g",
                            f"https://www.youtube.com/watch?v={video_id}"]).strip().splitlines()[0]
        with _source_lock:
            _source_cache[video_id] = (source, time.time())
        return source

def prewarm_source(video_id):
    try:
        resolve_source(video_id)
    except Exception as exc:
        print(f"source prewarm failed for {video_id}: {exc}", flush=True)

# Downloaded-song cache: play() starts the download in the background
# while the LLM/device round-trip happens, and audio() streams from the
# growing file. Repeat plays are instant.
MUSIC_CACHE_DIR = os.environ.get("MUSIC_CACHE_DIR", "/data/cache/music")
_music_lock = threading.Lock()
_music_downloading = set()
_SEARCH_CACHE_FILE = "/data/cache/search_cache.json"
try:
    with open(_SEARCH_CACHE_FILE) as _f:
        _search_cache = json.load(_f)
except Exception:
    _search_cache = {}

def _music_path(video_id):
    return os.path.join(MUSIC_CACHE_DIR, f"{video_id}_64k.mp3")

def _download_music(video_id):
    path = _music_path(video_id)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return
    with _music_lock:
        if video_id in _music_downloading:
            return
        _music_downloading.add(video_id)
    try:
        os.makedirs(MUSIC_CACHE_DIR, exist_ok=True)
        for attempt in range(3):
            ytdlp = subprocess.Popen(
                ["yt-dlp", "--no-warnings", "--no-progress", "--no-playlist",
                 "--js-runtimes", "deno", "--socket-timeout", "10",
                 "-f", "bestaudio/best", "-o", "-",
                 f"https://www.youtube.com/watch?v={video_id}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            with open(path + ".part", "wb") as out:
                proc = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", "pipe:0", "-vn", "-ac", "1", "-ar", "24000",
                    "-f", "mp3", "-b:a", "64k", "pipe:1"],
                    stdin=ytdlp.stdout, stdout=out, stderr=subprocess.DEVNULL)
                ytdlp.stdout.close()
                proc.wait()
            ytdlp.wait()
            if os.path.exists(path + ".part") and os.path.getsize(path + ".part") > 0:
                os.replace(path + ".part", path)
                print(f"music cached: {video_id}", flush=True)
                return
            print(f"music download attempt {attempt + 1} empty: {video_id}", flush=True)
    finally:
        with _music_lock:
            _music_downloading.discard(video_id)

@app.get("/youtube/audio/{video_id}")
def audio(video_id: str):
    valid_id(video_id)
    def chunks():
        path = _music_path(video_id)
        threading.Thread(target=_download_music, args=(video_id,), daemon=True).start()
        # Wait for the cache file to appear (extraction takes ~20 s),
        # then stream it, tailing growth until the download finishes.
        offset = 0
        # Pacing clock starts at the first audio byte, not at request
        # time: extraction can take ~20 s, and counting that wait would
        # grant ~1 MB of burst credit, overflowing the device queues
        # exactly like the unpaced version.
        pace_start = None
        deadline = time.time() + 180
        while time.time() < deadline:
            part = path + ".part"
            current = path if os.path.exists(path) else part
            if os.path.exists(current):
                with open(current, "rb") as f:
                    f.seek(offset)
                    while True:
                        chunk = f.read(8192)
                        if chunk:
                            offset += len(chunk)
                            if pace_start is None:
                                pace_start = time.time()
                            yield chunk
                            # Pace to ~4x realtime (96 kbps = 12 KB/s):
                            # bursting the whole cached file at LAN speed
                            # overflows the device HTTP/decoder queues and
                            # the song stutters.
                            elapsed = time.time() - pace_start
                            ahead = offset / 24576.0 - elapsed
                            if ahead > 0:
                                time.sleep(min(ahead, 2.0))
                            elif ahead < -2.0:
                                # Behind schedule (device paused for a
                                # conversation, or download was slow):
                                # forgive the backlog beyond 2 s so the
                                # resume does not burst to catch up.
                                pace_start += -ahead - 2.0
                        elif os.path.exists(path):
                            return
                        elif time.time() > deadline:
                            return
                        else:
                            time.sleep(0.05)
            else:
                with _music_lock:
                    downloading = video_id in _music_downloading
                if not downloading and offset == 0:
                    return  # download failed after retries
                time.sleep(0.05)
    return StreamingResponse(chunks(), media_type="audio/mpeg",
        headers={"Cache-Control": "no-cache",
                 "Content-Disposition": f'inline; filename="{video_id}_64k.mp3"'})


def _subtitles_impl(video_id: str):
    """
    Return publicly available YouTube-provided subtitles as timed cues.
    This endpoint does not bypass YouTube access controls or authentication.
    """
    valid_id(video_id)
    video_url = f"https://www.youtube.com/watch?v={video_id}"

    # First inspect metadata to choose one available language track without downloading audio/video.
    try:
        info_out = run_ytdlp(["--dump-single-json", video_url])
        info = json.loads(info_out)
    except (json.JSONDecodeError, HTTPException) as exc:
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=502, detail="Unable to read YouTube video metadata")

    language, is_auto = choose_subtitle_track(info)
    base = {
        "video_id": video_id,
        "title": info.get("title") or "",
        "artist": info.get("channel") or info.get("uploader") or "",
    }
    if not language:
        return {**base, "available": False, "reason": "No accessible YouTube subtitles", "subtitles": []}

    with tempfile.TemporaryDirectory(prefix="xiaozhi-subs-") as temp_dir:
        output_template = os.path.join(temp_dir, "%(id)s.%(language)s.%(ext)s")
        mode_args = ["--write-auto-subs"] if is_auto else ["--write-subs"]
        cmd = [
            "yt-dlp", "--no-warnings", "--no-playlist", "--js-runtimes", "deno",
            *mode_args, "--sub-langs", language, "--sub-format", "vtt/best",
            "--convert-subs", "vtt", "--skip-download",
            "-o", output_template, video_url
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="Subtitle retrieval timed out")
        if proc.returncode != 0:
            # A track listed in metadata may no longer be available; report this as unavailable.
            return {
                **base, "available": False, "language": language,
                "reason": "Subtitle track is not currently accessible", "subtitles": []
            }

        files = glob.glob(os.path.join(temp_dir, "*.vtt"))
        if not files:
            return {
                **base, "available": False, "language": language,
                "reason": "No supported VTT subtitle file was returned", "subtitles": []
            }
        try:
            with open(files[0], "r", encoding="utf-8-sig") as subtitle_file:
                content = subtitle_file.read(2_000_001)
        except (OSError, UnicodeError):
            raise HTTPException(status_code=502, detail="Unable to read downloaded subtitle file")
        if len(content) > 2_000_000:
            raise HTTPException(status_code=413, detail="Subtitle file is too large")

    cues = parse_vtt(content)
    return {
        **base,
        "available": bool(cues),
        "language": language,
        "source": "automatic" if is_auto else "manual",
        "subtitles": cues,
        **({"reason": "Subtitle file contained no usable timed cues"} if not cues else {})
    }


def _lrclib_lyrics(title, artist):
    """Fallback synced lyrics from LRCLIB (free, no key) when the
    YouTube video has no subtitle track (common for official MVs)."""
    m = re.search(r"[【\[](.+?)[】\]]", title or "")
    track = (m.group(1) if m else title or "").strip()
    track = re.split(r"\s+", track)[0] if track else ""
    artist_name = re.split(r"\s+", (artist or "").strip())[0]
    if not track:
        return []
    queries = [f"{artist_name} {track}".strip(), track]
    for q in queries:
        try:
            url = "https://lrclib.net/api/search?" + urllib.parse.urlencode({"q": q})
            req = urllib.request.Request(url, headers={"User-Agent": "xiaozhi-youtube-mcp"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                results = json.loads(resp.read().decode())
        except Exception as exc:
            print(f"lrclib lookup failed: {exc}", flush=True)
            return []
        for item in results or []:
            synced = item.get("syncedLyrics")
            if not synced:
                continue
            cues = []
            for line in synced.splitlines():
                mm = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)", line)
                if not mm or not mm.group(3).strip():
                    continue
                start_ms = int(mm.group(1)) * 60000 + int(float(mm.group(2)) * 1000)
                cues.append({"start_ms": start_ms, "duration_ms": 0,
                             "text": mm.group(3).strip()})
            if cues:
                for i in range(len(cues) - 1):
                    cues[i]["duration_ms"] = max(0, cues[i + 1]["start_ms"] - cues[i]["start_ms"])
                cues[-1]["duration_ms"] = 5000
                print(f"lrclib lyrics: {q} -> {len(cues)} cues", flush=True)
                return cues
    return []

_subtitle_cache_lock = threading.Lock()

@app.get("/youtube/subtitles/{video_id}", include_in_schema=False)
def subtitles_cached(video_id: str):
    valid_id(video_id)
    cache_file = os.path.join(MUSIC_CACHE_DIR, f"{video_id}_subs2.json")
    if os.path.exists(cache_file):
        try:
            with open(cache_file) as f:
                return json.load(f)
        except Exception:
            pass
    with _subtitle_cache_lock:
        if os.path.exists(cache_file):
            with open(cache_file) as f:
                return json.load(f)
        result = _subtitles_impl(video_id)
        if not result.get("available"):
            cues = _lrclib_lyrics(result.get("title", ""), result.get("artist", ""))
            if cues:
                result = {**result, "available": True, "source": "lrclib",
                          "subtitles": cues}
                result.pop("reason", None)
        try:
            os.makedirs(MUSIC_CACHE_DIR, exist_ok=True)
            with open(cache_file, "w") as f:
                json.dump(result, f)
        except Exception:
            pass
        return result

class Track(BaseModel):
    id: str
    title: str = ""
    url: str = ""

@app.post("/youtube/queue")
def queue_track(track: Track):
    valid_id(track.id)
    with lock:
        state["queue"].append(track.model_dump())
    return {"queued":track.model_dump(),"queue":state["queue"]}

@app.get("/youtube/status")
def status():
    with lock:
        return dict(state)

@app.post("/youtube/next")
def next_track():
    with lock:
        if state["queue"]:
            state["current"]=state["queue"].pop(0)
            state["paused"]=False
            return {"ok":True,"current":state["current"],"queue":state["queue"]}
        state["current"]=None
        state["paused"]=False
        return {"ok":True,"message":"Queue empty","current":None}

@app.post("/youtube/pause")
def pause():
    with lock:
        state["paused"]=True
    return {"ok":True,"paused":True,"note":"Control state only; ESP32 playback integration pending"}

@app.post("/youtube/resume")
def resume():
    with lock:
        state["paused"]=False
    return {"ok":True,"paused":False,"note":"Control state only; ESP32 playback integration pending"}

@app.get("/youtube/play")
def play(q: str):
    cached = _search_cache.get(q)
    if cached:
        x = cached
    else:
        out = run_ytdlp(["--flat-playlist", "--dump-json", f"ytsearch1:{q}"], timeout=60)
        lines = out.strip().splitlines()
        if not lines:
            raise HTTPException(status_code=404, detail="No result")
        x = json.loads(lines[0])
        _search_cache[q] = x
        try:
            os.makedirs(os.path.dirname(_SEARCH_CACHE_FILE), exist_ok=True)
            with open(_SEARCH_CACHE_FILE, "w") as _f:
                json.dump(_search_cache, _f)
        except Exception:
            pass
    vid = x.get("id")
    if vid:
        # Start downloading now; the device fetches /youtube/audio a
        # few seconds later and streams from the growing cache file.
        threading.Thread(target=_download_music, args=(vid,), daemon=True).start()
        threading.Thread(target=lambda: subtitles_cached(vid), daemon=True).start()
    return {
        "id": vid,
        "title": x.get("title"),
        "duration": x.get("duration"),
        "audio_url": f"http://192.168.8.188:8090/youtube/audio/{vid}",
        "subtitle_api": f"/youtube/subtitles/{vid}"
    }
# --- 新增：将 FastAPI 应用包装为 MCP 服务器 ---
mcp = FastApiMCP(app)
mcp.mount()  # 自动挂载 /sse 和 /messages/ 端点[reference:3]
