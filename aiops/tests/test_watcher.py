"""Watcher: the shipped policy, each detection layer, the diagnosis table,
the safety guards, and parsing of Kubernetes / Elasticsearch responses."""
import copy
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
import yaml

from watcher import detect, kube, metrics
from watcher import policy as policy_mod
from watcher.detect import ClusterState, Snapshot, Stats
from watcher.engine import Watcher

POLICY = policy_mod.load()                     # the real policy.yaml that ships
RAW = yaml.safe_load(policy_mod.DEFAULT_PATH.read_text())
RNG = np.random.default_rng(0)
GOOD, BAD, OLDER = "repo/recommender:build-6", "repo/recommender:build-7", "repo/recommender:build-5"


def windows(k, rps=5.0, err=0.0, p95=5.0):
    return [(rps + RNG.normal(0, 0.3), err, p95 + abs(RNG.normal(0, 0.5))) for _ in range(k)]


def snapshot(rec_err=0.0, rec_p95=5.0, rps=5.0, baseline_rps=5.0, feedback_errors=0,
             long_rec_err=None, long_rec_p95=None, recent=None, baseline=None, total=True) -> Snapshot:
    """Traffic like traffic-gen: ~65% /recommend, ~30% /feedback, a little / and /users."""
    def eps(seconds, err, p95):
        n = rps * seconds
        rec = int(n * 0.65)
        fb = int(n * 0.30)
        return {"/recommend": Stats(rec, int(rec * err), p95),
                "/feedback": Stats(fb, feedback_errors, 3.0),
                "/users": Stats(int(n * 0.03), 0, 4.0)} if total else {}
    return Snapshot(
        end="2026-12-15T12:00:00.000Z",
        short=eps(60, rec_err, rec_p95),
        long=eps(300, rec_err if long_rec_err is None else long_rec_err,
                 rec_p95 if long_rec_p95 is None else long_rec_p95),
        current_rps=rps, baseline_rps=baseline_rps,
        baseline=windows(200) if baseline is None else baseline,
        recent=windows(4, rps=rps, err=rec_err, p95=rec_p95) if recent is None else recent,
    )


def cluster(release_min=5.0, previous=GOOD, image=BAD, hpa_current=2, hpa_max=6, cpu=20.0,
            own=False, rollout=False, original=None) -> ClusterState:
    return ClusterState(image=image, release_age_s=release_min * 60, rollout_in_progress=rollout,
                        previous_image=previous, own_rollback=own, hpa_min=2, hpa_max=hpa_max,
                        hpa_current=hpa_current, cpu_pct=cpu, cpu_target=60.0, hpa_original_max=original)


def decide(snap, cl, calm_for_s=0.0, pol=POLICY):
    breaches = detect.find_breaches(pol, snap)
    return detect.diagnose(pol, breaches, detect.check_anomaly(pol, snap), snap, cl, calm_for_s)


# ------------------------------------------------------------------- the policy
def test_shipped_policy_loads_with_sensible_rules():
    assert POLICY.rule("/feedback").critical is True
    assert POLICY.rule("/recommend").error_budget == pytest.approx(0.005)
    assert POLICY.rule("/users").min_requests == POLICY.default.min_requests     # inherited
    assert POLICY.rule("/no-such-page") == POLICY.default
    assert POLICY.short_s < POLICY.long_s and POLICY.long_s % POLICY.bucket_s == 0
    assert POLICY.scale_ceiling >= 6                                             # above the HPA's own max


@pytest.mark.parametrize("mutate, message", [
    (lambda p: p["endpoints"]["/recommend"].update(lantency_p95_ms=300), "unknown keys"),
    (lambda p: p["actions"].update(cooldown=300), "unknown keys"),
    (lambda p: p["endpoints"]["/recommend"].update(slo=100), "outside"),
    (lambda p: p["windows"].update(long_s=50), "outside"),
    (lambda p: p["windows"].update(short_s=50), "multiple of bucket_s"),
    (lambda p: p["error_budget"].update(long_burn=20), "must not exceed"),
    (lambda p: p["defaults"].update(critical="yes"), "true or false"),
    (lambda p: p["endpoints"].update({"recommend": {}}), "starting with /"),
])
def test_invalid_policy_is_rejected(mutate, message):
    raw = copy.deepcopy(RAW)
    mutate(raw)
    with pytest.raises(policy_mod.PolicyError, match=message):
        policy_mod.parse(raw)


