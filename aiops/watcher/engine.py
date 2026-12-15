"""One watcher check (tick): metrics -> layers -> diagnosis -> guards -> act -> record.

Guards around every action (ROLLBACK, SCALE_UP, SCALE_RESTORE):
  platform      no ROLLBACK while the windows include a time when the watcher
                itself could not observe the platform (Kubernetes API or
                Elasticsearch failing or slower than slow_observation_s): then
                the whole laptop was struggling and slow requests say nothing
                about the release (seen live: a 2-minute host stall made build-7
                look slow and it was rolled back although it was healthy)
  cooldown      no new action until cooldown_s after the last one, so the
                previous action's effect has time to show in the logs
  hourly cap    more than max_per_hour actions means something is fighting
                the watcher: stop acting and ALERT a human
  dry run       decide and record "would have", change nothing

Decisions written to the aiops-events index (the Kibana timeline):
  every action (or dry-run action); ALERT / WARN / HOLD / NO_DATA / ERROR
  at most once per cooldown_s for the same problem; RECOVERED when trouble ends.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable, Protocol

from common.jsonlog import log

from . import detect
from .detect import ClusterState, Decision, Snapshot
from .policy import Policy

TROUBLE = {"HOLD", "ROLLBACK", "SCALE_UP", "ALERT", "NO_DATA"}
DEDUPED = {"ALERT", "WARN", "HOLD", "NO_DATA", "ERROR"}


class Kube(Protocol):
    def state(self) -> ClusterState: ...
    def rollback(self, from_image: str, to_image: str, reason: str) -> None: ...
    def set_max_replicas(self, max_replicas: int, original_max: int | None) -> None: ...


class Watcher:
    def __init__(self, policy: Policy, fetch: Callable[[Policy], Snapshot], kube: Kube,
                 write_event: Callable[..., object], clock: Callable[[], float] = time.time,
                 timer: Callable[[], float] = time.monotonic):
        self.policy, self.fetch, self.kube, self.write_event, self.clock = policy, fetch, kube, write_event, clock
        self.timer = timer                          # measures how long observing takes
        self.platform_trouble_at: float | None = None
        self.lock = threading.Lock()
        self.last: dict | None = None
        self.history: deque[dict] = deque(maxlen=200)
        self.actions: deque[float] = deque()       # times of recent actions (hourly cap)
        self.calm_since: float | None = None
        self.in_trouble = False
        self.last_written: dict[str, float] = {}     # dedupe key -> time

    # ------------------------------------------------------------------ guards
    def _guard(self, now: float) -> tuple[str, str] | None:
        """(decision, why) if an action must not run now, else None."""
        while self.actions and now - self.actions[0] > 3600:
            self.actions.popleft()
        if self.actions and now - self.actions[-1] < self.policy.cooldown_s:
            left = self.policy.cooldown_s - (now - self.actions[-1])
            return "HOLD", f"cooldown after the last action ({left:.0f} s left)"
        if len(self.actions) >= self.policy.max_actions_per_hour:
            return "ALERT", (f"{len(self.actions)} actions in the last hour (limit "
                             f"{self.policy.max_actions_per_hour}): something keeps undoing them, needs a human")
        return None

    def _execute(self, d: Decision) -> None:
        if d.decision == "ROLLBACK":
            self.kube.rollback(d.target["from_image"], d.target["to_image"], d.reason)
        elif d.decision == "SCALE_UP":
            self.kube.set_max_replicas(d.target["max_replicas"], d.target["original_max"])
        elif d.decision == "SCALE_RESTORE":
            self.kube.set_max_replicas(d.target["max_replicas"], None)

    # -------------------------------------------------------------------- tick
    def tick(self) -> dict:
        with self.lock:
            now = self.clock()
            stamp = datetime.fromtimestamp(now, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            started = self.timer()
            try:
                snap = self.fetch(self.policy)
                cluster = self.kube.state()
            except Exception as exc:          # ES or API server unreachable: report, never act blind
                self.platform_trouble_at = now
                result = {"ts": stamp, "decision": "ERROR", "reason": f"cannot observe: {exc}"}
                self._finish(result, now)
                return result
            observe_s = self.timer() - started
            if observe_s > self.policy.slow_observation_s:
                self.platform_trouble_at = now

            breaches = detect.find_breaches(self.policy, snap)
            anomaly = detect.check_anomaly(self.policy, snap)
            calm = not breaches and snap.long_requests > 0 and not detect.traffic_surge(self.policy, snap)
            self.calm_since = (self.calm_since or now) if calm else None
            d = detect.diagnose(self.policy, breaches, anomaly, snap, cluster,
                                calm_for_s=now - self.calm_since if self.calm_since else 0.0)

            executed, intended = False, None
            since_action = now - self.actions[-1] if self.actions else None
            trouble_age = None if self.platform_trouble_at is None else now - self.platform_trouble_at
            window = self.policy.long_s + self.policy.ingest_lag_s
            if d.decision == "ROLLBACK" and trouble_age is not None and trouble_age < window:
                intended = d.decision
                d = Decision("HOLD", "; ".join(b.detail for b in breaches)
                             + f". Would roll back {cluster.version}, but {trouble_age:.0f} s ago the platform itself "
                               f"was degraded (the watcher could not observe it in time): these slow or failed "
                               f"requests may come from the machine, not the release. Judging again once the "
                               f"windows cover only healthy time ({window - trouble_age:.0f} s)", d.target)
            elif (d.decision == "ALERT" and breaches and since_action is not None
                    and since_action < self.policy.cooldown_s):
                # The windows still hold logs from before the last action (e.g. the
                # rolled-back pods' errors): judging them now would blame the
                # restored version. Wait for the action's effect first.
                d = Decision("HOLD", "; ".join(b.detail for b in breaches)
                             + f". Last action {since_action:.0f} s ago: the windows still include the time "
                               f"before it, judging again after the cooldown "
                               f"({self.policy.cooldown_s - since_action:.0f} s left)")
            elif d.is_action:
                blocked = self._guard(now)
                if blocked:
                    intended = d.decision
                    d = Decision(blocked[0], f"would {d.decision}: {d.reason}. Not acting: {blocked[1]}", d.target)
                elif self.policy.dry_run:
                    self.actions.append(now)
                else:
                    try:
                        self._execute(d)
                        executed = True
                        self.actions.append(now)
                    except Exception as exc:
                        intended = d.decision
                        d = Decision("ALERT", f"tried to {d.decision} but failed: {exc}. {d.reason}", d.target)

            result = {
                "ts": stamp, "decision": d.decision, "reason": d.reason,
                "intended": intended, "executed": executed, "dry_run": self.policy.dry_run and d.is_action,
                "target": d.target,
                "triggered_by": sorted({b.layer for b in breaches}),
                "breaches": [b.as_dict() for b in breaches],
                "anomaly": anomaly,
                "traffic": {"current_rps": snap.current_rps, "baseline_rps": snap.baseline_rps,
                            "surge": detect.traffic_surge(self.policy, snap)},
                "endpoints": {ep: {"short": snap.short.get(ep, detect.Stats()).as_dict(),
                                   "long": snap.long.get(ep, detect.Stats()).as_dict()}
                              for ep in sorted(set(snap.short) | set(snap.long))},
                "versions": snap.versions, "window_end": snap.end,
                "cluster": cluster.as_dict(),
                "calm_for_s": round(now - self.calm_since) if self.calm_since else 0,
                "observe_s": round(observe_s, 3),
                "platform_trouble_s_ago": None if trouble_age is None else round(trouble_age),
            }
            self._finish(result, now)
            return result

    # ------------------------------------------------------------------ record
    def _finish(self, result: dict, now: float) -> None:
        self.last = result
        self.history.append(result)
        log("watch", decision=result["decision"], reason=result["reason"],
            executed=result.get("executed"), triggered_by=result.get("triggered_by"))

        decision = result["decision"]
        trouble = decision in TROUBLE
        if decision in Decision.ACTIONS:
            self._write(result)
        elif decision in DEDUPED:
            key = decision + "|" + ",".join(sorted(f"{b['layer']}:{b['endpoint']}" for b in result.get("breaches", [])))
            if now - self.last_written.get(key, float("-inf")) >= self.policy.cooldown_s:
                self.last_written[key] = now
                self._write(result)
        if self.in_trouble and not trouble and decision != "ERROR":
            self._write({**result, "decision": "RECOVERED",
                         "reason": f"SLOs met again. Now: {result['decision']}, {result['reason']}"})
            self.last_written.clear()
        if decision != "ERROR":
            self.in_trouble = trouble

    def _write(self, result: dict) -> None:
        cluster = result.get("cluster", {})
        main = result.get("endpoints", {}).get(self.policy.anomaly_latency_endpoint, {}).get("long", {})
        total = sum(e["long"]["requests"] for e in result.get("endpoints", {}).values())
        errors = sum(e["long"]["errors"] for e in result.get("endpoints", {}).values())
        try:
            self.write_event(
                "watcher", result["decision"].lower(),
                decision=result["decision"], reason=result["reason"],
                version=cluster.get("version"), stable_version=cluster.get("version"),
                executed=result.get("executed", False), dry_run=result.get("dry_run", False),
                intended=result.get("intended"),
                triggered_by=result.get("triggered_by", []),
                failed_checks=[f"{b['layer']}:{b['endpoint']}" for b in result.get("breaches", [])],
                target=result.get("target") or {},
                traffic=result.get("traffic", {}),
                hpa={"current": cluster.get("hpa_current"), "max": cluster.get("hpa_max"),
                     "cpu_pct": cluster.get("cpu_pct")},
                stable={"requests": total, "errors": errors,
                        "error_rate": round(errors / total, 4) if total else 0.0,
                        "p95_ms": main.get("p95_ms")},
            )
        except Exception as exc:              # the decision stands even if the timeline misses it
            log("event_write_failed", error=str(exc))

    # -------------------------------------------------------------------- loop
    def run_forever(self, stop: threading.Event) -> None:
        log("watcher_started", interval_s=self.policy.check_interval_s, dry_run=self.policy.dry_run)
        while not stop.is_set():
            try:
                self.tick()
            except Exception as exc:          # a bug in one tick must not kill the loop
                log("tick_crashed", error=f"{type(exc).__name__}: {exc}")
            stop.wait(self.policy.check_interval_s)
