"""Load and validate policy.yaml.

Strict on purpose: an unknown key (a typo such as `lantency_p95_ms`) or an
impossible value raises PolicyError, so a bad policy fails the image's tests
in Jenkins rather than silently weakening the watcher in production.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).with_name("policy.yaml")


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class EndpointRule:
    slo: float                      # % of requests that must not be 5xx
    latency_p95_ms: float | None    # None: latency not judged
    critical: bool
    min_requests: int

    @property
    def error_budget(self) -> float:
        """Share of requests allowed to fail, e.g. 0.005 for a 99.5% SLO."""
        return 1 - self.slo / 100


@dataclass(frozen=True)
class Policy:
    check_interval_s: int
    ingest_lag_s: int
    bucket_s: int
    short_s: int
    long_s: int
    baseline_min: int
    default: EndpointRule
    endpoints: dict[str, EndpointRule]
    critical_max_5xx: int
    short_burn: float
    long_burn: float
    anomaly_enabled: bool
    anomaly_latency_endpoint: str
    anomaly_min_training_windows: int
    anomaly_recent_windows: int
    anomaly_share: float
    anomaly_min_latency_increase_ms: float
    anomaly_min_error_increase: float
    release_window_min: float
    surge_ratio: float
    slow_observation_s: float
    dry_run: bool
    cooldown_s: int
    max_actions_per_hour: int
    rollback_enabled: bool
    scale_enabled: bool
    scale_step: int
    scale_ceiling: int
    restore_after_calm_min: float

    def rule(self, endpoint: str) -> EndpointRule:
        return self.endpoints.get(endpoint, self.default)


# --------------------------------------------------------------------- helpers
def _section(data: dict, key: str, allowed: set[str], where: str = "") -> dict:
    value = data.get(key)
    if not isinstance(value, dict):
        raise PolicyError(f"{where}{key}: must be a mapping")
    unknown = set(value) - allowed
    if unknown:
        raise PolicyError(f"{where}{key}: unknown keys {sorted(unknown)} (allowed: {sorted(allowed)})")
    return value


def _num(data: dict, key: str, where: str, lo: float, hi: float = float("inf"),
         integer: bool = False, default=None):
    value = data.get(key, default)
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyError(f"{where}{key}: must be a number, got {value!r}")
    if integer and int(value) != value:
        raise PolicyError(f"{where}{key}: must be a whole number, got {value!r}")
    if not lo <= value <= hi:
        raise PolicyError(f"{where}{key}: {value} is outside [{lo}, {hi}]")
    return int(value) if integer else float(value)


def _bool(data: dict, key: str, where: str, default=None) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise PolicyError(f"{where}{key}: must be true or false, got {value!r}")
    return value


RULE_KEYS = {"slo", "latency_p95_ms", "critical", "min_requests"}


def _rule(data: dict, where: str, base: EndpointRule | None) -> EndpointRule:
    if not isinstance(data, dict):
        raise PolicyError(f"{where}: must be a mapping")
    unknown = set(data) - RULE_KEYS
    if unknown:
        raise PolicyError(f"{where}: unknown keys {sorted(unknown)} (allowed: {sorted(RULE_KEYS)})")
    merged = {**(base.__dict__ if base else {}), **data}
    if base is None and set(RULE_KEYS) - set(data):
        raise PolicyError(f"{where}: needs {sorted(RULE_KEYS - set(data))}")
    latency = merged.get("latency_p95_ms")
    if latency is not None:
        latency = _num(merged, "latency_p95_ms", f"{where}.", 1, 60_000)
    return EndpointRule(
        slo=_num(merged, "slo", f"{where}.", 50, 99.999),
        latency_p95_ms=latency,
        critical=_bool(merged, "critical", f"{where}."),
        min_requests=_num(merged, "min_requests", f"{where}.", 1, 1_000_000, integer=True),
    )


# ------------------------------------------------------------------------ load
def parse(data: dict) -> Policy:
    if not isinstance(data, dict):
        raise PolicyError("policy must be a mapping")
    top = {"check_interval_s", "ingest_lag_s", "windows", "defaults", "endpoints", "critical",
           "error_budget", "anomaly", "diagnosis", "actions"}
    unknown = set(data) - top
    if unknown:
        raise PolicyError(f"unknown top-level keys {sorted(unknown)}")

    win = _section(data, "windows", {"bucket_s", "short_s", "long_s", "baseline_min"})
    bucket = _num(win, "bucket_s", "windows.", 5, 300, integer=True)
    short = _num(win, "short_s", "windows.", bucket, 3600, integer=True)
    long_ = _num(win, "long_s", "windows.", short, 6 * 3600, integer=True)
    for name, value in (("short_s", short), ("long_s", long_)):
        if value % bucket:
            raise PolicyError(f"windows.{name}: {value} must be a multiple of bucket_s ({bucket})")

    default = _rule(data.get("defaults"), "defaults", None)
    eps = data.get("endpoints")
    if not isinstance(eps, dict) or not eps:
        raise PolicyError("endpoints: must list at least one endpoint")
    endpoints = {}
    for path, rule in eps.items():
        if not isinstance(path, str) or not path.startswith("/"):
            raise PolicyError(f"endpoints: {path!r} must be a path starting with /")
        endpoints[path] = _rule(rule, f"endpoints.{path}", default)

    crit = _section(data, "critical", {"max_5xx"})
    budget = _section(data, "error_budget", {"short_burn", "long_burn"})
    anomaly = _section(data, "anomaly", {"enabled", "latency_endpoint", "min_training_windows",
                                         "recent_windows", "share", "min_latency_increase_ms",
                                         "min_error_increase"})
    latency_ep = anomaly.get("latency_endpoint")
    if not isinstance(latency_ep, str) or not latency_ep.startswith("/"):
        raise PolicyError("anomaly.latency_endpoint: must be a path starting with /")
    diag = _section(data, "diagnosis", {"release_window_min", "surge_ratio", "slow_observation_s"})
    act = _section(data, "actions", {"dry_run", "cooldown_s", "max_per_hour", "rollback", "scale"})
    rollback = _section(act, "rollback", {"enabled"}, "actions.")
    scale = _section(act, "scale", {"enabled", "step", "ceiling", "restore_after_calm_min"}, "actions.")

    recent = _num(anomaly, "recent_windows", "anomaly.", 1, 100, integer=True)
    if recent * bucket > long_:
        raise PolicyError("anomaly.recent_windows: must fit inside windows.long_s")
    short_burn = _num(budget, "short_burn", "error_budget.", 1, 1000)
    long_burn = _num(budget, "long_burn", "error_budget.", 1, 1000)
    if long_burn > short_burn:
        raise PolicyError("error_budget: long_burn must not exceed short_burn")

    dry_run = _bool(act, "dry_run", "actions.")
    if os.getenv("WATCHER_DRY_RUN", "").lower() in ("1", "true", "yes"):
        dry_run = True                       # an operator can force it without a rebuild

    return Policy(
        check_interval_s=_num(data, "check_interval_s", "", 5, 3600, integer=True),
        ingest_lag_s=_num(data, "ingest_lag_s", "", 0, 300, integer=True),
        bucket_s=bucket, short_s=short, long_s=long_,
        baseline_min=_num(win, "baseline_min", "windows.", 5, 24 * 60, integer=True),
        default=default, endpoints=endpoints,
        critical_max_5xx=_num(crit, "max_5xx", "critical.", 0, 1_000_000, integer=True),
        short_burn=short_burn, long_burn=long_burn,
        anomaly_enabled=_bool(anomaly, "enabled", "anomaly."),
        anomaly_latency_endpoint=latency_ep,
        anomaly_min_training_windows=_num(anomaly, "min_training_windows", "anomaly.", 5, 100_000, integer=True),
        anomaly_recent_windows=recent,
        anomaly_share=_num(anomaly, "share", "anomaly.", 0.01, 1),
        anomaly_min_latency_increase_ms=_num(anomaly, "min_latency_increase_ms", "anomaly.", 0, 60_000),
        anomaly_min_error_increase=_num(anomaly, "min_error_increase", "anomaly.", 0, 1),
        release_window_min=_num(diag, "release_window_min", "diagnosis.", 1, 7 * 24 * 60),
        surge_ratio=_num(diag, "surge_ratio", "diagnosis.", 1.05, 100),
        slow_observation_s=_num(diag, "slow_observation_s", "diagnosis.", 0.5, 120),
        dry_run=dry_run,
        cooldown_s=_num(act, "cooldown_s", "actions.", 0, 24 * 3600, integer=True),
        max_actions_per_hour=_num(act, "max_per_hour", "actions.", 1, 60, integer=True),
        rollback_enabled=_bool(rollback, "enabled", "actions.rollback."),
        scale_enabled=_bool(scale, "enabled", "actions.scale."),
        scale_step=_num(scale, "step", "actions.scale.", 1, 50, integer=True),
        scale_ceiling=_num(scale, "ceiling", "actions.scale.", 1, 500, integer=True),
        restore_after_calm_min=_num(scale, "restore_after_calm_min", "actions.scale.", 1, 24 * 60),
    )


def load(path: str | Path | None = None) -> Policy:
    path = Path(path or os.getenv("POLICY_PATH") or DEFAULT_PATH)
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise PolicyError(f"{path}: not valid YAML: {exc}") from exc
    return parse(data)


def as_dict(policy: Policy) -> dict:
    """For GET /policy and the ChatOps bot."""
    out = dict(policy.__dict__)
    out["default"] = policy.default.__dict__
    out["endpoints"] = {k: v.__dict__ for k, v in policy.endpoints.items()}
    return out