# ------------------------------------------------------------- detection layers
def test_healthy_service_is_ok():
    d = decide(snapshot(), cluster())
    assert d.decision == "OK", d.reason


def test_error_budget_needs_both_windows():
    # A burst in the last minute only (long window still fine): not yet a breach.
    assert not detect.find_breaches(POLICY, snapshot(rec_err=0.30, long_rec_err=0.005))
    layers = {b.layer for b in detect.find_breaches(POLICY, snapshot(rec_err=0.30, long_rec_err=0.08))}
    assert layers == {"error_budget"}


def test_small_error_rate_within_budget_is_fine():
    # 1% errors on a 99.5% SLO burns 2x: worth a ticket, not an automatic rollback.
    assert not detect.find_breaches(POLICY, snapshot(rec_err=0.01))


def test_latency_slo():
    assert not detect.find_breaches(POLICY, snapshot(rec_p95=900, long_rec_p95=120))   # blip
    b = detect.find_breaches(POLICY, snapshot(rec_p95=900, long_rec_p95=700))
    assert [x.layer for x in b] == ["latency_slo"] and b[0].endpoint == "/recommend"


def test_critical_endpoint_breaks_on_one_error_even_at_low_traffic():
    snap = snapshot(rps=0.2, feedback_errors=1)          # 3 feedback requests a minute
    b = detect.find_breaches(POLICY, snap)
    assert [(x.layer, x.endpoint) for x in b] == [("critical_rule", "/feedback")]


def test_non_critical_endpoint_with_too_few_requests_is_not_judged():
    snap = snapshot(rps=0.2)
    snap.short["/users"] = Stats(2, 1, 4.0)
    snap.long["/users"] = Stats(5, 2, 4.0)               # 40% errors, but only 5 requests
    assert not detect.find_breaches(POLICY, snap)


def test_anomaly_alone_only_warns():
    snap = snapshot(recent=windows(4, err=0.0, p95=60.0))  # 12x slower than usual, still within SLO
    d = decide(snap, cluster())
    assert d.decision == "WARN" and "no action" in d.reason


def test_tiny_shift_in_a_very_steady_hour_is_not_a_warning():
    # Seen after build-7: p95 3.0 -> 3.4 ms flagged as unusual by a tight baseline.
    steady = [(6.5, 0.0, 3.0 + RNG.normal(0, 0.05)) for _ in range(200)]
    snap = snapshot(rec_p95=3.4, baseline=steady, recent=[(6.5, 0.0, 3.4)] * 4)
    a = detect.check_anomaly(POLICY, snap)
    assert not a["flagged"], a
    assert decide(snap, cluster()).decision == "OK"


def test_anomaly_model_waits_for_history():
    a = detect.check_anomaly(POLICY, snapshot(baseline=windows(10)))
    assert a["skipped"] and not a["flagged"]


def test_no_logs_is_reported_not_acted_on():
    d = decide(snapshot(total=False), cluster())
    assert d.decision == "NO_DATA"


# ------------------------------------------------------------------- diagnosis
BAD_RELEASE = dict(rec_err=0.30, long_rec_err=0.20)


def test_recent_release_with_normal_traffic_is_rolled_back():
    d = decide(snapshot(**BAD_RELEASE), cluster(release_min=6))
    assert d.decision == "ROLLBACK", d.reason
    assert d.target == {"from_image": BAD, "to_image": GOOD}


def test_old_release_is_not_blamed():
    d = decide(snapshot(**BAD_RELEASE), cluster(release_min=600))
    assert d.decision == "ALERT" and "no safe automatic fix" in d.reason


def test_watcher_never_rolls_back_its_own_rollback():
    d = decide(snapshot(**BAD_RELEASE), cluster(own=True, image=GOOD, previous=OLDER))
    assert d.decision == "ALERT" and "own rollback" in d.reason


def test_no_earlier_version_means_alert():
    assert decide(snapshot(**BAD_RELEASE), cluster(previous=None)).decision == "ALERT"


