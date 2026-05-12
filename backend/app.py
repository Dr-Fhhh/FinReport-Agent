"""FastAPI bridge that exposes agent outputs to the chat frontend."""

from __future__ import annotations

import asyncio
import json
import os
import random
import string
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel


current_dir = Path(__file__).resolve().parent
project_root = current_dir.parent
load_dotenv(current_dir / ".env")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """服务启动时预加载 embedding 模型，避免首次请求 15s 冷启动。"""
    from utils.model import get_embedding_model
    get_embedding_model()
    yield

from orchestration.graph import get_agent_graph
from orchestration.state import build_initial_state
from services.ingestion_service import (
    process_financial_report,
    list_pending_reports,
    process_pending_reports,
)
from utils.indexed_reports import list_indexed_companies


class Agent:
    def __init__(self) -> None:
        self.graph = get_agent_graph()

    def run(self, query: str, **kwargs) -> List[Dict[str, Any]]:
        max_iterations = int(kwargs.get("max_iterations", 8))
        result_state = self.graph.invoke(build_initial_state(query, max_iterations=max_iterations))
        messages = result_state.get("final_messages") or []
        return messages or [
            {"id": "text_msg_fallback", "role": "bot", "type": "text", "content": "当前没有生成有效结果，请换一种说法再试。"}
        ]


class ChatRequest(BaseModel):
    question: str


class LoadFilesRequest(BaseModel):
    files: List[str]


class ProcessFilesRequest(BaseModel):
    files: List[str] = []


def _random_id(prefix: str) -> str:
    tail = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    timestamp = int(time.time() * 1000)
    return f"{prefix}-{tail}-{timestamp:x}"


def _build_message(content: str, role: str = "bot", msg_type: str = "text") -> Dict[str, str]:
    return {
        "id": _random_id(f"agent-{msg_type}"),
        "role": role,
        "type": msg_type,
        "content": content.strip(),
    }


async def _run_agent(question: str) -> List[Dict[str, Any]]:
    def _execute() -> List[Dict[str, Any]]:
        if Agent is None:
            raise RuntimeError("Agent backend is unavailable because the Agent module failed to import.")
        return Agent().run(question)

    return await asyncio.to_thread(_execute)


def _build_messages_from_result(result: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    normalized: List[Dict[str, str]] = []
    for item in result or []:
        normalized.append(
            {
                "id": str(item.get("id", _random_id("agent-message"))),
                "role": str(item.get("role", "bot")),
                "type": str(item.get("type", "text")),
                "content": str(item.get("content", "")),
            }
        )
    if not normalized:
        normalized.append(_build_message("Agent 没有返回内容。"))
    return normalized


app = FastAPI(title="财报分析智能体 Backend", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/chat/nonstream")
async def chat(payload: ChatRequest) -> JSONResponse:
    try:
        result = await _run_agent(payload.question)
    except Exception as exc:
        error_message = _build_message(f"执行失败：{exc}")
        return JSONResponse({"messages": [error_message]}, status_code=500)
    return JSONResponse({"messages": _build_messages_from_result(result)})


@app.post("/files/load")
async def files_load(payload: LoadFilesRequest) -> JSONResponse:
    try:
        from services.ingestion_service import process_financial_report as _process_one
    except Exception as exc:
        return JSONResponse({"processed": [], "errors": {"__import__": str(exc)}}, status_code=500)

    processed: List[str] = []
    skipped: List[str] = []
    errors: Dict[str, str] = {}
    for path_str in payload.files or []:
        try:
            result = await asyncio.to_thread(_process_one, path_str)
            if isinstance(result, dict) and result.get("status") == "skipped":
                skipped.append(path_str)
            else:
                processed.append(path_str)
        except Exception as exc:
            errors[path_str] = str(exc)

    status = 200 if not errors else 207
    return JSONResponse({"processed": processed, "skipped": skipped, "errors": errors}, status_code=status)


@app.get("/files/pending")
async def files_pending() -> JSONResponse:
    try:
        from services.ingestion_service import list_pending_reports as pending_files
    except Exception as exc:
        return JSONResponse({"files": [], "count": 0, "error": str(exc)}, status_code=500)
    file_paths = await asyncio.to_thread(pending_files)

    details: List[Dict[str, str]] = []
    for fp in file_paths:
        p = str(fp)
        source = "uploads"
        folder_name = "上传"
        if "downloads" in p:
            source = "downloads"
            folder_name = "下载"
        details.append({"path": p, "name": Path(p).name, "source": source, "folder_name": folder_name})

    return JSONResponse({"files": details, "count": len(details)})


@app.get("/files/indexed")
async def files_indexed() -> JSONResponse:
    try:
        companies = await asyncio.to_thread(list_indexed_companies)
    except Exception as exc:
        return JSONResponse({"companies": [], "count": 0, "error": str(exc)}, status_code=500)
    return JSONResponse({"companies": companies, "count": len(companies)})


@app.post("/files/process")
async def files_process(payload: ProcessFilesRequest) -> JSONResponse:
    try:
        from services.ingestion_service import process_pending_reports as load_files
    except Exception as exc:
        return JSONResponse({"processed": [], "skipped": [], "errors": [{"file_path": "__import__", "error": str(exc)}]}, status_code=500)

    result = await asyncio.to_thread(load_files, payload.files or None)
    errors = result.get("errors", [])
    status = 200 if not errors else 207
    return JSONResponse(result, status_code=status)


@app.get("/files/view")
async def files_view(path: str):
    requested = Path(path).expanduser().resolve()
    base_path = project_root.resolve()

    try:
        if base_path in requested.parents or requested == base_path:
            if not requested.exists() or not requested.is_file():
                return JSONResponse({"error": "File not found."}, status_code=404)
            return FileResponse(str(requested))
        return JSONResponse({"error": "Access denied. File is outside project root."}, status_code=403)
    except Exception as exc:
        return JSONResponse({"error": f"Failed to serve file: {exc}"}, status_code=500)


def main() -> None:
    host = os.environ.get("BACKEND_HOST", "127.0.0.1")
    port = int(os.environ.get("BACKEND_PORT", "8001"))
    reload = os.environ.get("BACKEND_RELOAD", "true").lower() in {"1", "true", "yes"}
    uvicorn.run("app:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    main()
