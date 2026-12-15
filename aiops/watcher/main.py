"""Watcher service: checks the stable recommender every check_interval_s and
protects it (rollback on a bad release, scale up on overload), as policy.yaml
says.

    GET  /health    liveness
    GET  /status    the latest check: decision, reason, every endpoint's numbers
    GET  /history   the last checks (?n=20)
    GET  /policy    the policy in force
    POST /check     run a check now (demos; the loop keeps its own rhythm)

The ChatOps bot (Step 11) reads /status and /history to answer "what is
going on?" with the numbers the watcher actually used.
"""
from __future__ import annotations

import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from common import es
from common.jsonlog import log

from . import metrics, policy as policy_mod
from .engine import Watcher
from .kube import KubeClient

POLICY = policy_mod.load()           # an invalid policy stops the pod at start-up, loudly
state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    watcher = Watcher(POLICY, metrics.fetch, KubeClient(), es.write_event)
    stop = threading.Event()
    thread = threading.Thread(target=watcher.run_forever, args=(stop,), name="watch-loop", daemon=True)
    state["watcher"] = watcher
    thread.start()
    yield
    stop.set()
    thread.join(timeout=10)
    log("watcher_stopped")


app = FastAPI(title="Watcher", lifespan=lifespan)


def _watcher() -> Watcher:
    w = state.get("watcher")
    if w is None:
        raise HTTPException(503, "watcher not started")
    return w


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/status")
def status() -> dict:
    return _watcher().last or {"decision": "STARTING", "reason": "first check not finished yet"}


@app.get("/history")
def history(n: int = Query(20, ge=1, le=200)) -> list[dict]:
    return list(_watcher().history)[-n:]


@app.get("/policy")
def policy() -> dict:
    return policy_mod.as_dict(POLICY)


@app.post("/check")
def check() -> dict:
    return _watcher().tick()