def test_rollout_in_progress_holds():
    assert decide(snapshot(**BAD_RELEASE), cluster(rollout=True)).decision == "HOLD"


OVERLOAD = dict(rec_p95=800, long_rec_p95=650, rps=20.0, baseline_rps=5.0)


def test_surge_while_autoscaler_still_has_room_holds():
    d = decide(snapshot(**OVERLOAD), cluster(release_min=600, hpa_current=4, cpu=95))
    assert d.decision == "HOLD" and "autoscaler is adding pods" in d.reason


def test_surge_with_autoscaler_at_max_scales_up():
    d = decide(snapshot(**OVERLOAD), cluster(release_min=600, hpa_current=6, cpu=95))
    assert d.decision == "SCALE_UP", d.reason
    assert d.target == {"max_replicas": 8, "original_max": 6}


def test_load_wins_over_a_recent_release():
    # New version AND traffic x4: rolling back good code would not help.
    d = decide(snapshot(**OVERLOAD), cluster(release_min=3, hpa_current=6, cpu=95))
    assert d.decision == "SCALE_UP"


def test_scaling_stops_at_the_ceiling():
    d = decide(snapshot(**OVERLOAD), cluster(hpa_current=10, hpa_max=10, cpu=95, original=6))
    assert d.decision == "ALERT" and "ceiling" in d.reason


def test_scale_restored_after_calm():
    cl = cluster(release_min=600, hpa_current=3, hpa_max=8, original=6)
    assert decide(snapshot(), cl, calm_for_s=120).decision == "OK"
    d = decide(snapshot(), cl, calm_for_s=POLICY.restore_after_calm_min * 60)
    assert d.decision == "SCALE_RESTORE" and d.target == {"max_replicas": 6}


# ------------------------------------------------------------- engine + guards
class FakeKube:
    def __init__(self, cl):
        self.cl, self.calls, self.fail = cl, [], False

    def state(self):
        return self.cl

    def rollback(self, from_image, to_image, reason):
        if self.fail:
            raise RuntimeError("forbidden")
        self.calls.append(("rollback", from_image, to_image))

    def set_max_replicas(self, n, original):
        self.calls.append(("max", n, original))


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def make_watcher(snap, cl, pol=POLICY):
    events, clock, k = [], Clock(), FakeKube(cl)
    holder = {"snap": snap}
    w = Watcher(pol, lambda p: holder["snap"], k,
                lambda component, action, **f: events.append({"action": action, **f}), clock)
    return w, k, events, clock, holder


def test_engine_rolls_back_once_then_cools_down_then_recovers():
    w, k, events, clock, holder = make_watcher(snapshot(**BAD_RELEASE), cluster())
    assert w.tick()["decision"] == "ROLLBACK"
    assert k.calls == [("rollback", BAD, GOOD)]

    clock.t += 30                                       # old pods' errors are still in the window
    r = w.tick()
    assert r["decision"] == "HOLD" and r["intended"] == "ROLLBACK" and "cooldown" in r["reason"]
    assert len(k.calls) == 1

    holder["snap"] = snapshot()
    k.cl = cluster(image=GOOD, release_min=600, own=True, previous=BAD)
    clock.t += 30
    assert w.tick()["decision"] == "OK"
    assert [e["decision"] for e in events] == ["ROLLBACK", "HOLD", "RECOVERED"]
    assert events[0]["executed"] is True and events[0]["triggered_by"] == ["error_budget"]


def test_old_errors_after_a_rollback_do_not_blame_the_restored_version():
    # Seen live: 30 s after the rollback the windows still hold the bad pods'
    # errors, now judged against the restored (old) version -> must HOLD, not ALERT.
    w, k, events, clock, holder = make_watcher(snapshot(**BAD_RELEASE), cluster())
    assert w.tick()["decision"] == "ROLLBACK"
    k.cl = cluster(image=GOOD, release_min=600, own=True, previous=OLDER)
    clock.t += 30
    r = w.tick()
    assert r["decision"] == "HOLD" and "judging again after the cooldown" in r["reason"]
    clock.t += POLICY.cooldown_s                    # still failing after the cooldown: now a human is needed
    assert w.tick()["decision"] == "ALERT"
    assert [e["decision"] for e in events] == ["ROLLBACK", "HOLD", "ALERT"]


