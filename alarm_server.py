"""Server-side alarm scheduling + TTS for the XiaoZhi device.

How this fits together (read before changing):

* The ESP32 device is the authoritative scheduler and the offline
  fallback. It stores alarms in NVS and rings locally with an embedded
  sound even with no network.
* This server adds dynamic spoken content. ``alarm_create`` registers the
  alarm here and returns an ``audio_url`` plus a ``device_alarm`` payload.
  The model must then call the device tool ``self.alarm.create`` with that
  payload, so at trigger time the device fetches fresh TTS through its
  independent notify channel -- never through the wake-word/ASR/LLM path.
* A scheduler thread pre-generates the TTS audio shortly before each
  trigger (so the device's 5-second HTTP timeout is not spent waiting for
  synthesis) and, if ``ALARM_NOTIFY_WEBHOOK_URL`` is configured, also
  pushes a ``{"type": "notify", ...}`` payload to a self-hosted XiaoZhi
  server. The device suppresses its local ring when that payload carries
  the matching ``alarm_id`` (link it via ``alarm_link_device``).
* Audio is Ogg Opus, mono, 16 kHz: the only format the device notify
  player accepts. edge-tts produces MP3, ffmpeg transcodes.
* All times are Asia/Taipei regardless of the host/container timezone.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

TZ = ZoneInfo("Asia/Taipei")
DATA_FILE = Path(os.environ.get("ALARM_DATA_FILE", "/data/alarms.json"))
CACHE_DIR = Path(os.environ.get("ALARM_CACHE_DIR", "/data/cache"))
PUBLIC_BASE_URL = os.environ.get(
    "ALARM_PUBLIC_BASE_URL", "http://192.168.8.188:8090"
).rstrip("/")
TTS_VOICE = os.environ.get("ALARM_TTS_VOICE", "zh-TW-HsiaoChenNeural")
NOTIFY_WEBHOOK_URL = os.environ.get("ALARM_NOTIFY_WEBHOOK_URL", "").strip()
NOTIFY_WEBHOOK_TOKEN = os.environ.get("ALARM_NOTIFY_WEBHOOK_TOKEN", "").strip()
WEATHER_LAT = os.environ.get("ALARM_WEATHER_LAT", "25.0330")  # Taipei
WEATHER_LON = os.environ.get("ALARM_WEATHER_LON", "121.5654")
WEATHER_PLACE = os.environ.get("ALARM_WEATHER_PLACE", "台北")

# Repeat-mask bits follow Python's weekday() shifted to Sunday=0 to match
# the device firmware (struct tm::tm_wday).
MASK_WEEKDAYS = 0b0111110
MASK_WEEKEND = 0b1000001
MASK_DAILY = 0b1111111
DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]

router = APIRouter(prefix="/alarm", tags=["alarm"])
_lock = threading.Lock()
_tts_lock = threading.Lock()
_scheduler_started = False


# --------------------------------------------------------------------------
# Schedule helpers (mirror main/alarm/alarm_schedule.h)
# --------------------------------------------------------------------------

def parse_repeat_days(text: str) -> int:
    text = (text or "").strip()
    if not text:
        return 0
    tokens = [t.strip() for t in re.split(r"[,;/|、，；\s]+", text) if t.strip()]
    mask = 0
    day_tokens = {
        "sun": 0, "sunday": 0, "星期日": 0, "星期天": 0, "週日": 0, "周日": 0,
        "mon": 1, "monday": 1, "星期一": 1, "週一": 1, "周一": 1,
        "tue": 2, "tues": 2, "tuesday": 2, "星期二": 2, "週二": 2, "周二": 2,
        "wed": 3, "wednesday": 3, "星期三": 3, "週三": 3, "周三": 3,
        "thu": 4, "thur": 4, "thurs": 4, "thursday": 4, "星期四": 4, "週四": 4, "周四": 4,
        "fri": 5, "friday": 5, "星期五": 5, "週五": 5, "周五": 5,
        "sat": 6, "saturday": 6, "星期六": 6, "週六": 6, "周六": 6,
    }
    for token in tokens:
        lower = token.lower()
        if lower in ("once", "one-shot", "oneshot") or token in ("單次", "一次", "不重複"):
            continue
        if lower in ("daily", "everyday", "every_day", "every-day") or token in ("每天", "每日"):
            mask |= MASK_DAILY
        elif lower in ("weekdays", "weekday") or token in ("平日", "工作日"):
            mask |= MASK_WEEKDAYS
        elif lower == "weekend" or token in ("週末", "周末"):
            mask |= MASK_WEEKEND
        elif lower in day_tokens:
            mask |= 1 << day_tokens[lower]
        elif token in day_tokens:
            mask |= 1 << day_tokens[token]
        else:
            raise HTTPException(
                status_code=400,
                detail=f"invalid repeat_days token: {token!r}; "
                       "use once/daily/weekdays/weekend or Mon,Tue,...",
            )
    return mask


def repeat_days_to_string(mask: int) -> str:
    if mask == 0:
        return "once"
    if mask == MASK_DAILY:
        return "daily"
    if mask == MASK_WEEKDAYS:
        return "weekdays"
    if mask == MASK_WEEKEND:
        return "weekend"
    return ",".join(DAY_NAMES[d] for d in range(7) if mask & (1 << d))


def next_trigger(hour: int, minute: int, mask: int, after: datetime) -> datetime:
    """First hour:minute strictly after `after` (Asia/Taipei)."""
    base = after.astimezone(TZ)
    for offset in range(9):
        candidate = (base + timedelta(days=offset)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if candidate <= base:
            continue
        # Python weekday(): Mon=0..Sun=6 -> device mask Sun=0..Sat=6.
        wday = (candidate.weekday() + 1) % 7
        if mask and not (mask & (1 << wday)):
            continue
        return candidate
    raise RuntimeError("no next trigger found")  # pragma: no cover


def _fmt(epoch: float | None) -> str | None:
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, TZ).strftime("%Y-%m-%d %H:%M")


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def _load() -> dict:
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("alarms"), list):
            data.setdefault("next_id", 1)
            return data
    except (OSError, ValueError):
        pass
    return {"next_id": 1, "alarms": []}


def _save(data: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DATA_FILE)


def _public(alarm: dict) -> dict:
    return {
        "id": alarm["id"],
        "time": f"{alarm['hour']:02d}:{alarm['minute']:02d}",
        "name": alarm.get("name", ""),
        "message": alarm.get("message", ""),
        "repeat_days": repeat_days_to_string(alarm.get("repeat_mask", 0)),
        "enabled": alarm.get("enabled", True),
        "include_weather": alarm.get("include_weather", False),
        "device_alarm_id": alarm.get("device_alarm_id"),
        "audio_url": f"{PUBLIC_BASE_URL}/alarm/audio/{alarm['id']}.ogg",
        "next_trigger_local": _fmt(alarm.get("next_trigger_epoch")),
        "next_trigger_epoch": alarm.get("next_trigger_epoch"),
        "last_fired_local": _fmt(alarm.get("last_fired_epoch")),
        "fired_count": alarm.get("fired_count", 0),
        "last_error": alarm.get("last_error", ""),
        "timezone": "Asia/Taipei",
    }


# --------------------------------------------------------------------------
# TTS (edge-tts MP3 -> ffmpeg Ogg Opus mono 16 kHz)
# --------------------------------------------------------------------------

_WEATHER_CODES = {
    0: "晴天", 1: "大致晴朗", 2: "多雲", 3: "陰天", 45: "有霧", 48: "有霧",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 61: "下雨", 63: "下雨",
    65: "大雨", 71: "下雪", 73: "下雪", 75: "大雪", 80: "陣雨",
    81: "陣雨", 82: "強陣雨", 95: "雷雨", 96: "雷雨", 99: "雷雨",
}


def weather_sentence() -> str:
    """Best-effort weather sentence: CWA forecast first (needs
    CWA_API_KEY), Open-Meteo current conditions as fallback."""
    try:
        from weather_cwa import cwa_weather_sentence
        sentence = cwa_weather_sentence(WEATHER_PLACE)
        if sentence:
            return sentence
    except Exception:
        pass
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={WEATHER_LAT}&longitude={WEATHER_LON}"
        "&current=temperature_2m,weather_code&timezone=Asia%2FTaipei"
    )
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            current = json.loads(resp.read().decode("utf-8"))["current"]
        temp = round(float(current["temperature_2m"]))
        desc = _WEATHER_CODES.get(int(current["weather_code"]), "")
        return f"{WEATHER_PLACE}目前氣溫{temp}度" + (f"，{desc}" if desc else "") + "。"
    except Exception:
        return ""


def reminder_text(alarm: dict, *, with_weather: bool = True) -> str:
    now = datetime.now(TZ)
    parts = [f"鬧鐘提醒，現在是{now.hour}點{now.minute:02d}分。"]
    if alarm.get("name"):
        parts.append(alarm["name"] + "。")
    if alarm.get("message"):
        parts.append(alarm["message"].rstrip("。") + "。")
    if with_weather and alarm.get("include_weather"):
        sentence = weather_sentence()
        if sentence:
            parts.append(sentence)
    return "".join(parts)


def synthesize_ogg(text: str, voice: str = TTS_VOICE) -> Path:
    """Return a cached Ogg Opus file for `text`, generating it if needed."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{voice}\n{text}".encode("utf-8")).hexdigest()[:24]
    ogg_path = CACHE_DIR / f"tts_{digest}.ogg"
    if ogg_path.exists() and ogg_path.stat().st_size > 0:
        return ogg_path
    with _tts_lock:
        # Scheduler pre-warm and a device fetch can race for the same text.
        if ogg_path.exists() and ogg_path.stat().st_size > 0:
            return ogg_path
        return _synthesize_ogg_locked(text, voice, digest, ogg_path)


