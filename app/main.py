from __future__ import annotations

import uuid
from pathlib import Path
from time import perf_counter

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.config import load_settings
from app.snowflake_client import SnowflakeSqlClient


BASE_DIR = Path(__file__).resolve().parent
settings = load_settings()
client = SnowflakeSqlClient(settings)
MAX_HISTORY_MESSAGES = 8

app = FastAPI(title="Snowflake Cortex Agent UI")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


class ChatRequest(BaseModel):
    # The browser owns the conversation id. The backend uses it to reload the
    # conversation from Snowflake and then append the latest turn.
    message: str = Field(min_length=1)
    thread_id: str | None = None


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "agent_name": settings.agent_name,
            "search_service": settings.search_service_fqn,
            "database": settings.database,
            "schema": settings.schema,
            "enabled_tools": settings.enabled_tool_labels(),
        },
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/meta")
async def meta() -> dict[str, str]:
    return {
        "agent_name": settings.agent_name,
        "database": settings.database,
        "schema": settings.schema,
        "search_service": settings.search_service_fqn,
        "enabled_tools": ", ".join(settings.enabled_tool_labels()),
    }


@app.post("/api/chat")
async def chat(payload: ChatRequest) -> dict[str, object]:
    try:
        thread_id = payload.thread_id or str(uuid.uuid4())
        history = await run_in_threadpool(client.load_thread_history, thread_id)
        user_message = {
            "role": "user",
            "content": [{"type": "text", "text": payload.message}],
        }
        history.append(user_message)
        request_messages = history[-MAX_HISTORY_MESSAGES:]
        started = perf_counter()
        result = await run_in_threadpool(client.run_agent, messages=request_messages)
        elapsed_ms = round((perf_counter() - started) * 1000)
        assistant_message = {
            "role": "assistant",
            "content": [{"type": "text", "text": result["assistant_text"]}],
        }
        await run_in_threadpool(
            client.save_thread_messages,
            thread_id=thread_id,
            messages=[user_message, assistant_message],
        )
        return {
            "thread_id": thread_id,
            "response": result["assistant_text"],
            "raw": result["raw"],
            "elapsed_ms": elapsed_ms,
            "history_messages_sent": len(request_messages),
        }
    except Exception as exc:  # pragma: no cover
        raise HTTPException(status_code=500, detail=str(exc)) from exc
