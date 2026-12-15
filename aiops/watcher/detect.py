"""Detection and diagnosis: pure functions over plain data (no Elasticsearch,
no Kubernetes), so every rule is unit-tested.

Three layers decide whether something is wrong, per endpoint, from policy.yaml:

  critical_rule   endpoint marked critical: more than critical.max_5xx errors
                  in the short window. No sample-size requirement: one lost
                  write on a critical path matters even at 3 requests/minute.
  error_budget    SLO burn rate (error rate / error budget) above short_burn in
                  the short window AND above long_burn in the long window: the
                  multi-window burn-rate alert from Google's SRE workbook.
  latency_slo     p95 above the endpoint's limit in both windows.

A fourth, the anomaly model (Isolation Forest trained on the last hour of
15 s windows), only warns: unusual is not the same as harmful.

Then diagnose() picks the response:

  traffic surge (or autoscaler at max, CPU hot)  -> load problem: let the
      autoscaler work; when it is at its maximum, raise the maximum (SCALE_UP)
  stable version released recently, traffic normal -> bad release: ROLLBACK
  anything else -> ALERT a human; no automatic fix is known to be safe
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from sklearn.ensemble import IsolationForest

from .policy import Policy

# One time window for the anomaly model: (requests/s, 5xx share, p95 ms).
Window = tuple[float, float, float]


@dataclass
class Stats:
    requests: int = 0
    errors: int = 0
    p95_ms: float | None = None

    @property
    def error_rate(self) -> float:
        return self.errors / self.requests if self.requests else 0.0

    def as_dict(self) -> dict:
        return {"requests": self.requests, "errors": self.errors, "error_rate": round(self.error_rate, 4),
                "p95_ms": None if self.p95_ms is None else round(self.p95_ms, 2)}


@dataclass
class Snapshot:
    """What the logs say about the stable track, from metrics.fetch()."""
    end: str                                   # ISO time the windows end at
    short: dict[str, Stats]                    # per endpoint, short window
    long: dict[str, Stats]                     # per endpoint, long window
    current_rps: float                         # requests/s in the short window
    baseline_rps: float | None                 # usual requests/s (median of the baseline)
    baseline: list[Window] = field(default_factory=list)
    recent: list[Window] = field(default_factory=list)
    versions: dict[str, int] = field(default_factory=dict)   # versions seen in the short window

    @property
    def long_requests(self) -> int:
        return sum(s.requests for s in self.long.values())


@dataclass
class ClusterState:
    """The stable Deployment and its autoscaler, from kube.KubeClient.state()."""
    image: str
    release_age_s: float | None          # how long this version has been the stable one
    rollout_in_progress: bool
    previous_image: str | None           # what a rollback would go back to
    own_rollback: bool                   # this image is there because the watcher rolled back to it
    hpa_min: int
    hpa_max: int
    hpa_current: int
    cpu_pct: float | None
    cpu_target: float | None
    hpa_original_max: int | None = None  # set while the watcher has raised maxReplicas

    @property
    def version(self) -> str:
        return self.image.rsplit(":", 1)[-1] if ":" in self.image.rsplit("/", 1)[-1] else self.image

    def as_dict(self) -> dict:
        return {**self.__dict__, "version": self.version}


@dataclass
class Breach:
    layer: str          # critical_rule | error_budget | latency_slo
    endpoint: str
    detail: str

    def as_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class Decision:
    decision: str       # OK WARN HOLD ROLLBACK SCALE_UP SCALE_RESTORE ALERT NO_DATA
    reason: str
    target: dict = field(default_factory=dict)   # what an action would change

    ACTIONS = ("ROLLBACK", "SCALE_UP", "SCALE_RESTORE")

    @property
    def is_action(self) -> bool:
        return self.decision in self.ACTIONS


# ------------------------------------------------------------------- layers 1-2
def find_breaches(policy: Policy, snap: Snapshot) -> list[Breach]:
    out: list[Breach] = []
    for ep in sorted(set(snap.short) | set(snap.long)):
        rule = policy.rule(ep)
        s, l = snap.short.get(ep, Stats()), snap.long.get(ep, Stats())

        if rule.critical and s.errors > policy.critical_max_5xx:
            out.append(Breach("critical_rule", ep,
                              f"{ep}: {s.errors} failed of {s.requests} in {policy.short_s} s "
                              f"(critical endpoint, allowed {policy.critical_max_5xx})"))

        if l.requests < rule.min_requests or s.requests == 0:
            continue                      # too few requests to judge an SLO
        short_burn = s.error_rate / rule.error_budget
        long_burn = l.error_rate / rule.error_budget
        if short_burn >= policy.short_burn and long_burn >= policy.long_burn:
            out.append(Breach("error_budget", ep,
                              f"{ep}: 5xx {s.error_rate:.1%} now, {l.error_rate:.1%} over {policy.long_s // 60} min; "
                              f"SLO {rule.slo}% budget burning {short_burn:.0f}x / {long_burn:.0f}x"))

        limit = rule.latency_p95_ms
        if (limit is not None and s.p95_ms is not None and l.p95_ms is not None
                and s.p95_ms > limit and l.p95_ms > limit):
            out.append(Breach("latency_slo", ep,
                              f"{ep}: p95 {s.p95_ms:.0f} ms now, {l.p95_ms:.0f} ms over "
                              f"{policy.long_s // 60} min (limit {limit:.0f} ms)"))
    return out


# ---------------------------------------------------------------------- layer 3
def check_anomaly(policy: Policy, snap: Snapshot) -> dict:
    if not policy.anomaly_enabled:
        return {"flagged": False, "skipped": True, "detail": "disabled in policy"}
    if len(snap.baseline) < policy.anomaly_min_training_windows or not snap.recent:
        return {"flagged": False, "skipped": True,
                "detail": f"learning: {len(snap.baseline)}/{policy.anomaly_min_training_windows} windows of history"}
    train = np.array(snap.baseline, dtype=float)
    test = np.array(snap.recent, dtype=float)
    model = IsolationForest(n_estimators=200, contamination="auto", random_state=0).fit(train)
    flagged = model.predict(test) == -1
    median = np.median(train, axis=0)
    # Only the worse side counts, and only by a margin a user would notice.
    worse = ((test[:, 1] > median[1] + policy.anomaly_min_error_increase)
             | (test[:, 2] > median[2] + policy.anomaly_min_latency_increase_ms))
    share = float(np.mean(flagged & worse))
    return {"flagged": share >= policy.anomaly_share, "share": round(share, 3),
            "windows": len(snap.recent), "training_windows": len(snap.baseline),
            "detail": f"{share:.0%} of the last {len(snap.recent)} windows unusual "
                      f"(normal p95 ~{median[2]:.0f} ms, 5xx ~{median[1]:.1%}, {median[0]:.1f} req/s)"}


# --------------------------------------------------------------------- diagnose
def traffic_surge(policy: Policy, snap: Snapshot) -> bool:
    return bool(snap.baseline_rps) and snap.current_rps >= policy.surge_ratio * snap.baseline_rps


def diagnose(policy: Policy, breaches: list[Breach], anomaly: dict, snap: Snapshot,
             cluster: ClusterState, calm_for_s: float) -> Decision:
    if snap.long_requests == 0:
        return Decision("NO_DATA", f"no request logs from the stable pods in {policy.long_s} s: "
                                   f"logs are not reaching Elasticsearch (check Filebeat and Logstash)")

    surge = traffic_surge(policy, snap)
    traffic = (f"traffic {snap.current_rps:.1f} req/s vs usual "
               f"{snap.baseline_rps:.1f}" if snap.baseline_rps else f"traffic {snap.current_rps:.1f} req/s")

    if not breaches:
        if (cluster.hpa_original_max is not None and calm_for_s >= policy.restore_after_calm_min * 60
                and cluster.hpa_current <= cluster.hpa_original_max):
            return Decision("SCALE_RESTORE",
                            f"calm for {calm_for_s / 60:.0f} min: autoscaler maximum back to "
                            f"{cluster.hpa_original_max}", {"max_replicas": cluster.hpa_original_max})
        if anomaly.get("flagged"):
            return Decision("WARN", f"anomaly model: {anomaly['detail']}; no SLO broken, so no action")
        return Decision("OK", f"all SLOs met; {traffic}")

    what = "; ".join(b.detail for b in breaches)
    if cluster.rollout_in_progress:
        return Decision("HOLD", f"{what}. A rollout is in progress: judging again once it settles")

    saturated = cluster.hpa_current >= cluster.hpa_max and (
        cluster.cpu_pct is None or cluster.cpu_target is None or cluster.cpu_pct >= cluster.cpu_target)
    recent = cluster.release_age_s is not None and cluster.release_age_s <= policy.release_window_min * 60

    # Load first: if traffic itself changed, rolling back good code would not help.
    if surge or (saturated and not recent):
        why = f"{what}. Load problem: {traffic}, {cluster.hpa_current}/{cluster.hpa_max} pods"
        if cluster.cpu_pct is not None:
            why += f", CPU {cluster.cpu_pct:.0f}% of request"
        if cluster.hpa_current < cluster.hpa_max:
            return Decision("HOLD", f"{why}. The autoscaler is adding pods")
        if not policy.scale_enabled:
            return Decision("ALERT", f"{why}. Autoscaler at its maximum; scaling disabled in policy")
        if cluster.hpa_max >= policy.scale_ceiling:
            return Decision("ALERT", f"{why}. Already at the ceiling of {policy.scale_ceiling} pods: needs a human")
        new_max = min(cluster.hpa_max + policy.scale_step, policy.scale_ceiling)
        return Decision("SCALE_UP", f"{why}. Raising the autoscaler maximum {cluster.hpa_max} -> {new_max}",
                        {"max_replicas": new_max, "original_max": cluster.hpa_original_max or cluster.hpa_max})

    age = "unknown" if cluster.release_age_s is None else f"{cluster.release_age_s / 60:.0f} min"
    if recent:
        why = f"{what}. Bad release: {cluster.version} live for {age}, traffic normal ({traffic})"
        if cluster.own_rollback:
            return Decision("ALERT", f"{why}, but this version is the watcher's own rollback: needs a human")
        if not policy.rollback_enabled:
            return Decision("ALERT", f"{why}; rollback disabled in policy")
        if not cluster.previous_image:
            return Decision("ALERT", f"{why}; no earlier version to roll back to")
        return Decision("ROLLBACK", f"{why}. Rolling back to {cluster.previous_image.rsplit(':', 1)[-1]}",
                        {"from_image": cluster.image, "to_image": cluster.previous_image})

    return Decision("ALERT", f"{what}. Not a load surge ({traffic}) and {cluster.version} has been live "
                             f"for {age} (> {policy.release_window_min:.0f} min): no safe automatic fix")