def _synthesize_ogg_locked(text: str, voice: str, digest: str, ogg_path: Path) -> Path:
    import edge_tts  # imported lazily so the API still loads without it

    mp3_path = CACHE_DIR / f"tts_{digest}.mp3"
    tmp_ogg = CACHE_DIR / f"tts_{digest}.tmp.ogg"
    try:
        asyncio.run(edge_tts.Communicate(text, voice).save(str(mp3_path)))
        # Device notify player: Ogg Opus, mono only. 16 kHz / 24 kbps is
        # plenty for speech and keeps the stream small.
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(mp3_path), "-vn", "-ac", "1", "-ar", "16000",
             "-c:a", "libopus", "-b:a", "24k", "-application", "voip",
             str(tmp_ogg)],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0 or not tmp_ogg.exists():
            raise RuntimeError(f"ffmpeg failed: {(proc.stderr or '')[-500:]}")
        tmp_ogg.replace(ogg_path)
    finally:
        mp3_path.unlink(missing_ok=True)
        tmp_ogg.unlink(missing_ok=True)
    return ogg_path


# --------------------------------------------------------------------------
# Scheduler thread: pre-warm TTS, optional notify webhook push
# --------------------------------------------------------------------------

def _push_notify(alarm: dict, text: str) -> None:
    if not NOTIFY_WEBHOOK_URL:
        return
    payload: dict = {
        "type": "notify",
        "audio_url": f"{PUBLIC_BASE_URL}/alarm/audio/{alarm['id']}.ogg",
        "subtitles": [{"start_ms": 0, "text": text}],
    }
    # Only claim a device alarm_id when it was explicitly linked; guessing
    # could suppress an unrelated alarm on the device.
    if alarm.get("device_alarm_id"):
        payload["alarm_id"] = alarm["device_alarm_id"]
    request = urllib.request.Request(
        NOTIFY_WEBHOOK_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if NOTIFY_WEBHOOK_TOKEN:
        request.add_header("Authorization", f"Bearer {NOTIFY_WEBHOOK_TOKEN}")
    with urllib.request.urlopen(request, timeout=5) as resp:
        resp.read()


def _scheduler_loop() -> None:
    prewarmed: dict[int, float] = {}
    while True:
        try:
            now = datetime.now(TZ)
            now_epoch = now.timestamp()
            due: list[dict] = []
            with _lock:
                data = _load()
                changed = False
                for alarm in data["alarms"]:
                    if not alarm.get("enabled", True):
                        continue
                    nxt = alarm.get("next_trigger_epoch")
                    if not nxt:
                        alarm["next_trigger_epoch"] = next_trigger(
                            alarm["hour"], alarm["minute"],
                            alarm.get("repeat_mask", 0), now,
                        ).timestamp()
                        changed = True
                        continue
                    # Pre-generate TTS ~90 s ahead so the device fetch at
                    # trigger time is served from cache immediately.
                    if 0 < nxt - now_epoch <= 90 and prewarmed.get(alarm["id"]) != nxt:
                        prewarmed[alarm["id"]] = nxt
                        due.append({**alarm, "_prewarm_only": True})
                    elif nxt <= now_epoch:
                        if now_epoch - nxt > 600:
                            # Server was down; skip the stale occurrence
                            # instead of announcing it late. The device
                            # fallback has its own grace window.
                            alarm["last_error"] = "missed while server was down; skipped"
                        else:
                            alarm["last_fired_epoch"] = nxt
                            alarm["fired_count"] = alarm.get("fired_count", 0) + 1
                            alarm["last_error"] = ""
                            due.append(dict(alarm))
                        if alarm.get("repeat_mask", 0):
                            alarm["next_trigger_epoch"] = next_trigger(
                                alarm["hour"], alarm["minute"],
                                alarm["repeat_mask"],
                                datetime.fromtimestamp(nxt, TZ),
                            ).timestamp()
                        else:
                            alarm["enabled"] = False
                            alarm["next_trigger_epoch"] = None
                        changed = True
                if changed:
                    _save(data)

            for alarm in due:
                try:
                    text = reminder_text(alarm)
                    synthesize_ogg(text)
                    if not alarm.get("_prewarm_only"):
                        _push_notify(alarm, text)
                except Exception as exc:  # keep the scheduler alive
                    with _lock:
                        data = _load()
                        for stored in data["alarms"]:
                            if stored["id"] == alarm["id"]:
                                stored["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
                        _save(data)
        except Exception:
            pass
        time.sleep(1)


def start_alarm_scheduler() -> None:
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True
    threading.Thread(target=_scheduler_loop, name="alarm-scheduler",
                     daemon=True).start()


# --------------------------------------------------------------------------
# API / MCP tools
# --------------------------------------------------------------------------

class AlarmCreate(BaseModel):
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)
    name: str = ""
    message: str = ""
    repeat_days: str = ""
    include_weather: bool = False
    ring_repeat_count: int = Field(default=12, ge=1, le=60)
    ring_interval_seconds: int = Field(default=8, ge=1, le=60)
    snooze_minutes: int = Field(default=5, ge=1, le=120)


class AlarmDelete(BaseModel):
    id: int = 0
    keyword: str = ""
    delete_all: bool = False


class AlarmControl(BaseModel):
    action: str  # enable | disable
    id: int


class AlarmLinkDevice(BaseModel):
    server_id: int
    device_alarm_id: int


@router.post("/create", operation_id="alarm_create",
             summary="Create a server-scheduled alarm with spoken TTS reminder")
def alarm_create(body: AlarmCreate):
    """Register an alarm on the server (Asia/Taipei).

    IMPORTANT two-step flow: after this call, you MUST call the device
    tool ``self.alarm.create`` with the returned ``device_alarm`` fields,
    then call ``alarm_link_device`` with the device alarm id it returns.
    The device copy is what rings locally if the network is down; the
    audio_url in it makes the device speak this reminder via TTS.
    """
    mask = parse_repeat_days(body.repeat_days)
    if len(body.name) > 64 or len(body.message) > 200:
        raise HTTPException(status_code=400, detail="name/message too long")
    now = datetime.now(TZ)
    with _lock:
        data = _load()
        for existing in data["alarms"]:
            if (existing.get("enabled", True)
                    and existing["hour"] == body.hour
                    and existing["minute"] == body.minute
                    and existing.get("repeat_mask", 0) == mask
                    and existing.get("name", "") == body.name
                    and existing.get("message", "") == body.message):
                raise HTTPException(
                    status_code=409,
                    detail=f"identical alarm already exists with id {existing['id']}",
                )
        alarm = {
            "id": data["next_id"],
            "hour": body.hour,
            "minute": body.minute,
            "name": body.name,
            "message": body.message,
            "repeat_mask": mask,
            "include_weather": body.include_weather,
            "enabled": True,
            "device_alarm_id": None,
            "next_trigger_epoch": next_trigger(
                body.hour, body.minute, mask, now).timestamp(),
            "last_fired_epoch": None,
            "fired_count": 0,
            "last_error": "",
            "created_at": now.isoformat(),
        }
        data["next_id"] += 1
        data["alarms"].append(alarm)
        _save(data)

    public = _public(alarm)
    return {
        "ok": True,
        "server_alarm": public,
        "device_alarm": {
            "hour": body.hour,
            "minute": body.minute,
            "name": body.name,
            "message": body.message,
            "repeat_days": repeat_days_to_string(mask),
            "ring_repeat_count": body.ring_repeat_count,
            "ring_interval_seconds": body.ring_interval_seconds,
            "snooze_minutes": body.snooze_minutes,
            "audio_url": public["audio_url"],
        },
        "next_step": (
            "Call self.alarm.create with the device_alarm fields, then call "
            "alarm_link_device with server_id and the device alarm id."
        ),
    }


@router.get("/list", operation_id="alarm_list",
            summary="List server-scheduled alarms")
def alarm_list():
    with _lock:
        data = _load()
    return {
        "timezone": "Asia/Taipei",
        "current_local": datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
        "alarms": [_public(a) for a in data["alarms"]],
    }


@router.post("/delete", operation_id="alarm_delete",
             summary="Delete a server alarm by id or keyword")
def alarm_delete(body: AlarmDelete):
    """Delete by id, or by keyword in name/message. Several keyword
    matches delete nothing unless delete_all=true. Also delete the device
    copy with self.alarm.delete so it does not keep ringing locally."""
    with _lock:
        data = _load()
        if body.id:
            matches = [a for a in data["alarms"] if a["id"] == body.id]
        elif body.keyword:
            kw = body.keyword.lower()
            matches = [a for a in data["alarms"]
                       if kw in a.get("name", "").lower()
                       or kw in a.get("message", "").lower()]
        else:
            raise HTTPException(status_code=400, detail="provide id or keyword")
        if not matches:
            raise HTTPException(status_code=404, detail="no matching alarm")
        if len(matches) > 1 and not body.delete_all:
            ids = " ".join(str(a["id"]) for a in matches)
            raise HTTPException(
                status_code=409,
                detail=f"keyword matches multiple alarms (ids: {ids}); "
                       "delete by id or set delete_all=true",
            )
        deleted = [a["id"] for a in matches]
        data["alarms"] = [a for a in data["alarms"] if a["id"] not in deleted]
        _save(data)
    return {"ok": True, "deleted_ids": deleted,
            "next_step": "Also delete the device copy via self.alarm.delete."}


@router.post("/control", operation_id="alarm_control",
             summary="Enable or disable a server alarm")
def alarm_control(body: AlarmControl):
    """action is enable or disable. To stop/snooze a ringing device use
    the device tool self.alarm.control instead."""
    if body.action not in ("enable", "disable"):
        raise HTTPException(status_code=400, detail="action must be enable or disable")
    with _lock:
        data = _load()
        for alarm in data["alarms"]:
            if alarm["id"] == body.id:
                alarm["enabled"] = body.action == "enable"
                alarm["next_trigger_epoch"] = (
                    next_trigger(alarm["hour"], alarm["minute"],
                                 alarm.get("repeat_mask", 0),
                                 datetime.now(TZ)).timestamp()
                    if alarm["enabled"] else None
                )
                _save(data)
                return {"ok": True, "server_alarm": _public(alarm)}
    raise HTTPException(status_code=404, detail=f"no alarm with id {body.id}")


@router.post("/link-device", operation_id="alarm_link_device",
             summary="Link a server alarm to its device alarm id")
def alarm_link_device(body: AlarmLinkDevice):
    with _lock:
        data = _load()
        for alarm in data["alarms"]:
            if alarm["id"] == body.server_id:
                alarm["device_alarm_id"] = body.device_alarm_id
                _save(data)
                return {"ok": True, "server_alarm": _public(alarm)}
    raise HTTPException(status_code=404,
                        detail=f"no server alarm with id {body.server_id}")


@router.get("/audio/{alarm_id}.ogg", include_in_schema=False)
def alarm_audio(alarm_id: int):
    """Ogg Opus reminder audio fetched by the device at trigger time."""
    with _lock:
        data = _load()
    alarm = next((a for a in data["alarms"] if a["id"] == alarm_id), None)
    if alarm is None:
        raise HTTPException(status_code=404, detail="alarm not found")
    try:
        path = synthesize_ogg(reminder_text(alarm))
    except Exception as exc:
        # Device treats a failed fetch as its cue to ring locally.
        raise HTTPException(status_code=502, detail=f"TTS failed: {exc}") from exc
    return FileResponse(path, media_type="audio/ogg",
                        headers={"Cache-Control": "no-cache"})


@router.get("/tts.ogg", include_in_schema=False)
def alarm_tts(text: str):
    """Ad-hoc Ogg Opus TTS, e.g. as a device alarm audio_url."""
    text = text.strip()
    if not text or len(text) > 200:
        raise HTTPException(status_code=400, detail="text must be 1-200 characters")
    try:
        path = synthesize_ogg(text)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"TTS failed: {exc}") from exc
    return FileResponse(path, media_type="audio/ogg",
                        headers={"Cache-Control": "no-cache"})
