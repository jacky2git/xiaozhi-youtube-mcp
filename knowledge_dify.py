"""Dify 知識庫（Dataset）檢索，供小智 LLM 透過 MCP 工具查詢。

官方 API（https://docs.dify.ai/en/api-reference/knowledge-bases/
retrieve-chunks-from-a-knowledge-base-test-retrieval）：
* POST {DIFY_API_BASE_URL}/datasets/{dataset_id}/retrieve
* Header: Authorization: Bearer <知識庫 API Key>
* Body: {"query": "...", "retrieval_model": {"top_k": 5, ...}}
* 回應: {"query": {...}, "records": [{"segment": {...}, "score": ...}]}

設定（環境變數）：
* DIFY_API_KEY      知識庫 API Key（必填；在 Dify 知識庫頁面
                    「API 存取」取得，不要貼到聊天或 commit）
* DIFY_DATASET_ID   知識庫 ID（預設為用戶提供的 dataset）
* DIFY_API_BASE_URL 預設 https://api.dify.ai/v1（自架 Dify 改自己的位址）

沒有 DIFY_API_KEY 時工具回 503 並說明設定方式，不影響其他功能。
授權碼只從環境變數（或 volume 檔案 /data/dify_api_key.txt）讀取，
錯誤訊息與 log 都不含授權碼。

MCP 工具：
* knowledge_search(query, top_k)  檢索知識庫，回傳相關段落與來源文件
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["knowledge"])

DEFAULT_DATASET_IDS = [
    "55281508-236a-47d6-befa-ce04ff4f7554",  # 康軒版國語第三冊（二上）
    "71a2bd22-1a3a-48b9-8ecb-b835e19da17b",  # 南一版三年級（用戶 2026-12-20 提供）
]
DEFAULT_BASE_URL = "https://api.dify.ai/v1"
# Dify 官方限制 query 最長 250 字元。
MAX_QUERY_LEN = 250
# 回給 LLM 的單段內容上限，避免一次塞爆上下文。
MAX_SEGMENT_LEN = 2000


def _load_api_key() -> str:
    key = os.environ.get("DIFY_API_KEY", "").strip()
    if key:
        return key
    # Fallback so docker-cp deploys (no container recreate) can still
    # supply the key: put it in /data/dify_api_key.txt on the volume.
    try:
        return Path(
            os.environ.get("DIFY_API_KEY_FILE", "/data/dify_api_key.txt")
        ).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _dataset_ids() -> list[str]:
    # 新增知識庫不用改程式，二選一：
    # 1) compose environment 加 DIFY_DATASET_IDS=id1,id2,id3（逗號分隔，
    #    以此清單為準），重建容器後生效。
    # 2) 把 ID 一行一個（或逗號分隔）寫進 volume 的
    #    /data/dify_dataset_ids.txt，docker restart 後生效，不用重建。
    raw = os.environ.get("DIFY_DATASET_IDS", "").strip()
    if not raw:
        try:
            raw = Path(
                os.environ.get("DIFY_DATASET_IDS_FILE", "/data/dify_dataset_ids.txt")
            ).read_text(encoding="utf-8").strip()
        except OSError:
            raw = ""
    if raw:
        return [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
    single = os.environ.get("DIFY_DATASET_ID", "").strip()
    if single:
        ids = [single]
        for d in DEFAULT_DATASET_IDS:
            if d not in ids:
                ids.append(d)
        return ids
    return list(DEFAULT_DATASET_IDS)


def _base_url() -> str:
    return (os.environ.get("DIFY_API_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")


def _retrieve(query: str, top_k: int, dataset_id: str) -> dict:
    key = _load_api_key()
    if not key:
        raise HTTPException(
            status_code=503,
            detail=(
                "DIFY_API_KEY 未設定。請在 Dify 知識庫頁面的「API 存取」"
                "取得知識庫 API Key，寫進 docker-compose.yml 的 "
                "youtube-mcp service environment: DIFY_API_KEY，"
                "或寫入容器 volume 的 /data/dify_api_key.txt。"
            ),
        )
    url = f"{_base_url()}/datasets/{dataset_id}/retrieve"
    payload = json.dumps(
        {
            "query": query[:MAX_QUERY_LEN],
            "retrieval_model": {
                "search_method": "hybrid_search",
                "reranking_enable": False,
                "top_k": top_k,
                "score_threshold_enabled": False,
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 不把回應原文或授權碼帶進錯誤訊息。
        if exc.code in (401, 403):
            raise HTTPException(
                status_code=502,
                detail="Dify 拒絕授權（401/403），請確認 DIFY_API_KEY 是知識庫 API Key 且未過期。",
            ) from exc
        if exc.code == 404:
            raise HTTPException(
                status_code=502,
                detail="Dify 找不到此知識庫（404），請確認 DIFY_DATASET_ID 與 API Key 所屬工作區一致。",
            ) from exc
        raise HTTPException(
            status_code=502, detail=f"Dify API 回應錯誤 HTTP {exc.code}。"
        ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=502, detail=f"連不上 Dify API：{exc.__class__.__name__}。"
        ) from exc


def _parse_records(data: dict) -> list[dict]:
    results = []
    for record in data.get("records") or []:
        segment = record.get("segment") or {}
        content = (segment.get("content") or record.get("content") or "").strip()
        if not content:
            continue
        document = segment.get("document") or {}
        results.append(
            {
                "content": _zhuyin_to_spoken(content[:MAX_SEGMENT_LEN]),
                "document": document.get("name") or record.get("title") or "",
                "score": record.get("score"),
            }
        )
    return results


# 查詢詞 -> 文件名關鍵字對照：Dify 回傳 score 常為 0.0 無法跨庫排序，
# 用版本/冊別關鍵字把對應文件排前面（南一版三上第五冊 vs 康軒第三冊）。
_DOC_HINTS = [
    (("南一", "三上", "第五冊", "三年級", "3年級", "三年", "3年"), ("南一", "三上", "第五冊")),
    (("康軒", "二上", "第三冊", "二年級", "2年級", "二年", "2年"), ("第三冊", "康軒")),
]


def _doc_boost(query: str, doc_name: str) -> int:
    boost = 0
    for query_words, doc_words in _DOC_HINTS:
        if any(w in query for w in query_words) and any(w in doc_name for w in doc_words):
            boost += 10
    return boost


# 注音符號轉可朗讀漢字：小智 TTS 唸不出 ㄅㄆㄇㄈ 等符號，
# 回傳給 LLM 的文字先轉成同音漢字（ㄅ→玻、ㄆ→坡…），聲調符號
# 轉「二聲/三聲/四聲/輕聲」，拼音串逐字轉（ㄑㄧㄝˊ→欺、衣、耶、二聲）。
_ZHUYIN_SPOKEN = {
    "ㄅ": "玻", "ㄆ": "坡", "ㄇ": "摸", "ㄈ": "佛", "ㄉ": "得", "ㄊ": "特",
    "ㄋ": "訥", "ㄌ": "勒", "ㄍ": "哥", "ㄎ": "科", "ㄏ": "喝", "ㄐ": "基",
    "ㄑ": "欺", "ㄒ": "西", "ㄓ": "知", "ㄔ": "吃", "ㄕ": "詩", "ㄖ": "日",
    "ㄗ": "資", "ㄘ": "雌", "ㄙ": "思", "ㄧ": "衣", "ㄨ": "烏", "ㄩ": "魚",
    "ㄚ": "啊", "ㄛ": "喔", "ㄜ": "鵝", "ㄝ": "耶", "ㄞ": "哀", "ㄟ": "欸",
    "ㄠ": "熬", "ㄡ": "歐", "ㄢ": "安", "ㄣ": "恩", "ㄤ": "昂", "ㄥ": "哼",
    "ㄦ": "兒", "ˊ": "二聲", "ˇ": "三聲", "ˋ": "四聲", "˙": "輕聲",
}


def _zhuyin_to_spoken(text: str) -> str:
    if not any(c in text for c in _ZHUYIN_SPOKEN):
        return text
    # 多注音組合（拼音）要念拼讀結果：生字格式多為「表（ㄅㄧㄠˇ）」，
    # 前面的漢字就是拼讀結果，轉成「表，玻、衣、熬、三聲，拼起來念表」。
    text = re.sub(
        r"([\u4e00-\u9fff])（([ㄅ-ㄩˊˇˋ˙]{2,})）",
        lambda m: m.group(1) + "（" + m.group(2) + "，拼起來念" + m.group(1) + "）",
        text,
    )
    out = []
    i = 0
    while i < len(text):
        if text[i] in _ZHUYIN_SPOKEN:
            # 連續注音串逐字轉，字間加頓號方便朗讀停頓。
            run = []
            while i < len(text) and text[i] in _ZHUYIN_SPOKEN:
                run.append(_ZHUYIN_SPOKEN[text[i]])
                i += 1
            out.append("、".join(run))
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


@router.get("/knowledge/search", operation_id="knowledge_search")
def knowledge_search(
    query: str = Query(..., description="要查詢知識庫的問題或關鍵字"),
    top_k: int = Query(5, ge=1, le=10, description="回傳最相關的段落數（1-10）"),
):
    """在 Dify 知識庫中檢索與問題最相關的內容段落。

    當使用者問到知識庫文件裡的內容（產品說明、規格、流程、常見問題等）
    時呼叫此工具，再依回傳段落回答；查無相關內容時 results 為空，
    請據實告知，不要編造。
    """
    query = (query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query 不可為空。")
    results: list[dict] = []
    errors: list[str] = []
    for dataset_id in _dataset_ids():
        try:
            for r in _parse_records(_retrieve(query, top_k, dataset_id)):
                r["dataset_id"] = dataset_id
                results.append(r)
        except HTTPException as exc:
            errors.append(f"{dataset_id}: {exc.detail}")
    if not results and errors and len(errors) == len(_dataset_ids()):
        raise HTTPException(status_code=502, detail="; ".join(errors))
    results.sort(key=lambda r: (_doc_boost(query, r.get("document") or ""), r.get("score") or 0), reverse=True)
    return {
        "query": query,
        "dataset_ids": _dataset_ids(),
        "count": len(results[:top_k]),
        "results": results[:top_k],
        "errors": errors,
    }


def _api_get(path: str, params: dict | None = None) -> dict:
    key = _load_api_key()
    if not key:
        raise HTTPException(
            status_code=503,
            detail="DIFY_API_KEY 未設定，請先在 docker-compose.yml 加入知識庫 API Key。",
        )
    url = f"{_base_url()}{path}"
    if params:
        import urllib.parse

        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, method="GET", headers={"Authorization": f"Bearer {key}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"Dify API 回應錯誤 HTTP {exc.code}。"
        ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=502, detail=f"連不上 Dify API：{exc.__class__.__name__}。"
        ) from exc


def _list_documents() -> list[dict]:
    docs: list[dict] = []
    for dataset_id in _dataset_ids():
        page = 1
        while page <= 10:
            data = _api_get(
                f"/datasets/{dataset_id}/documents", {"page": page, "limit": 100}
            )
            batch = data.get("data") or []
            for d in batch:
                d["_dataset_id"] = dataset_id
            docs.extend(batch)
            if not data.get("has_more") or not batch:
                break
            page += 1
    return docs


def _extract_section(full_text: str, title: str) -> str:
    """從全冊文字中切出 title 章節（例如「第三課」）。

    各版本格式不同（康軒「第三課〈走過小巷〉」+基本資訊；南一可能
    「第三課：…」+課文全文），改用評分：title 出現處其後 300 字內有
    基本資訊/課文全文/課文大意/生字 等章節關鍵字加分，總覽/目次/
    問答上下文扣分，取最高分且 >0 者為章節起點；結束於下一個同樣
    有章節關鍵字的「第X課」標題。切不出來回空字串，呼叫端改回全文。
    """
    keywords = ("基本資訊", "課文全文", "課文大意", "課文內容", "生字", "重點詞語")

    def score(pos: int) -> int:
        window = full_text[pos : pos + 120]
        before = full_text[max(0, pos - 120) : pos]
        sc = sum(2 for k in keywords if k in window)
        if "基本資訊" in full_text[pos : pos + 60]:
            sc += 6
        if pos == 0 or full_text[pos - 1] in "\n【#*":
            sc += 3
        if any(k in before for k in ("總覽", "目次", "目錄", "問答", "**問**")):
            sc -= 6
        if "問" in window[:40] or window.startswith(title + "〈") is False and "：" in window[:10] and "課文" not in window:
            pass
        return sc

    candidates = [m.start() for m in re.finditer(re.escape(title), full_text)]
    if not candidates:
        return ""
    # 依分數高到低逐個候選試切；問答集在文末的提及可能分數高但切出
    # 來的段落太短，跳過換下一個，不要直接放棄回全文。
    for best_score, start in sorted(
        ((score(p), p) for p in candidates), key=lambda x: (x[0], -x[1]), reverse=True
    ):
        if best_score <= 0:
            break
        end = len(full_text)
        for m in re.finditer(
            r"第[一二三四五六七八九十百0-9]+課|閱讀列車|閱讀階梯|附錄",
            full_text[start + len(title) :],
        ):
            pos = start + len(title) + m.start()
            if m.group(0) == title or pos - start < 200:
                # 標題本身常帶「與〈閱讀列車…〉」，章節結束點至少在
                # 起點 200 字之後，避免把標題裡的閱讀列車當結束。
                continue
            if score(pos) > 0:
                end = pos
                break
        section = full_text[start:end].strip()
        if len(section) > 200:
            return section
    return ""


@router.get("/knowledge/documents", operation_id="knowledge_documents")
def knowledge_documents():
    """列出 Dify 知識庫裡的所有文件名稱。

    使用者問知識庫裡有哪些文件、有哪些課時呼叫此工具。
    """
    docs = _list_documents()
    return {
        "count": len(docs),
        "documents": [
            {"id": d.get("id"), "name": d.get("name"), "dataset_id": d.get("_dataset_id")} for d in docs
        ],
    }


@router.get("/knowledge/read", operation_id="knowledge_read")
def knowledge_read(
    title: str = Query(..., description="要讀的文件名稱或關鍵字，例如「第一課」"),
    offset: int = Query(0, ge=0, description="從全文第幾個字開始讀，續讀時用上次的 next_offset"),
    max_chars: int = Query(6000, ge=500, le=12000, description="本次回傳字數上限"),
):
    """讀取知識庫某份文件的完整內容（依段落順序合併），不是片段檢索。

    當使用者要求「念第一課」「讀某文件全文」「念生字注音」時呼叫此工具，
    依回傳的 text 逐字念出，不可摘要、不可省略任何部分；text 裡頓號
    分隔的「玻、衣、熬、三聲」這類是生字拼音，必須逐字念出，
    不可跳過或只念生字本身。若 has_more 為 true，念完後以
    next_offset 續讀下一段，直到讀完為止，不要只念片段就停。
    """
    title = (title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title 不可為空。")
    docs = _list_documents()
    matched = [d for d in docs if title in (d.get("name") or "")]
    matched.sort(key=lambda d: _doc_boost(title, d.get("name") or ""), reverse=True)
    if not matched and _doc_boost(title, "南一三上第五冊") + _doc_boost(title, "第三冊康軒") > 0:
        # title 帶版本/冊別（如「南一版第三課」）但文件名對不上：
        # 依關鍵字優先序排全部文件，後面逐份試切章節。
        matched = sorted(docs, key=lambda d: _doc_boost(title, d.get("name") or ""), reverse=True)
    if not matched:
        # 文件名對不上時，退回檢索找最相關文件再讀全文。
        results = []
        for dataset_id in _dataset_ids():
            try:
                results.extend(_parse_records(_retrieve(title, 5, dataset_id)))
            except HTTPException:
                pass
        names = [r["document"] for r in results if r["document"]]
        matched = [d for d in docs if d.get("name") in names]
    if not matched:
        return {
            "title": title,
            "found": False,
            "documents": [d.get("name") for d in docs],
            "text": "",
        }
    doc = matched[0]
    segments: list[dict] = []
    page = 1
    while page <= 20:
        data = _api_get(
            f"/datasets/{doc.get('_dataset_id')}/documents/{doc.get('id')}/segments",
            {"page": page, "limit": 100},
        )
        batch = data.get("data") or []
        segments.extend(batch)
        if not data.get("has_more") or not batch:
            break
        page += 1
    segments.sort(key=lambda s: s.get("position") or 0)
    full_text = "\n".join(
        (s.get("content") or "").strip()
        for s in segments
        if (s.get("content") or "").strip()
    )
    # 全冊型文件（單一文件含多課）: title 是「第三課」這類章節名時，
    # 定位到該章節標題，只回該章節到下一章節之前，避免從全冊開頭念。
    import re as _re

    _m = _re.search(r"第[一二三四五六七八九十百0-9]+課", title)
    section = _extract_section(full_text, _m.group(0) if _m else title)
    if section:
        full_text = section
    chunk = full_text[offset : offset + max_chars]
    next_offset = offset + len(chunk)
    return {
        "title": title,
        "found": True,
        "document": doc.get("name"),
        "segment_count": len(segments),
        "total_chars": len(full_text),
        "offset": offset,
        "next_offset": next_offset if next_offset < len(full_text) else None,
        "has_more": next_offset < len(full_text),
        "text": _zhuyin_to_spoken(chunk),
        "朗讀指示": "逐字念出 text 全部內容，含頓號分隔的生字拼音（如玻、衣、熬、三聲），不可摘要或省略。",
    }


# --- 課文朗讀音檔播放 -------------------------------------------------
# 章節文字裡常有朗讀音檔連結（南一版：Google Drive 的 L3.mp3 等）。
# knowledge_audio(title) 擷取連結，回 audio_url 指向本伺服器代理端點；
# LLM 拿到後呼叫裝置 self.audio.play_url 播放。代理端點負責把 Drive
# 分享連結轉直連下載並快取到 /data/cache/lesson/，裝置只連區網。


def _extract_audio_link(text: str) -> str:
    m = re.search(r"https://drive\.google\.com/file/d/([\w-]+)", text)
    if m:
        return f"drive:{m.group(1)}"
    m = re.search(r"https?://[^\s)\]]+\.(?:mp3|ogg|m4a|wav)(?:\?[^\s)\]]*)?", text, re.I)
    if m:
        return m.group(0)
    return ""


@router.get("/knowledge/audio_link", operation_id="knowledge_audio")
def knowledge_audio(
    title: str = Query(..., description="要播放朗讀音檔的課次，例如「南一版第三課」"),
):
    """取得某課課文朗讀音檔的播放網址。

    當使用者要求「播放朗讀音檔」「播第三課朗讀」時呼叫此工具；
    回傳 audio_url 後，必須再呼叫裝置的 self.audio.play_url 工具，
    以該 audio_url 播放，不要只把網址念出來。found 為 false 表示
    該課沒有朗讀音檔連結，請據實告知。
    """
    result = knowledge_read(title=title, offset=0, max_chars=12000)
    if not result.get("found"):
        return {"title": title, "found": False, "audio_url": ""}
    link = _extract_audio_link(result.get("text") or "")
    if not link:
        return {
            "title": title,
            "found": False,
            "document": result.get("document"),
            "audio_url": "",
            "note": "此章節沒有朗讀音檔連結。",
        }
    import urllib.parse

    base = os.environ.get("ALARM_PUBLIC_BASE_URL", "http://192.168.8.188:8090").rstrip("/")
    audio_url = f"{base}/knowledge/audio/{urllib.parse.quote(link, safe='')}.mp3"
    return {
        "title": title,
        "found": True,
        "document": result.get("document"),
        "audio_url": audio_url,
    }


@router.get("/knowledge/audio/{link}.mp3", include_in_schema=False)
def knowledge_audio_file(link: str):
    """代理下載朗讀音檔（Drive 直連或一般 mp3 連結），快取後回傳。"""
    import hashlib
    import urllib.parse

    from fastapi.responses import FileResponse

    link = urllib.parse.unquote(link)
    cache_dir = Path(os.environ.get("LESSON_AUDIO_CACHE_DIR", "/data/cache/lesson"))
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / (hashlib.sha256(link.encode()).hexdigest()[:24] + ".mp3")
    if not cache_file.exists() or cache_file.stat().st_size == 0:
        if link.startswith("drive:"):
            url = f"https://drive.google.com/uc?export=download&id={link[6:]}"
        elif link.startswith(("http://", "https://")):
            url = link
        else:
            raise HTTPException(status_code=400, detail="不支援的音檔連結。")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            raise HTTPException(
                status_code=502, detail=f"下載朗讀音檔失敗：{exc.__class__.__name__}。"
            ) from exc
        if len(data) < 1024 or data[:1] == b"<":
            raise HTTPException(
                status_code=502,
                detail="朗讀音檔下載到的不是音訊（Drive 檔案可能未公開分享）。",
            )
        cache_file.write_bytes(data)
    return FileResponse(cache_file, media_type="audio/mpeg")
