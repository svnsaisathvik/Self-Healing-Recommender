"""ChatOps service (Step 11): a chat page that explains the platform.

    GET  /            the chat page (static/index.html)
    POST /api/ask     {"question": "...", "history": [...]} -> {"answer", "tools_used", ...}
    GET  /api/feed    decisions of the gate and the watcher, in plain English
    GET  /api/status  live version and the watcher's latest decision (status bar)
    GET  /health      liveness

Read-only by design: it has no Kubernetes credentials at all, only the
Elasticsearch URL, the watcher's HTTP API and the Groq key.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from common.jsonlog import log

from . import agent, tools
from .feed import Feed

PAGE = Path(__file__).with_name("static") / "index.html"
ASK_LIMIT_PER_MIN = 15           # protects the Groq quota from a stuck script or a busy demo
state: dict = {"asks": deque()}


@asynccontextmanager
async def lifespan(app: FastAPI):
    feed = Feed()
    stop = threading.Event()
    thread = threading.Thread(target=feed.run_forever, args=(stop,), name="feed", daemon=True)
    state["feed"] = feed
    thread.start()
    yield
    stop.set()
    thread.join(timeout=10)


app = FastAPI(title="ChatOps", lifespan=lifespan)


class Turn(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., max_length=4000)


class Ask(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)
    history: list[Turn] = Field(default_factory=list, max_length=20)


@app.get("/", response_class=HTMLResponse)
def page() -> str:
    return PAGE.read_text(encoding="utf-8")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/api/ask")
def ask(req: Ask) -> dict:
    now = time.monotonic()
    asks: deque = state["asks"]
    while asks and now - asks[0] > 60:
        asks.popleft()
    if len(asks) >= ASK_LIMIT_PER_MIN:
        raise HTTPException(429, f"at most {ASK_LIMIT_PER_MIN} questions a minute")
    asks.append(now)
    started = time.monotonic()
    result = agent.answer(req.question, [t.model_dump() for t in req.history])
    result["seconds"] = round(time.monotonic() - started, 1)
    log("ask", chars=len(req.question), ok=result["ok"], rounds=result["rounds"],
        tools=[t["tool"] for t in result["tools_used"]], seconds=result["seconds"])
    return result


@app.get("/api/feed")
def feed() -> list[dict]:
    f: Feed | None = state.get("feed")
    return list(f.items) if f else []


@app.get("/api/status")
def status() -> dict:
    result = tools.call("current_status", {})
    if "error" in result:
        raise HTTPException(503, result["error"])
    return {k: result.get(k) for k in ("checked_at", "decision", "reason", "live_version", "live_for_minutes",
                                        "autoscaler", "traffic")}
