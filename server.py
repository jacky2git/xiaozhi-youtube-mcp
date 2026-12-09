# server.py (MCP-enabled)
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
import subprocess, json, re, threading, tempfile, os, glob, html
from fastapi_mcp import FastApiMCP  # 新增导入

app = FastAPI(title="XiaoZhi YouTube Server", version="0.3.0")

# --- 原有代码（保持不变）---
state = {"current": None, "queue": [], "paused": False}
lock = threading.Lock()

def run_ytdlp(args):
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist", "--js-runtimes", "deno"] + args
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if p.returncode:
        raise HTTPException(status_code=502, detail=(p.stderr or p.stdout or "yt-dlp error")[-1500:])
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
    return {"service":"XiaoZhi YouTube Server", "version":"0.3.0", "mcp_sse":"/sse", "docs":"/docs"}

@app.get("/health")
def health():
    return {"ok": True}

@app.get("/youtube/search")
def search(q: str, limit: int = 5):
    limit=max(1,min(limit,10))
    out=run_ytdlp(["--dump-json", f"ytsearch{limit}:{q}"])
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

@app.get("/youtube/audio/{video_id}")
def audio(video_id: str):
    valid_id(video_id)
    source=run_ytdlp(["-f","bestaudio/best","-g",f"https://www.youtube.com/watch?v={video_id}"]).strip().splitlines()[0]
    proc=subprocess.Popen(["ffmpeg","-hide_banner","-loglevel","error","-i",source,
        "-vn","-ac","2","-ar","44100","-f","mp3","-b:a","192k","pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    def chunks():
        try:
            while True:
                chunk=proc.stdout.read(8192)
                if not chunk: break
                yield chunk
        finally:
            try: proc.terminate()
            except Exception: pass
    return StreamingResponse(chunks(),media_type="audio/mpeg",
        headers={"Cache-Control":"no-cache","Content-Disposition":f'inline; filename="{video_id}.mp3"'})


@app.get("/youtube/subtitles/{video_id}")
def subtitles(video_id: str):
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
    out = run_ytdlp(["--dump-json", f"ytsearch1:{q}"])
    lines = out.strip().splitlines()
    if not lines:
        raise HTTPException(status_code=404, detail="No result")
    x = json.loads(lines[0])
    vid = x.get("id")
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
