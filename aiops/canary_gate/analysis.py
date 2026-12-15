"""Canary analysis: is the new build (canary) worse than the current one (stable)?

Pure functions over plain numbers, so they can be unit-tested without
Elasticsearch. main.py fetches the data and calls `decide`.

Four checks, all comparing canary with stable, and all one-sided: a canary
that is *faster* or has *fewer* errors never fails (a performance fix must be
promotable).

  error_rate    5xx share of canary requests is higher than stable's by more
                than ERROR_RATE_MARGIN, and a binomial test says that is not
                chance (p < ALPHA).
  latency_p95   canary p95 of /recommend exceeds stable p95 by more than
                LATENCY_RATIO x and LATENCY_MIN_DELTA_MS.
  ks_test       Kolmogorov-Smirnov test: canary latencies are shifted upwards
                as a whole distribution (p < ALPHA and median ratio > KS_MEDIAN_RATIO).
  isolation_forest
                an Isolation Forest trained on recent stable time windows
                (error rate, p50, p95 per window) flags most canary windows as
                anomalies on the worse side.

Decision: ABORT if error_rate or latency_p95 fails (clear user-visible harm),
or if ks_test and isolation_forest both fail (subtler but consistent shift).
Otherwise PROMOTE. WAIT while the window is shorter than MIN_WINDOW_S or the
canary has fewer than MIN_SAMPLES requests; after MAX_WAIT_S without enough
canary traffic, ABORT (an unobserved build is not promoted). No stable logs at
all after MIN_WINDOW_S: ABORT at once, the log pipeline is down.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

import numpy as np
from scipy import stats
from sklearn.ensemble import IsolationForest


def _env(name: str, default: float) -> float:
    return float(os.getenv(name, default))


MIN_WINDOW_S = _env("GATE_MIN_WINDOW_S", 120)
MAX_WAIT_S = _env("GATE_MAX_WAIT_S", 300)
MIN_SAMPLES = int(_env("GATE_MIN_SAMPLES", 50))
ALPHA = _env("GATE_ALPHA", 0.01)
ERROR_RATE_MARGIN = _env("GATE_ERROR_RATE_MARGIN", 0.02)
LATENCY_RATIO = _env("GATE_LATENCY_RATIO", 1.5)
LATENCY_MIN_DELTA_MS = _env("GATE_LATENCY_MIN_DELTA_MS", 25)
KS_MEDIAN_RATIO = _env("GATE_KS_MEDIAN_RATIO", 1.2)
IF_MIN_TRAINING_WINDOWS = int(_env("GATE_IF_MIN_TRAINING_WINDOWS", 20))
IF_ANOMALY_SHARE = _env("GATE_IF_ANOMALY_SHARE", 0.5)


@dataclass
class TrackSample:
    """Requests of one track (canary or stable) in the analysis window."""
    statuses: list[int] = field(default_factory=list)     # every endpoint
    latencies_ms: list[float] = field(default_factory=list)  # /recommend only

    @property
    def n(self) -> int:
        return len(self.statuses)

    @property
    def errors(self) -> int:
        return sum(1 for s in self.statuses if s >= 500)

    @property
    def error_rate(self) -> float:
        return self.errors / self.n if self.n else 0.0

    def percentile(self, q: float) -> float | None:
        return float(np.percentile(self.latencies_ms, q)) if self.latencies_ms else None

    def summary(self) -> dict:
        p50, p95 = self.percentile(50), self.percentile(95)
        return {"requests": self.n, "errors": self.errors, "error_rate": round(self.error_rate, 4),
                "p50_ms": None if p50 is None else round(p50, 2),
                "p95_ms": None if p95 is None else round(p95, 2)}


# A time window's features for the Isolation Forest: [error rate, p50 ms, p95 ms].
Window = tuple[float, float, float]


def check_error_rate(canary: TrackSample, stable: TrackSample) -> dict:
    baseline = max(stable.error_rate, 0.001)         # a perfect stable still allows rare errors
    p = stats.binomtest(canary.errors, canary.n, baseline, alternative="greater").pvalue if canary.n else 1.0
    failed = canary.error_rate > stable.error_rate + ERROR_RATE_MARGIN and p < ALPHA
    return {"failed": bool(failed), "canary": round(canary.error_rate, 4),
            "stable": round(stable.error_rate, 4), "p_value": float(p),
            "detail": f"5xx {canary.error_rate:.1%} vs {stable.error_rate:.1%} (p={p:.2g})"}


def check_latency_p95(canary: TrackSample, stable: TrackSample) -> dict:
    c, s = canary.percentile(95), stable.percentile(95)
    if c is None or s is None:
        return {"failed": False, "skipped": True, "detail": "no /recommend latencies"}
    limit = max(s * LATENCY_RATIO, s + LATENCY_MIN_DELTA_MS)
    return {"failed": c > limit, "canary_ms": round(c, 2), "stable_ms": round(s, 2),
            "limit_ms": round(limit, 2), "detail": f"p95 {c:.1f} ms vs {s:.1f} ms (limit {limit:.1f} ms)"}


def check_ks(canary: TrackSample, stable: TrackSample) -> dict:
    if len(canary.latencies_ms) < 20 or len(stable.latencies_ms) < 20:
        return {"failed": False, "skipped": True, "detail": "too few latencies for KS"}
    # alternative="less": the canary's CDF lies below stable's, i.e. canary is slower.
    res = stats.ks_2samp(canary.latencies_ms, stable.latencies_ms, alternative="less")
    ratio = float(np.median(canary.latencies_ms) / max(np.median(stable.latencies_ms), 1e-6))
    failed = res.pvalue < ALPHA and ratio > KS_MEDIAN_RATIO
    return {"failed": bool(failed), "statistic": round(float(res.statistic), 4), "p_value": float(res.pvalue),
            "median_ratio": round(ratio, 3),
            "detail": f"KS D={res.statistic:.2f} p={res.pvalue:.2g}, median x{ratio:.2f}"}


def check_isolation_forest(canary_windows: list[Window], baseline_windows: list[Window]) -> dict:
    if len(baseline_windows) < IF_MIN_TRAINING_WINDOWS or not canary_windows:
        return {"failed": False, "skipped": True,
                "detail": f"needs {IF_MIN_TRAINING_WINDOWS} stable windows of history, has {len(baseline_windows)}"}
    train = np.array(baseline_windows, dtype=float)
    test = np.array(canary_windows, dtype=float)
    model = IsolationForest(n_estimators=200, contamination="auto", random_state=0).fit(train)
    flagged = model.predict(test) == -1
    # Only anomalies on the worse side count: more errors or slower than usual.
    median = np.median(train, axis=0)
    worse = (test[:, 0] > median[0]) | (test[:, 2] > median[2])
    share = float(np.mean(flagged & worse))
    return {"failed": share >= IF_ANOMALY_SHARE, "anomaly_share": round(share, 3),
            "windows": len(canary_windows), "training_windows": len(baseline_windows),
            "detail": f"{share:.0%} of {len(canary_windows)} canary windows anomalous"}


def decide(canary: TrackSample, stable: TrackSample, canary_windows: list[Window],
           baseline_windows: list[Window], elapsed_s: float) -> dict:
    """Return {"decision": PROMOTE|ABORT|WAIT, "reason": ..., "checks": {...}}."""
    base = {"elapsed_s": round(elapsed_s, 1), "canary": canary.summary(), "stable": stable.summary()}

    # Stable always has traffic (traffic-gen), so no stable logs at all after the
    # minimum window means the logs are not arriving, not that users are absent.
    if stable.n == 0 and elapsed_s >= MIN_WINDOW_S:
        return {**base, "decision": "ABORT", "checks": {},
                "reason": f"no request logs from stable or canary in {elapsed_s:.0f} s: logs are not "
                          f"reaching Elasticsearch (check Filebeat and Logstash)"}

    enough = canary.n >= MIN_SAMPLES and stable.n >= MIN_SAMPLES
    if elapsed_s < MIN_WINDOW_S or not enough:
        if elapsed_s >= MAX_WAIT_S:
            return {**base, "decision": "ABORT", "checks": {},
                    "reason": f"not enough traffic after {elapsed_s:.0f} s "
                              f"(canary {canary.n}, stable {stable.n}, need {MIN_SAMPLES} each)"}
        return {**base, "decision": "WAIT", "checks": {},
                "reason": f"observing: {elapsed_s:.0f}/{MIN_WINDOW_S:.0f} s, "
                          f"canary {canary.n}/{MIN_SAMPLES} requests"}

    checks = {
        "error_rate": check_error_rate(canary, stable),
        "latency_p95": check_latency_p95(canary, stable),
        "ks_test": check_ks(canary, stable),
        "isolation_forest": check_isolation_forest(canary_windows, baseline_windows),
    }
    hard = [k for k in ("error_rate", "latency_p95") if checks[k]["failed"]]
    soft = checks["ks_test"]["failed"] and checks["isolation_forest"]["failed"]
    if hard or soft:
        failed = hard or ["ks_test", "isolation_forest"]
        reason = "; ".join(f"{k}: {checks[k]['detail']}" for k in failed)
        return {**base, "decision": "ABORT", "checks": checks, "reason": reason}
    return {**base, "decision": "PROMOTE", "checks": checks,
            "reason": f"no regression: {checks['error_rate']['detail']}; {checks['latency_p95']['detail']}"}
