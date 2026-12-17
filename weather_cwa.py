"""中央氣象署（CWA）開放資料查詢：RESTful API 擷取 + URL 檔案下載。

兩種官方取用方式都支援（https://opendata.cwa.gov.tw/devManual/instruction）：
* RESTful 資料擷取：GET /api/v1/rest/datastore/{dataid}
* URL 下載檔案：    GET /fileapi/v1/opendataapi/{dataid}?format=...

授權碼只從環境變數 CWA_API_KEY 讀取，並以 HTTP header `Authorization`
傳送（官方支援），不放進 URL，避免出現在 log / 錯誤訊息裡。
到 https://opendata.cwa.gov.tw 註冊會員後，於會員專區取得授權碼，
寫進 docker-compose 同目錄的 .env：  CWA_API_KEY=CWA-xxxx-...
不要把授權碼貼到聊天或 commit 進版控。

MCP 工具（供小智 LLM 呼叫）：
* weather_forecast(location)   今明 36 小時預報 F-C0032-001，附口語摘要
* weather_warnings(location)   天氣警特報 W-C0033-001
* weather_observation(station) 測站即時觀測 O-A0003-001
* weather_dataset(dataid, location_name) 任意 REST 資料集（原始 JSON，截斷保護）
* weather_download_file(dataid, format)  fileapi 下載到 /data/cache/cwa，
  支援 ETag / If-None-Match 快取（官方建議），回傳大小與 SHA-256

REST 結果以 TTL 快取（預設 30 分鐘）存 /data/cache/cwa，避免重複打 API；
下載檔案也存同一目錄（alarm-data volume），重建容器不消失。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

router = APIRouter(tags=["weather"])

CWA_BASE = "https://opendata.cwa.gov.tw"
def _load_api_key() -> str:
    key = os.environ.get("CWA_API_KEY", "").strip() or os.environ.get(
        "CWA_AUTHORIZATION", ""
    ).strip()
    if key:
        return key
    # Fallback so docker-cp deploys (no container recreate) can still
    # supply the key: put it in /data/cwa_api_key.txt on the volume.
    try:
        return Path(os.environ.get("CWA_API_KEY_FILE", "/data/cwa_api_key.txt")).read_text(
            encoding="utf-8"
        ).strip()
    except OSError:
        return ""


API_KEY = _load_api_key()
DEFAULT_LOCATION = os.environ.get("CWA_DEFAULT_LOCATION", "臺北市").strip() or "臺北市"
CACHE_DIR = Path(os.environ.get("CWA_CACHE_DIR", "/data/cache/cwa"))
CACHE_TTL = int(os.environ.get("CWA_CACHE_TTL_SECONDS", "1800"))
TIMEOUT = float(os.environ.get("CWA_TIMEOUT_SECONDS", "20"))

_DATAID_RE = re.compile(r"^[A-Z]-[A-Z]\d{4}-\d{3}$")  # e.g. F-C0032-001
_FORMAT_RE = re.compile(r"^[A-Za-z0-9]{2,8}$")
_lock = threading.Lock()


def _require_key() -> str:
    if not API_KEY:
        raise HTTPException(
            status_code=503,
            detail=(
                "尚未設定 CWA_API_KEY：請到 https://opendata.cwa.gov.tw "
                "註冊會員取得授權碼，寫入主機 ~/xiaozhi-youtube-mcp/.env "
                "（CWA_API_KEY=CWA-...）後重建 youtube-mcp 容器。"
            ),
        )
    return API_KEY


def normalize_location(name: str) -> str:
    """口語縣市名 -> CWA locationName（臺/台統一、補上縣市後綴）。"""
    name = (name or "").strip().replace("台", "臺")
    if not name:
        return DEFAULT_LOCATION
    if name.endswith(("市", "縣")):
        return name
    # 直轄市/省轄市以「市」、其餘以「縣」結尾；查無對照時原樣送出。
    cities = {"臺北", "新北", "桃園", "臺中", "臺南", "高雄", "基隆", "新竹", "嘉義"}
    counties = {
        "新竹", "苗栗", "彰化", "南投", "雲林", "嘉義", "屏東", "宜蘭",
        "花蓮", "臺東", "澎湖", "金門", "連江",
    }
    if name in cities and name not in counties:
        return name + "市"
    if name in counties and name not in cities:
        return name + "縣"
    return name  # 新竹/嘉義市縣同名，交由呼叫端講清楚


def _http_get(url: str, extra_headers: dict | None = None) -> tuple[int, dict, bytes]:
    headers = {
        "Authorization": _require_key(),
        "User-Agent": "xiaozhi-youtube-mcp",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp else b""
        if exc.code == 304:
            return 304, dict(exc.headers or {}), b""
        if exc.code in (401, 403):
            raise HTTPException(
                status_code=502,
                detail="CWA 授權失敗（401/403）：請確認 .env 的 CWA_API_KEY 是會員專區的授權碼。",
            ) from exc
        raise HTTPException(
            status_code=502,
            detail=f"CWA 回應 HTTP {exc.code}: {body[:200].decode('utf-8', 'replace')}",
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise HTTPException(status_code=502, detail=f"連不上 CWA 開放資料平臺：{exc}") from exc


# ---------------------------------------------------------------------------
# RESTful 資料擷取（datastore），含 TTL 磁碟快取
# ---------------------------------------------------------------------------

def fetch_dataset(dataid: str, params: dict | None = None, *, use_cache: bool = True) -> dict:
    if not _DATAID_RE.match(dataid):
        raise HTTPException(status_code=400, detail=f"資料編號格式不正確：{dataid}")
    query = {"format": "JSON"}
    query.update({k: v for k, v in (params or {}).items() if v not in (None, "")})
    cache_key = hashlib.sha256(
        (dataid + "?" + urllib.parse.urlencode(sorted(query.items()))).encode()
    ).hexdigest()[:24]
    cache_path = CACHE_DIR / f"rest_{dataid}_{cache_key}.json"
    if use_cache and cache_path.exists():
        age = time.time() - cache_path.stat().st_mtime
        if age < CACHE_TTL:
            try:
                return json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
    url = f"{CWA_BASE}/api/v1/rest/datastore/{dataid}?" + urllib.parse.urlencode(query)
    with _lock:  # 同一時刻只打一支，避免 LLM 連續呼叫重複請求
        if use_cache and cache_path.exists() and time.time() - cache_path.stat().st_mtime < CACHE_TTL:
            try:
                return json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        _, _, body = _http_get(url)
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="CWA 回傳非 JSON 內容。") from exc
    if isinstance(data, dict) and data.get("success") in (False, "false"):
        raise HTTPException(status_code=502, detail=f"CWA 查詢失敗：{str(data)[:200]}")
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass  # 快取寫失敗不影響查詢結果
    return data


def parse_forecast(data: dict) -> list[dict]:
    """F-C0032-001 -> [{location, periods:[{start,end,wx,pop,min_t,max_t,ci}]}]"""
    out = []
    for loc in data.get("records", {}).get("location", []) or []:
        elements = {e.get("elementName"): e.get("time", []) for e in loc.get("weatherElement", [])}
        periods = []
        for i, slot in enumerate(elements.get("Wx", [])):
            def param(name: str) -> str:
                times = elements.get(name, [])
                if i < len(times):
                    return str(times[i].get("parameter", {}).get("parameterName", ""))
                return ""
            periods.append({
                "start": slot.get("startTime", ""),
                "end": slot.get("endTime", ""),
                "wx": param("Wx"),
                "pop_percent": param("PoP"),
                "min_temp_c": param("MinT"),
                "max_temp_c": param("MaxT"),
                "comfort": param("CI"),
            })
        out.append({"location": loc.get("locationName", ""), "periods": periods})
    return out


def forecast_summary(parsed: list[dict]) -> str:
    """給 LLM 直接念的口語摘要（第一個時段為主）。"""
    if not parsed or not parsed[0]["periods"]:
        return ""
    loc = parsed[0]["location"]
    p = parsed[0]["periods"][0]
    parts = [f"{loc}{p['wx']}"]
    if p["min_temp_c"] and p["max_temp_c"]:
        parts.append(f"氣溫{p['min_temp_c']}到{p['max_temp_c']}度")
    if p["pop_percent"]:
        parts.append(f"降雨機率{p['pop_percent']}%")
    if p["comfort"]:
        parts.append(p["comfort"])
    return "，".join(parts) + "。"


@router.get("/weather/forecast", operation_id="weather_forecast")
def weather_forecast(location: str = Query("", description="縣市名，如 臺北市；空白用預設地點")):
    """查詢中央氣象署今明36小時天氣預報（F-C0032-001）：天氣現象、降雨機率、最低/最高溫、舒適度。使用者問天氣、明天天氣、會不會下雨時用這個。"""
    loc = normalize_location(location)
    data = fetch_dataset("F-C0032-001", {"locationName": loc})
    parsed = parse_forecast(data)
    if not parsed:
        raise HTTPException(status_code=404, detail=f"CWA 查無「{loc}」的預報，請確認縣市名稱。")
    return {
        "source": "中央氣象署 F-C0032-001",
        "location": loc,
        "summary": forecast_summary(parsed),
        "forecast": parsed,
    }


@router.get("/weather/warnings", operation_id="weather_warnings")
def weather_warnings(location: str = Query("", description="縣市名；空白用預設地點")):
    """查詢中央氣象署天氣警特報（W-C0033-001）：豪雨、強風、低溫等特報。"""
    loc = normalize_location(location)
    data = fetch_dataset("W-C0033-001", {"locationName": loc})
    records = data.get("records", {})
    return {"source": "中央氣象署 W-C0033-001", "location": loc, "records": records}


@router.get("/weather/observation", operation_id="weather_observation")
def weather_observation(station: str = Query("", description="測站名，如 臺北；空白用預設地點測站")):
    """查詢中央氣象署測站即時觀測（O-A0003-001）：目前氣溫、濕度、風速、降雨等。"""
    name = (station or DEFAULT_LOCATION).strip().replace("台", "臺")
    data = fetch_dataset("O-A0003-001", {"StationName": name})
    stations = data.get("records", {}).get("Station", []) or []
    if not stations and name.endswith(("市", "縣")):  # 臺北市 -> 臺北測站
        data = fetch_dataset("O-A0003-001", {"StationName": name[:-1]})
        stations = data.get("records", {}).get("Station", []) or []
    if not stations:
        raise HTTPException(status_code=404, detail=f"CWA 查無測站「{name}」。")
    return {"source": "中央氣象署 O-A0003-001", "stations": stations[:5]}


@router.get("/weather/dataset/{dataid}", operation_id="weather_dataset")
def weather_dataset(
    dataid: str,
    location_name: str = Query("", description="locationName 參數（資料集支援時）"),
):
    """以 RESTful API 擷取任意中央氣象署資料集（dataid 如 F-C0032-001），回傳原始 JSON。"""
    params = {"locationName": normalize_location(location_name)} if location_name else {}
    data = fetch_dataset(dataid.upper(), params)
    text = json.dumps(data, ensure_ascii=False)
    if len(text) > 200_000:  # 避免整包塞爆 LLM context
        return {"dataid": dataid.upper(), "truncated": True,
                "note": "資料過大已截斷，請加 location_name 縮小範圍，或用 weather_download_file 下載檔案。",
                "preview": text[:200_000]}
    return {"dataid": dataid.upper(), "data": data}


# ---------------------------------------------------------------------------
# URL 下載檔案（fileapi），ETag 快取
# ---------------------------------------------------------------------------

def download_file(dataid: str, fmt: str = "JSON", download_type: str = "") -> dict:
    dataid = dataid.upper()
    fmt = fmt.upper()
    if not _DATAID_RE.match(dataid):
        raise HTTPException(status_code=400, detail=f"資料編號格式不正確：{dataid}")
    if not _FORMAT_RE.match(fmt):
        raise HTTPException(status_code=400, detail=f"格式不正確：{fmt}")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / f"{dataid}.{fmt.lower()}"
    meta_path = CACHE_DIR / f"{dataid}.{fmt.lower()}.meta.json"
    meta = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
    query = {"format": fmt}
    if download_type:
        query["downloadType"] = download_type
    url = f"{CWA_BASE}/fileapi/v1/opendataapi/{dataid}?" + urllib.parse.urlencode(query)
    headers = {}
    if meta.get("etag") and path.exists():
        headers["If-None-Match"] = meta["etag"]  # 官方快取機制：未更新回 304
    status, resp_headers, body = _http_get(url, headers)
    if status == 304 and path.exists():
        body = path.read_bytes()
        cached = True
    else:
        if not body:
            raise HTTPException(status_code=502, detail="CWA 檔案下載回傳空內容。")
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(body)
        tmp.replace(path)
        meta = {"etag": resp_headers.get("ETag", ""), "downloaded_at": int(time.time())}
        try:
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
        except OSError:
            pass
        cached = False
    return {
        "dataid": dataid,
        "format": fmt,
        "cached": cached,
        "bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "saved_to": str(path),
        "download_url": f"/weather/files/{path.name}",
    }


@router.get("/weather/file/{dataid}", operation_id="weather_download_file")
def weather_download_file(
    dataid: str,
    format: str = Query("JSON", description="檔案格式，如 JSON、XML、ZIP、KMZ（依資料集支援）"),
    download_type: str = Query("", description="downloadType，如 WEB；多數資料集不需填"),
):
    """透過 URL 下載中央氣象署資料檔案（fileapi）並存到伺服器快取，回傳大小與 SHA-256。"""
    return download_file(dataid, format, download_type)


@router.get("/weather/files/{filename}", include_in_schema=False)
def weather_saved_file(filename: str):
    """取回先前 weather_download_file 下載的檔案。"""
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="檔名不正確。")
    path = CACHE_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="檔案不存在，請先呼叫 weather_download_file。")
    return FileResponse(path)


def cwa_weather_sentence(location: str = "") -> str:
    """鬧鐘語音用的一句話天氣；無金鑰/失敗回空字串（呼叫端 fallback）。"""
    if not API_KEY:
        return ""
    try:
        loc = normalize_location(location)
        data = fetch_dataset("F-C0032-001", {"locationName": loc})
        return forecast_summary(parse_forecast(data))
    except Exception:
        return ""
