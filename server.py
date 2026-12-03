# server.py (MCP-enabled)
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
import subprocess, json, re, threading
from fastapi_mcp import FastApiMCP  # 新增导入

app = FastAPI(title="XiaoZhi YouTube Server", version="0.2.0")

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

@app.get("/")
def root():
    return {"service":"XiaoZhi YouTube Server", "version":"0.2.0", "mcp_sse":"/sse", "docs":"/docs"}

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
        "audio_url": f"http://192.168.8.188:8090/youtube/audio/{vid}"
    }
# --- 新增：将 FastAPI 应用包装为 MCP 服务器 ---
mcp = FastApiMCP(app)
mcp.mount()  # 自动挂载 /sse 和 /messages/ 端点[reference:3]