def test_platform_stall_is_not_blamed_on_the_release():
    # Replays 15 Dec 14:38-14:40 UTC: the Kubernetes API timed out for 2 minutes
    # (the whole laptop stalled), then answered again with every endpoint slow.
    # The first version rolled back healthy build-7; now it waits.
    w, k, events, clock, holder = make_watcher(snapshot(**BAD_RELEASE), cluster())
    real_fetch = w.fetch

    def stalled(_):
        raise TimeoutError("The handshake operation timed out")
    w.fetch = stalled
    assert w.tick()["decision"] == "ERROR"
    w.fetch = real_fetch
    clock.t += 120
    r = w.tick()
    assert r["decision"] == "HOLD" and r["intended"] == "ROLLBACK" and "platform itself" in r["reason"]
    assert k.calls == []
    clock.t += POLICY.long_s + POLICY.ingest_lag_s     # stall out of the windows, still failing: it is the release
    assert w.tick()["decision"] == "ROLLBACK"


def test_slow_observation_also_counts_as_platform_trouble():
    w, k, _, _, _ = make_watcher(snapshot(**BAD_RELEASE), cluster())
    ticks = iter([0.0, POLICY.slow_observation_s + 1])     # observing took longer than allowed
    w.timer = lambda: next(ticks)
    r = w.tick()
    assert r["decision"] == "HOLD" and k.calls == []


def test_dry_run_records_but_changes_nothing():
    pol = policy_mod.parse({**copy.deepcopy(RAW), "actions": {**RAW["actions"], "dry_run": True}})
    w, k, events, _, _ = make_watcher(snapshot(**BAD_RELEASE), cluster(), pol)
    r = w.tick()
    assert r["decision"] == "ROLLBACK" and r["dry_run"] and not r["executed"]
    assert k.calls == [] and events[0]["dry_run"] is True


def test_hourly_cap_stops_a_fight_and_alerts():
    w, k, _, clock, _ = make_watcher(snapshot(**BAD_RELEASE), cluster())
    for _ in range(POLICY.max_actions_per_hour):
        assert w.tick()["decision"] == "ROLLBACK"
        clock.t += POLICY.cooldown_s + 1
    r = w.tick()
    assert r["decision"] == "ALERT" and "needs a human" in r["reason"]
    assert len(k.calls) == POLICY.max_actions_per_hour


def test_failed_action_becomes_alert():
    w, k, _, _, _ = make_watcher(snapshot(**BAD_RELEASE), cluster())
    k.fail = True
    r = w.tick()
    assert r["decision"] == "ALERT" and r["intended"] == "ROLLBACK" and "forbidden" in r["reason"]


def test_alerts_are_not_repeated_every_check():
    w, _, events, clock, _ = make_watcher(snapshot(**BAD_RELEASE), cluster(release_min=600))
    for _ in range(5):
        w.tick()
        clock.t += 30
    assert [e["decision"] for e in events] == ["ALERT"]


def test_unreachable_elasticsearch_is_an_error_not_an_action():
    def boom(_):
        raise RuntimeError("connection refused")
    w = Watcher(POLICY, boom, FakeKube(cluster()), lambda *a, **k: None, Clock())
    r = w.tick()
    assert r["decision"] == "ERROR" and "connection refused" in r["reason"]


# ------------------------------------------------- Kubernetes / ES parsing
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def rs(name, revision, image, created_min_ago, owner="recommender-stable"):
    return {"metadata": {"name": name, "annotations": {kube.REVISION: str(revision)},
                         "creationTimestamp": (NOW - timedelta(minutes=created_min_ago)).isoformat(),
                         "ownerReferences": [{"kind": "Deployment", "name": owner}]},
            "spec": {"template": {"spec": {"containers": [{"name": "app", "image": image}]}}}}


def deployment(image, revision, annotations=None, generation=3, observed=3, updated=2, replicas=2):
    return {"metadata": {"name": "recommender-stable", "generation": generation,
                         "annotations": {kube.REVISION: str(revision), **(annotations or {})}},
            "spec": {"replicas": replicas, "template": {"spec": {"containers": [{"name": "app", "image": image}]}}},
            "status": {"observedGeneration": observed, "updatedReplicas": updated, "replicas": replicas}}


