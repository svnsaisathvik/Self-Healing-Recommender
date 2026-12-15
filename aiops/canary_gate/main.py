"""Canary gate service.

    POST /evaluate {"version": "build-12", "since": "2026-12-15T12:00:00Z"}
      -> {"decision": "WAIT" | "PROMOTE" | "ABORT", "reason": "...", ...}

Jenkins (through ansible/canary-verdict.yml) calls this every few seconds after
the canary pod becomes ready (`since`) until the answer is not WAIT. Final
decisions are written to the aiops-events index for the Kibana timeline.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import numpy as np
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from common import es
from common.jsonlog import log

from . import analysis

WINDOW_S = 15                 # Isolation Forest time-window size
BASELINE_MINUTES = 60         # stable history used to train the Isolation Forest
RECOMMEND = "/recommend"

app = FastAPI(title="Canary gate")


class EvaluateRequest(BaseModel):
    version: str = Field(..., min_length=1, max_length=64, description="Canary build, e.g. build-12")
    since: datetime = Field(..., description="When the canary pod became ready (UTC)")


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def fetch_requests(version: str, since: datetime, until: datetime) -> list[dict]:
    """Every request log line in [since, until] from stable pods or this canary build."""
    body = {
        "size": 10000,
        "_source": ["@timestamp", "app.track", "app.version", "app.commit", "app.status", "app.ep", "app.latency_ms"],
        "sort": [{"@timestamp": "asc"}],
        "query": {"bool": {
            "filter": [
                {"term": {"app.event": "request"}},
                {"range": {"@timestamp": {"gte": _iso(since), "lte": _iso(until)}}},
            ],
            "should": [
                {"term": {"app.track": "stable"}},
                {"bool": {"filter": [{"term": {"app.track": "canary"}}, {"term": {"app.version": version}}]}},
            ],
            "minimum_should_match": 1,
        }},
    }
    return [h["_source"] for h in es.search(body)["hits"]["hits"]]


def split_tracks(docs: list[dict]) -> tuple[analysis.TrackSample, analysis.TrackSample]:
    tracks = {"canary": analysis.TrackSample(), "stable": analysis.TrackSample()}
    for d in docs:
        a = d.get("app", {})
        t = tracks.get(a.get("track"))
        if t is None or a.get("status") is None:
            continue
        t.statuses.append(int(a["status"]))
        if a.get("ep") == RECOMMEND and a.get("latency_ms") is not None:
            t.latencies_ms.append(float(a["latency_ms"]))
    return tracks["canary"], tracks["stable"]


def window_features(statuses: list[int], latencies: list[float]) -> analysis.Window | None:
    if len(statuses) < 5 or not latencies:
        return None
    err = sum(1 for s in statuses if s >= 500) / len(statuses)
    return (err, float(np.percentile(latencies, 50)), float(np.percentile(latencies, 95)))


def canary_windows(docs: list[dict]) -> list[analysis.Window]:
    buckets: dict[int, tuple[list, list]] = defaultdict(lambda: ([], []))
    for d in docs:
        a = d.get("app", {})
        if a.get("track") != "canary" or a.get("status") is None:
            continue
        ts = datetime.fromisoformat(d["@timestamp"].replace("Z", "+00:00")).timestamp()
        statuses, latencies = buckets[int(ts // WINDOW_S)]
        statuses.append(int(a["status"]))
        if a.get("ep") == RECOMMEND and a.get("latency_ms") is not None:
            latencies.append(float(a["latency_ms"]))
    return [w for k in sorted(buckets) if (w := window_features(*buckets[k])) is not None]


def baseline_windows(since: datetime) -> list[analysis.Window]:
    """Stable track's recent history (before the canary started), in 15 s windows."""
    body = {
        "size": 0,
        "query": {"bool": {"filter": [
            {"term": {"app.event": "request"}},
            {"term": {"app.track": "stable"}},
            {"range": {"@timestamp": {"gte": _iso(since - timedelta(minutes=BASELINE_MINUTES)), "lt": _iso(since)}}},
        ]}},
        "aggs": {"w": {
            "date_histogram": {"field": "@timestamp", "fixed_interval": f"{WINDOW_S}s", "min_doc_count": 5},
            "aggs": {
                "errors": {"filter": {"range": {"app.status": {"gte": 500}}}},
                "rec": {"filter": {"term": {"app.ep": RECOMMEND}},
                        "aggs": {"p": {"percentiles": {"field": "app.latency_ms", "percents": [50, 95]}}}},
            },
        }},
    }
    out = []
    for b in es.search(body).get("aggregations", {}).get("w", {}).get("buckets", []):
        p = b["rec"]["p"]["values"]
        if b["rec"]["doc_count"] == 0 or p.get("50.0") is None:
            continue
        out.append((b["errors"]["doc_count"] / b["doc_count"], p["50.0"], p["95.0"]))
    return out


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/evaluate")
def evaluate(req: EvaluateRequest) -> dict:
    since = _utc(req.since)
    now = datetime.now(timezone.utc)
    if since > now + timedelta(seconds=30):
        raise HTTPException(400, "since is in the future")
    try:
        docs = fetch_requests(req.version, since, now)
        canary, stable = split_tracks(docs)
        result = analysis.decide(canary, stable, canary_windows(docs), baseline_windows(since),
                                 elapsed_s=(now - since).total_seconds())
    except es.ElasticsearchError as exc:
        log("evaluate_failed", version=req.version, error=str(exc))
        raise HTTPException(503, f"Elasticsearch unavailable: {exc}") from exc

    stable_versions = Counter(d["app"].get("version") for d in docs if d.get("app", {}).get("track") == "stable")
    commits = {d["app"].get("commit") for d in docs if d.get("app", {}).get("track") == "canary"} - {None}
    result.update(version=req.version, commit=next(iter(commits), None),
                  stable_version=stable_versions.most_common(1)[0][0] if stable_versions else None,
                  since=_iso(since))

    log("evaluate", version=req.version, decision=result["decision"], reason=result["reason"],
        canary=result["canary"], stable=result["stable"])
    if result["decision"] != "WAIT":
        try:
            es.write_event("canary-gate", "verdict", decision=result["decision"], version=req.version,
                           commit=result["commit"], stable_version=result["stable_version"],
                           reason=result["reason"], canary=result["canary"], stable=result["stable"],
                           failed_checks=[k for k, v in result["checks"].items() if v.get("failed")])
        except es.ElasticsearchError as exc:      # the verdict still stands; Jenkins acts on it
            log("event_write_failed", error=str(exc))
    return result
