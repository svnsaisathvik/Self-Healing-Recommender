"""Read the stable track's request logs from Elasticsearch as numbers.

One aggregation query per check, whatever the traffic: Elasticsearch counts and
computes percentiles, the watcher only receives the summary (about 20 numbers
per endpoint plus one row per 15 s window), never the raw log lines.

Windows end ingest_lag_s in the past and on a bucket boundary, so every window
is complete (logs take a few seconds to travel Filebeat -> Logstash -> ES).
"""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

from common import es

from .detect import Snapshot, Stats, Window
from .policy import Policy

MIN_DOCS_PER_WINDOW = 5      # sparser windows are noise for the anomaly model


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _since(dt: datetime) -> dict:
    return {"range": {"@timestamp": {"gte": _iso(dt)}}}


def _per_endpoint() -> dict:
    return {"eps": {"terms": {"field": "app.ep", "size": 50},
                    "aggs": {"errors": {"filter": {"range": {"app.status": {"gte": 500}}}},
                             "lat": {"percentiles": {"field": "app.latency_ms", "percents": [95]}}}}}


def build_query(policy: Policy, end: datetime) -> dict:
    short_from = end - timedelta(seconds=policy.short_s)
    long_from = end - timedelta(seconds=policy.long_s)
    base_from = long_from - timedelta(minutes=policy.baseline_min)
    return {
        "size": 0,
        "query": {"bool": {"filter": [
            {"term": {"app.event": "request"}},
            {"term": {"app.track": "stable"}},
            {"range": {"@timestamp": {"gte": _iso(base_from), "lt": _iso(end)}}},
        ]}},
        "aggs": {
            "long": {"filter": _since(long_from), "aggs": _per_endpoint()},
            "short": {"filter": _since(short_from),
                      "aggs": {**_per_endpoint(), "versions": {"terms": {"field": "app.version", "size": 5}}}},
            "hist": {
                "date_histogram": {"field": "@timestamp", "fixed_interval": f"{policy.bucket_s}s",
                                   "min_doc_count": MIN_DOCS_PER_WINDOW},
                "aggs": {
                    "errors": {"filter": {"range": {"app.status": {"gte": 500}}}},
                    "lat": {"filter": {"term": {"app.ep": policy.anomaly_latency_endpoint}},
                            "aggs": {"p": {"percentiles": {"field": "app.latency_ms", "percents": [95]}}}},
                },
            },
        },
    }


def _endpoint_stats(agg: dict) -> dict[str, Stats]:
    out = {}
    for b in agg.get("eps", {}).get("buckets", []):
        p95 = b["lat"]["values"].get("95.0")
        out[b["key"]] = Stats(requests=b["doc_count"], errors=b["errors"]["doc_count"], p95_ms=p95)
    return out


def parse(policy: Policy, end: datetime, resp: dict) -> Snapshot:
    aggs = resp.get("aggregations", {})
    short, long_ = _endpoint_stats(aggs.get("short", {})), _endpoint_stats(aggs.get("long", {}))

    long_from_ms = (end - timedelta(seconds=policy.long_s)).timestamp() * 1000
    recent_from_ms = (end - timedelta(seconds=policy.anomaly_recent_windows * policy.bucket_s)).timestamp() * 1000
    baseline: list[Window] = []
    recent: list[Window] = []
    baseline_rates: list[float] = []
    for b in aggs.get("hist", {}).get("buckets", []):
        rate = b["doc_count"] / policy.bucket_s
        if b["key"] < long_from_ms:
            baseline_rates.append(rate)
        p95 = b["lat"]["p"]["values"].get("95.0") if b["lat"]["doc_count"] else None
        if p95 is None:
            continue
        window = (rate, b["errors"]["doc_count"] / b["doc_count"], float(p95))
        if b["key"] < long_from_ms:
            baseline.append(window)
        elif b["key"] >= recent_from_ms:
            recent.append(window)

    return Snapshot(
        end=_iso(end), short=short, long=long_,
        current_rps=round(sum(s.requests for s in short.values()) / policy.short_s, 3),
        baseline_rps=round(statistics.median(baseline_rates), 3) if baseline_rates else None,
        baseline=baseline, recent=recent,
        versions={b["key"]: b["doc_count"] for b in aggs.get("short", {}).get("versions", {}).get("buckets", [])},
    )


def window_end(policy: Policy, now: datetime | None = None) -> datetime:
    """Now minus the ingest lag, rounded down to a bucket boundary."""
    now = now or datetime.now(timezone.utc)
    epoch = int(now.timestamp()) - policy.ingest_lag_s
    return datetime.fromtimestamp(epoch - epoch % policy.bucket_s, tz=timezone.utc)


def fetch(policy: Policy, now: datetime | None = None) -> Snapshot:
    end = window_end(policy, now)
    return parse(policy, end, es.search(build_query(policy, end)))
