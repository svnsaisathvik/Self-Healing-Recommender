"""Read-only tools the LLM may call. Each returns a compact summary (numbers,
decisions, versions), never raw log lines and never user ids.

    current_status     the watcher's latest check (live version, SLOs, autoscaler)
    recent_decisions   canary-gate verdicts and watcher actions (aiops-events)
    metrics_timeline   requests/s, 5xx share, p95 and versions per time step
    build_changes      what a build changed in git (GitHub commit: message, files, diff)
    watcher_policy     the SLOs and thresholds the watcher enforces

Times in and out are in DISPLAY_TZ (IST by default): people ask "what happened
at 21:13?", so `around="21:13"` means today at 21:13 IST.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from common import es

TZ = ZoneInfo(os.getenv("DISPLAY_TZ", "Asia/Kolkata"))
TZ_LABEL = os.getenv("DISPLAY_TZ_LABEL", "IST")
WATCHER_URL = os.getenv("WATCHER_URL", "http://watcher:8080").rstrip("/")
GITHUB_REPO = os.getenv("GITHUB_REPO", "svnsaisathvik/Self-Healing-Recommender")
MAX_RESULT_CHARS = 4000            # ~1k tokens: the free tier allows 8k tokens a minute


class ToolError(ValueError):
    pass


# ------------------------------------------------------------------- time helpers
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def local(ts: str | datetime | None) -> str | None:
    """ISO/UTC -> 'HH:MM:SS' in the display time zone (with the date if not today)."""
    if ts is None:
        return None
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00")) if isinstance(ts, str) else ts
    dt = dt.astimezone(TZ)
    today = now_utc().astimezone(TZ).date()
    return dt.strftime("%H:%M:%S") if dt.date() == today else dt.strftime("%d %b %H:%M:%S")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def time_range(minutes_back: float | None = None, around: str | None = None,
               window_minutes: float | None = None, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Either the last `minutes_back` minutes, or `window_minutes` centred on `around`
    ("HH:MM" today in the display zone, or a full ISO time)."""
    now = now or now_utc()
    if around:
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*", around)
        if m:
            day = now.astimezone(TZ)
            at = day.replace(hour=int(m[1]), minute=int(m[2]), second=int(m[3] or 0), microsecond=0)
            if at > day + timedelta(minutes=5):        # "21:13" asked at 01:00 means yesterday
                at -= timedelta(days=1)
        else:
            try:
                at = datetime.fromisoformat(around.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ToolError(f"around must be HH:MM ({TZ_LABEL}) or an ISO time, got {around!r}") from exc
            if at.tzinfo is None:
                at = at.replace(tzinfo=TZ)
        half = timedelta(minutes=(window_minutes or 20) / 2)
        return at - half, min(at + half, now)
    minutes = float(minutes_back or 60)
    if not 1 <= minutes <= 7 * 24 * 60:
        raise ToolError("minutes_back must be between 1 and 10080")
    return now - timedelta(minutes=minutes), now


def _get_json(url: str, timeout: float = 10.0, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "spe-chatops/1.0",
                                               **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise ToolError(f"{url}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ToolError(f"{url}: {exc}") from exc


# ------------------------------------------------------------------------ tools
def current_status() -> dict:
    s = _get_json(f"{WATCHER_URL}/status")
    c = s.get("cluster", {})
    return {
        "checked_at": local(s.get("ts")),
        "decision": s.get("decision"), "reason": s.get("reason"),
        "live_version": c.get("version"),
        "live_for_minutes": None if c.get("release_age_s") is None else round(c["release_age_s"] / 60),
        "rollout_in_progress": c.get("rollout_in_progress"),
        "autoscaler": {"pods": c.get("hpa_current"), "max": c.get("hpa_max"), "min": c.get("hpa_min"),
                       "cpu_pct_of_request": c.get("cpu_pct"), "raised_by_watcher_from": c.get("hpa_original_max")},
        "traffic": s.get("traffic"),
        "endpoints": {ep: {"requests_5min": v["long"]["requests"], "errors_5min": v["long"]["errors"],
                           "p95_ms_last_min": v["short"]["p95_ms"], "p95_ms_5min": v["long"]["p95_ms"]}
                      for ep, v in s.get("endpoints", {}).items()},
        "slo_breaches": s.get("breaches", []),
        "anomaly": (s.get("anomaly") or {}).get("detail"),
    }


def recent_decisions(minutes_back: float | None = 180, around: str | None = None,
                     window_minutes: float | None = None, component: str | None = None,
                     limit: int = 25) -> dict:
    start, end = time_range(minutes_back, around, window_minutes)
    filters = [{"range": {"@timestamp": {"gte": iso(start), "lte": iso(end)}}}]
    if component:
        if component not in ("watcher", "canary-gate"):
            raise ToolError("component must be 'watcher' or 'canary-gate'")
        filters.append({"term": {"component": component}})
    body = {"size": max(1, min(int(limit), 50)), "sort": [{"@timestamp": "desc"}],
            "query": {"bool": {"filter": filters, "must_not": [{"term": {"component": "chatops"}}]}}}
    hits = es.search(body, index=es.EVENTS_INDEX)["hits"]["hits"]
    return {"from": local(start), "to": local(end), "time_zone": TZ_LABEL,
            "decisions": [compact_event(h["_source"]) for h in reversed(hits)]}


def compact_event(e: dict) -> dict:
    out = {"time": local(e.get("@timestamp")), "component": e.get("component"), "decision": e.get("decision"),
           "version": e.get("version"), "reason": (e.get("reason") or "")[:400]}
    for key in ("executed", "dry_run", "intended", "triggered_by", "failed_checks", "target",
                "stable_version", "commit", "traffic", "hpa", "stable", "canary"):
        if e.get(key) not in (None, [], {}, False):
            out[key] = e[key]
    return out


def metrics_timeline(minutes_back: float | None = 60, around: str | None = None,
                     window_minutes: float | None = None) -> dict:
    start, end = time_range(minutes_back, around, window_minutes)
    span_min = (end - start).total_seconds() / 60
    step = next(s for s in (1, 2, 5, 10, 15, 30, 60, 120, 240, 480, 1440) if span_min / s <= 30)
    body = {
        "size": 0,
        "query": {"bool": {"filter": [{"term": {"app.event": "request"}},
                                      {"range": {"@timestamp": {"gte": iso(start), "lte": iso(end)}}}]}},
        "aggs": {"t": {"date_histogram": {"field": "@timestamp", "fixed_interval": f"{step}m"},
                       "aggs": {"errors": {"filter": {"range": {"app.status": {"gte": 500}}}},
                                "rec": {"filter": {"term": {"app.ep": "/recommend"}},
                                        "aggs": {"p": {"percentiles": {"field": "app.latency_ms", "percents": [95]}}}},
                                "track": {"terms": {"field": "app.track", "size": 2},
                                          "aggs": {"v": {"terms": {"field": "app.version", "size": 3}}}}}}},
    }
    rows = []
    for b in es.search(body)["aggregations"]["t"]["buckets"]:
        n = b["doc_count"]
        p95 = b["rec"]["p"]["values"].get("95.0") if b["rec"]["doc_count"] else None
        rows.append({"time": local(b["key_as_string"]), "requests_per_s": round(n / (step * 60), 1),
                     "error_rate": round(b["errors"]["doc_count"] / n, 4) if n else 0.0,
                     "p95_recommend_ms": None if p95 is None else round(p95, 1),
                     "versions": {t["key"]: [v["key"] for v in t["v"]["buckets"]] for t in b["track"]["buckets"]}})
    return {"from": local(start), "to": local(end), "step_minutes": step, "time_zone": TZ_LABEL, "rows": rows}


def build_changes(version: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", version or ""):
        raise ToolError("version looks like build-12")
    body = {"size": 0, "query": {"bool": {"filter": [{"term": {"app.version": version}},
                                                     {"range": {"@timestamp": {"gte": "now-7d"}}}]}},
            "aggs": {"c": {"terms": {"field": "app.commit", "size": 1}}}}
    buckets = es.search(body)["aggregations"]["c"]["buckets"]
    if not buckets:
        raise ToolError(f"no logs from {version} in the last 7 days, so its commit is unknown")
    sha = buckets[0]["key"]
    c = _get_json(f"https://api.github.com/repos/{GITHUB_REPO}/commits/{sha}",
                  headers={"Accept": "application/vnd.github+json"})
    files = [{"file": f["filename"], "status": f["status"], "added": f["additions"], "removed": f["deletions"],
              "diff": (f.get("patch") or "")[:700]} for f in c.get("files", [])[:8]]
    return {"version": version, "commit": sha, "date": local(c["commit"]["committer"]["date"]),
            "message": c["commit"]["message"][:500], "files_changed": len(c.get("files", [])), "files": files}


def watcher_policy() -> dict:
    p = _get_json(f"{WATCHER_URL}/policy")
    keep = ("check_interval_s", "short_s", "long_s", "short_burn", "long_burn", "critical_max_5xx",
            "release_window_min", "surge_ratio", "cooldown_s", "max_actions_per_hour", "scale_step",
            "scale_ceiling", "restore_after_calm_min", "dry_run", "anomaly_share", "slow_observation_s")
    return {"endpoints": p.get("endpoints"), "default": p.get("default"), **{k: p.get(k) for k in keep}}


# ------------------------------------------------------------- specs + dispatch
_TIME_PARAMS = {
    "minutes_back": {"type": "number", "description": "Look at the last N minutes (default 180 for decisions, 60 for metrics)."},
    "around": {"type": "string", "description": f"Use whenever the question names a time: 'HH:MM' in {TZ_LABEL} (today; a later time means yesterday). Centres the window there instead of minutes_back."},
    "window_minutes": {"type": "number", "description": "Width of the window around `around` (default 20)."},
}

SPECS = [
    {"type": "function", "function": {
        "name": "current_status",
        "description": "The watcher's latest check: live version, SLO breaches, per-endpoint error counts and p95, traffic, autoscaler pods and CPU.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "recent_decisions",
        "description": "Decisions of the canary gate (PROMOTE/ABORT per build) and the watcher (ROLLBACK, SCALE_UP, SCALE_RESTORE, ALERT, HOLD, WARN, RECOVERED, NO_DATA, ERROR), with their reasons.",
        "parameters": {"type": "object", "properties": {
            **_TIME_PARAMS,
            "component": {"type": "string", "enum": ["watcher", "canary-gate"]},
            "limit": {"type": "integer", "description": "At most this many, newest kept (default 25)."}}}}},
    {"type": "function", "function": {
        "name": "metrics_timeline",
        "description": "Requests per second, 5xx share, p95 latency of /recommend, and which versions served stable/canary, per time step.",
        "parameters": {"type": "object", "properties": _TIME_PARAMS}}},
    {"type": "function", "function": {
        "name": "build_changes",
        "description": "What a build changed in git: commit message, files and a short diff. Use it to explain why a version misbehaved.",
        "parameters": {"type": "object", "properties": {
            "version": {"type": "string", "description": "e.g. build-10"}}, "required": ["version"]}}},
    {"type": "function", "function": {
        "name": "watcher_policy",
        "description": "The SLOs per endpoint and the watcher's thresholds (burn rates, release window, surge ratio, cooldown, scale ceiling).",
        "parameters": {"type": "object", "properties": {}}}},
]

_FUNCS = {"current_status": current_status, "recent_decisions": recent_decisions,
          "metrics_timeline": metrics_timeline, "build_changes": build_changes, "watcher_policy": watcher_policy}


def call(name: str, args: dict) -> dict:
    """Run one tool; errors come back as data so the LLM can say what is missing."""
    func = _FUNCS.get(name)
    if func is None:
        return {"error": f"unknown tool {name}"}
    try:
        allowed = SPECS[[s["function"]["name"] for s in SPECS].index(name)]["function"]["parameters"]["properties"]
        return func(**{k: v for k, v in (args or {}).items() if k in allowed and v is not None})
    except (ToolError, es.ElasticsearchError, TypeError, ValueError, KeyError) as exc:
        return {"error": f"{name} failed: {exc}"}


def to_text(result: dict) -> str:
    text = json.dumps(result, separators=(",", ":"), default=str)
    return text if len(text) <= MAX_RESULT_CHARS else text[:MAX_RESULT_CHARS] + '..."(truncated)"'
