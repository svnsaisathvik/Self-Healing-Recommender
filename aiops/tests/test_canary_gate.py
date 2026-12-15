"""Canary gate: decision rules on synthetic traffic, and the /evaluate endpoint."""
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient

from canary_gate import analysis, main
from canary_gate.analysis import TrackSample, decide

RNG = np.random.default_rng(0)


def sample(n=300, latency=3.0, spread=0.5, error_rate=0.0, extra_ms=0.0) -> TrackSample:
    """n requests; about 70% hit /recommend (latency recorded)."""
    statuses = [500 if RNG.random() < error_rate else 200 for _ in range(n)]
    lat = RNG.normal(latency, spread, int(n * 0.7)).clip(0.5) + extra_ms
    return TrackSample(statuses=statuses, latencies_ms=lat.tolist())


def windows(k=40, p50=3.0, p95=3.8, err=0.0, noise=0.2):
    return [(err, p50 + RNG.normal(0, noise), p95 + RNG.normal(0, noise)) for _ in range(k)]


def test_healthy_canary_is_promoted():
    r = decide(sample(), sample(600), windows(8), windows(200), elapsed_s=130)
    assert r["decision"] == "PROMOTE", r["reason"]
    assert not any(c["failed"] for c in r["checks"].values())


def test_error_spike_aborts():
    r = decide(sample(error_rate=0.2), sample(600), windows(8, err=0.2), windows(200), elapsed_s=130)
    assert r["decision"] == "ABORT"
    assert r["checks"]["error_rate"]["failed"]
    assert "error_rate" in r["reason"]


def test_a_few_errors_like_stable_are_not_a_regression():
    r = decide(sample(error_rate=0.01), sample(600, error_rate=0.01), windows(8), windows(200), elapsed_s=130)
    assert r["decision"] == "PROMOTE", r["reason"]


def test_latency_spike_aborts():
    r = decide(sample(extra_ms=200), sample(600), windows(8, p50=203, p95=204), windows(200), elapsed_s=130)
    assert r["decision"] == "ABORT"
    assert r["checks"]["latency_p95"]["failed"]


def test_faster_canary_is_promoted():
    # e.g. a performance fix: very different distribution, but better.
    r = decide(sample(latency=3.0), sample(600, latency=70, spread=10), windows(8),
               windows(200, p50=70, p95=90), elapsed_s=130)
    assert r["decision"] == "PROMOTE", r["reason"]


def test_subtle_shift_needs_ks_and_isolation_forest_together():
    canary = sample(latency=5.0)                       # +2 ms: under the p95 limit
    stable = sample(600)
    shifted = windows(8, p50=5.0, p95=5.8)
    r = decide(canary, stable, shifted, windows(200), elapsed_s=130)
    assert not r["checks"]["latency_p95"]["failed"]
    assert r["checks"]["ks_test"]["failed"] and r["checks"]["isolation_forest"]["failed"]
    assert r["decision"] == "ABORT"
    # Without stable history the forest is skipped, and KS alone does not abort.
    r = decide(canary, stable, shifted, [], elapsed_s=130)
    assert r["checks"]["isolation_forest"].get("skipped")
    assert r["decision"] == "PROMOTE"


def test_waits_for_the_minimum_window():
    r = decide(sample(), sample(600), [], [], elapsed_s=60)
    assert r["decision"] == "WAIT"


def test_waits_for_enough_canary_requests_then_gives_up():
    few = sample(n=10)
    assert decide(few, sample(600), [], [], elapsed_s=200)["decision"] == "WAIT"
    r = decide(few, sample(600), [], [], elapsed_s=analysis.MAX_WAIT_S + 1)
    assert r["decision"] == "ABORT" and "not enough traffic" in r["reason"]


def test_no_logs_at_all_aborts_early_and_says_why():
    empty = TrackSample()
    assert decide(empty, empty, [], [], elapsed_s=60)["decision"] == "WAIT"
    r = decide(empty, empty, [], [], elapsed_s=analysis.MIN_WINDOW_S + 1)
    assert r["decision"] == "ABORT" and "not reaching Elasticsearch" in r["reason"]


# ------------------------------------------------------------------ endpoint
def _doc(track, status=200, ep="/recommend", latency=3.0, ts=None, version="build-9"):
    return {"@timestamp": ts or "2026-12-15T12:00:30.000Z",
            "app": {"track": track, "version": version if track == "canary" else "build-8",
                    "commit": "abc1234", "status": status, "ep": ep, "latency_ms": latency}}


@pytest.fixture
def client(monkeypatch):
    events = []
    monkeypatch.setattr(main.es, "write_event", lambda *a, **kw: events.append((a, kw)))
    monkeypatch.setattr(main, "baseline_windows", lambda since: [])
    c = TestClient(main.app)
    c.events = events
    return c


def test_evaluate_promotes_and_records_the_verdict(client, monkeypatch):
    docs = [_doc("canary") for _ in range(80)] + [_doc("stable") for _ in range(160)]
    monkeypatch.setattr(main, "fetch_requests", lambda v, s, u: docs)
    since = (datetime.now(timezone.utc) - timedelta(seconds=150)).isoformat()
    r = client.post("/evaluate", json={"version": "build-9", "since": since}).json()
    assert r["decision"] == "PROMOTE"
    assert r["stable_version"] == "build-8" and r["commit"] == "abc1234"
    assert len(client.events) == 1 and client.events[0][1]["decision"] == "PROMOTE"


def test_evaluate_wait_records_nothing(client, monkeypatch):
    monkeypatch.setattr(main, "fetch_requests", lambda v, s, u: [])
    since = datetime.now(timezone.utc).isoformat()
    assert client.post("/evaluate", json={"version": "build-9", "since": since}).json()["decision"] == "WAIT"
    assert client.events == []


def test_evaluate_reports_elasticsearch_outage(client, monkeypatch):
    def boom(*a):
        raise main.es.ElasticsearchError("connection refused")
    monkeypatch.setattr(main, "fetch_requests", boom)
    since = datetime.now(timezone.utc).isoformat()
    assert client.post("/evaluate", json={"version": "build-9", "since": since}).status_code == 503


def test_canary_windows_group_by_15_seconds():
    docs = ([_doc("canary", ts=f"2026-12-15T12:00:0{i}.000Z") for i in range(6)]
            + [_doc("canary", status=500, ts=f"2026-12-15T12:00:2{i}.000Z") for i in range(6)]
            + [_doc("stable")])
    w = main.canary_windows(docs)
    assert len(w) == 2 and w[0][0] == 0.0 and w[1][0] == 1.0
