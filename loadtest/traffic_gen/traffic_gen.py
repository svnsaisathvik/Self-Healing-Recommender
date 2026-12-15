"""Background users for the recommender: a steady, realistic trickle of traffic.

The canary gate and the watcher judge a build by its request logs, so there
must always be requests, even when nobody is using the site. Each "visit":

    GET /recommend?user_id=<random known user>  (about 5% unknown users: cold start)
    then, 30% of the time, POST /feedback for one of the recommended movies
    and now and then GET /users or GET / (the page)

Visits start at RPS per second, spread over a small thread pool, so one slow
response does not lower the rate. Every 60 s it logs one JSON summary line
(not a line per request: the recommender already logs those).

Settings (env): TARGET_URL, RPS, FEEDBACK_SHARE, UNKNOWN_USER_SHARE.
Standard library only.
"""
from __future__ import annotations

import json
import os
import random
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

TARGET = os.getenv("TARGET_URL", "http://recommender.recommender.svc.cluster.local").rstrip("/")
RPS = float(os.getenv("RPS", "5"))
FEEDBACK_SHARE = float(os.getenv("FEEDBACK_SHARE", "0.3"))
UNKNOWN_USER_SHARE = float(os.getenv("UNKNOWN_USER_SHARE", "0.05"))
SUMMARY_EVERY_S = 60
TIMEOUT_S = 5

stats: Counter = Counter()
lock = threading.Lock()
stop = threading.Event()


def log(event: str, **fields) -> None:
    ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    print(json.dumps({"ts": ts, "event": event, "service": "traffic-gen", **fields}, separators=(",", ":")), flush=True)


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(TARGET + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            payload = resp.read()
            outcome = str(resp.status)
    except urllib.error.HTTPError as exc:
        payload, outcome = b"", str(exc.code)
    except Exception:                                   # timeout, refused, reset
        payload, outcome = b"", "unreachable"
    with lock:
        stats["sent"] += 1
        stats[outcome] += 1
    return json.loads(payload) if payload and outcome == "200" else None


def load_users() -> list[int]:
    while not stop.is_set():
        data = call("GET", "/users?n=200")
        if data and data.get("users"):
            return [u["user_id"] for u in data["users"]]
        log("waiting_for_app", target=TARGET)
        stop.wait(5)
    return []


def visit(users: list[int]) -> None:
    roll = random.random()
    if roll < 0.03:
        call("GET", "/")
        return
    if roll < 0.06:
        call("GET", "/users?n=30")
        return
    user = random.randint(100000, 200000) if random.random() < UNKNOWN_USER_SHARE else random.choice(users)
    rec = call("GET", f"/recommend?user_id={user}&n=10")
    if rec and rec.get("recommendations") and random.random() < FEEDBACK_SHARE:
        movie = random.choice(rec["recommendations"][:5])["movie_id"]
        call("POST", "/feedback", {"user_id": user, "movie_id": movie, "action": "click"})


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    users = load_users()
    if not users:
        return 0
    log("started", target=TARGET, rps=RPS, users=len(users))

    interval = 1.0 / RPS
    next_visit = time.monotonic()
    last_summary = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(4, int(RPS * 2))) as pool:
        while not stop.is_set():
            pool.submit(visit, users)
            next_visit += interval
            now = time.monotonic()
            if now - last_summary >= SUMMARY_EVERY_S:
                with lock:
                    snapshot = dict(stats)
                    stats.clear()
                log("traffic_summary", window_s=round(now - last_summary), **snapshot)
                last_summary = now
            stop.wait(max(0.0, next_visit - time.monotonic()))
            if next_visit < time.monotonic() - 1:       # fell behind (app slow): do not burst
                next_visit = time.monotonic()
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
