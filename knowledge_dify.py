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
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["knowledge"])

DEFAULT_DATASET_ID = "55281508-236a-47d6-befa-ce04ff4f7554"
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


def _dataset_id() -> str:
    return os.environ.get("DIFY_DATASET_ID", "").strip() or DEFAULT_DATASET_ID


def _base_url() -> str:
    return (os.environ.get("DIFY_API_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")


def _retrieve(query: str, top_k: int) -> dict:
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
    url = f"{_base_url()}/datasets/{_dataset_id()}/retrieve"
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
                "content": content[:MAX_SEGMENT_LEN],
                "document": document.get("name") or record.get("title") or "",
                "score": record.get("score"),
            }
        )
    return results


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
    data = _retrieve(query, top_k)
    results = _parse_records(data)
    return {
        "query": query,
        "dataset_id": _dataset_id(),
        "count": len(results),
        "results": results,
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
    page = 1
    while page <= 10:
        data = _api_get(
            f"/datasets/{_dataset_id()}/documents", {"page": page, "limit": 100}
        )
        batch = data.get("data") or []
        docs.extend(batch)
        if not data.get("has_more") or not batch:
            break
        page += 1
    return docs


@router.get("/knowledge/documents", operation_id="knowledge_documents")
def knowledge_documents():
    """列出 Dify 知識庫裡的所有文件名稱。

    使用者問知識庫裡有哪些文件、有哪些課時呼叫此工具。
    """
    docs = _list_documents()
    return {
        "count": len(docs),
        "documents": [
            {"id": d.get("id"), "name": d.get("name")} for d in docs
        ],
    }


@router.get("/knowledge/read", operation_id="knowledge_read")
def knowledge_read(
    title: str = Query(..., description="要讀的文件名稱或關鍵字，例如「第一課」"),
    offset: int = Query(0, ge=0, description="從全文第幾個字開始讀，續讀時用上次的 next_offset"),
    max_chars: int = Query(6000, ge=500, le=12000, description="本次回傳字數上限"),
):
    """讀取知識庫某份文件的完整內容（依段落順序合併），不是片段檢索。

    當使用者要求「念第一課」「讀某文件全文」時呼叫此工具，依回傳的
    text 逐字念出；若 has_more 為 true，念完後以 next_offset 續讀下一段，
    直到讀完為止，不要只念片段就停。
    """
    title = (title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title 不可為空。")
    docs = _list_documents()
    matched = [d for d in docs if title in (d.get("name") or "")]
    if not matched:
        # 文件名對不上時，退回檢索找最相關文件再讀全文。
        results = _parse_records(_retrieve(title, 5))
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
            f"/datasets/{_dataset_id()}/documents/{doc.get('id')}/segments",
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
        "text": chunk,
    }