HPA = {"metadata": {"annotations": {}},
       "spec": {"minReplicas": 2, "maxReplicas": 6, "metrics": [
           {"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": 60}}}]},
       "status": {"currentReplicas": 2, "currentMetrics": [
           {"type": "Resource", "resource": {"name": "cpu", "current": {"averageUtilization": 12}}}]}}


def test_cluster_state_from_api_objects():
    rss = [rs("a", 1, OLDER, 300), rs("b", 2, GOOD, 120), rs("c", 3, BAD, 7),
           rs("x", 9, "other:1", 1, owner="recommender-canary")]
    st = kube.cluster_state(deployment(BAD, 3), rss, HPA, "app", NOW)
    assert st.version == "build-7" and st.release_age_s == pytest.approx(420)
    assert st.previous_image == GOOD and not st.rollout_in_progress and not st.own_rollback
    assert (st.hpa_max, st.hpa_current, st.cpu_pct, st.cpu_target) == (6, 2, 12.0, 60.0)


def test_cluster_state_after_the_watchers_rollback():
    # Rolling back re-uses build-6's old ReplicaSet (now revision 4): its age is
    # old, and the annotations mark it as the watcher's own work.
    rss = [rs("a", 1, OLDER, 300), rs("b", 4, GOOD, 120), rs("c", 3, BAD, 7)]
    ann = {kube.ANN + "rolled-back-from": BAD, kube.ANN + "rolled-back-to": GOOD}
    st = kube.cluster_state(deployment(GOOD, 4, ann), rss, HPA, "app", NOW)
    assert st.own_rollback and st.release_age_s == pytest.approx(7200)
    assert st.previous_image == OLDER                    # never back to the image it removed


def test_rollout_detection():
    rss = [rs("b", 2, GOOD, 120), rs("c", 3, BAD, 1)]
    assert kube.cluster_state(deployment(BAD, 3, observed=2), rss, HPA, "app", NOW).rollout_in_progress
    assert kube.cluster_state(deployment(BAD, 3, updated=1), rss, HPA, "app", NOW).rollout_in_progress


def test_metrics_parse_and_window_alignment():
    end = metrics.window_end(POLICY, datetime(2026, 12, 15, 12, 0, 37, tzinfo=timezone.utc))
    assert end == datetime(2026, 12, 15, 12, 0, 15, tzinfo=timezone.utc)   # minus 15 s lag, on a 15 s boundary
    end_ms = end.timestamp() * 1000

    def ep(key, n, errors, p95):
        return {"key": key, "doc_count": n, "errors": {"doc_count": errors}, "lat": {"values": {"95.0": p95}}}

    def bucket(ms_before, n, errors, p95):
        return {"key": end_ms - ms_before, "doc_count": n, "errors": {"doc_count": errors},
                "lat": {"doc_count": n // 2, "p": {"values": {"95.0": p95}}}}

    resp = {"aggregations": {
        "short": {"eps": {"buckets": [ep("/recommend", 200, 20, 9.0)]},
                  "versions": {"buckets": [{"key": "build-7", "doc_count": 300}]}},
        "long": {"eps": {"buckets": [ep("/recommend", 1000, 50, 7.0)]}},
        "hist": {"buckets": [bucket(400_000, 75, 0, 5.0), bucket(1_000_000, 60, 0, 4.0),
                             bucket(15_000, 75, 9, 9.0), bucket(200_000, 75, 0, 6.0)]},
    }}
    snap = metrics.parse(POLICY, end, resp)
    assert snap.short["/recommend"].error_rate == pytest.approx(0.1)
    assert snap.current_rps == pytest.approx(200 / 60, abs=1e-3)
    assert len(snap.baseline) == 2 and snap.baseline_rps == pytest.approx((75 / 15 + 60 / 15) / 2)
    assert snap.recent == [(5.0, 0.12, 9.0)]             # the 200 s-old window is neither
    assert snap.versions == {"build-7": 300}
    q = metrics.build_query(POLICY, end)
    assert q["size"] == 0 and q["aggs"]["hist"]["date_histogram"]["fixed_interval"] == "15s"
