"""Minimal Kubernetes API client for the watcher (standard library only).

Runs inside the cluster with the `watcher` ServiceAccount, whose Role allows
exactly what is used here: read the stable Deployment, its ReplicaSets and
its HorizontalPodAutoscaler; patch the Deployment's image and the
autoscaler's maxReplicas. Nothing else.

Annotations the watcher leaves behind (visible in `kubectl describe`):
  aiops.recommender/rolled-back-from   image it removed
  aiops.recommender/rolled-back-to     image it restored (so it never "rolls
                                       back its own rollback")
  aiops.recommender/original-max-replicas
                                       the autoscaler maximum before SCALE_UP,
                                       restored by SCALE_RESTORE
"""
from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .detect import ClusterState

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
ANN = "aiops.recommender/"
REVISION = "deployment.kubernetes.io/revision"


class KubeError(RuntimeError):
    pass


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _image(pod_template: dict, container: str) -> str | None:
    for c in pod_template.get("spec", {}).get("containers", []):
        if c.get("name") == container:
            return c.get("image")
    return None


def previous_image(replicasets: list[dict], current_image: str, container: str,
                   exclude: set[str] = frozenset()) -> str | None:
    """Image of the newest earlier revision that differs from the current one."""
    def revision(rs: dict) -> int:
        return int(rs["metadata"].get("annotations", {}).get(REVISION, 0))

    for rs in sorted(replicasets, key=revision, reverse=True):
        image = _image(rs["spec"]["template"], container)
        if image and image != current_image and image not in exclude:
            return image
    return None


def cluster_state(deployment: dict, replicasets: list[dict], hpa: dict, container: str,
                  now: datetime | None = None) -> ClusterState:
    """Pure: turn the three API objects into the watcher's view (unit-tested)."""
    now = now or datetime.now(timezone.utc)
    meta, spec, status = deployment["metadata"], deployment["spec"], deployment.get("status", {})
    ann = meta.get("annotations", {})
    image = _image(spec["template"], container) or "unknown"
    owned = [rs for rs in replicasets
             if any(o.get("kind") == "Deployment" and o.get("name") == meta["name"]
                    for o in rs["metadata"].get("ownerReferences", []))]

    # Release time = when the ReplicaSet of the current revision was created. A
    # rollback re-uses the old ReplicaSet, so a restored version keeps its old
    # (not recent) time: the watcher never rolls back its own rollback.
    current = [rs for rs in owned if rs["metadata"].get("annotations", {}).get(REVISION) == ann.get(REVISION)]
    release_age = ((now - _parse_time(current[0]["metadata"]["creationTimestamp"])).total_seconds()
                   if current else None)

    # A version change still rolling out (old pods remain). Pods that are only
    # starting because the autoscaler added them do not count: that is scaling.
    wanted = spec.get("replicas", 0)
    rollout = (meta.get("generation", 0) != status.get("observedGeneration", 0)
               or status.get("updatedReplicas", 0) < wanted
               or status.get("replicas", 0) > status.get("updatedReplicas", 0))

    hspec, hstatus = hpa.get("spec", {}), hpa.get("status", {})
    cpu_now = next((m["resource"]["current"].get("averageUtilization") for m in hstatus.get("currentMetrics") or []
                    if m.get("type") == "Resource" and m["resource"].get("name") == "cpu"), None)
    cpu_target = next((m["resource"]["target"].get("averageUtilization") for m in hspec.get("metrics") or []
                       if m.get("type") == "Resource" and m["resource"].get("name") == "cpu"), None)
    original = hpa.get("metadata", {}).get("annotations", {}).get(ANN + "original-max-replicas")
    bad = ann.get(ANN + "rolled-back-from")

    return ClusterState(
        image=image,
        release_age_s=release_age,
        rollout_in_progress=bool(rollout),
        previous_image=previous_image(owned, image, container, exclude={bad} if bad else set()),
        own_rollback=ann.get(ANN + "rolled-back-to") == image,
        hpa_min=int(hspec.get("minReplicas", 1)),
        hpa_max=int(hspec.get("maxReplicas", 1)),
        hpa_current=int(hstatus.get("currentReplicas", 0)),
        cpu_pct=None if cpu_now is None else float(cpu_now),
        cpu_target=None if cpu_target is None else float(cpu_target),
        hpa_original_max=None if original is None else int(original),
    )


class KubeClient:
    def __init__(self, namespace: str | None = None, deployment: str | None = None,
                 hpa: str | None = None, container: str | None = None):
        host = os.getenv("KUBERNETES_SERVICE_HOST")
        if not host:
            raise KubeError("not running inside Kubernetes (KUBERNETES_SERVICE_HOST is not set)")
        self.base = f"https://{host}:{os.getenv('KUBERNETES_SERVICE_PORT', '443')}"
        self.namespace = namespace or (SA_DIR / "namespace").read_text().strip()
        self.deployment = deployment or os.getenv("STABLE_DEPLOYMENT", "recommender-stable")
        self.hpa = hpa or os.getenv("STABLE_HPA", self.deployment)
        self.container = container or os.getenv("APP_CONTAINER", "app")
        self._ssl = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))

    def _call(self, method: str, path: str, body: dict | None = None,
              content_type: str = "application/json") -> dict:
        token = (SA_DIR / "token").read_text().strip()          # re-read: projected tokens rotate
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": content_type,
                                              "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, context=self._ssl, timeout=10) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            raise KubeError(f"{method} {path}: HTTP {exc.code} {exc.read()[:300]!r}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise KubeError(f"{method} {path}: {exc}") from exc

    def _apps(self, kind: str, name: str = "") -> str:
        return f"/apis/apps/v1/namespaces/{self.namespace}/{kind}" + (f"/{name}" if name else "")

    def _hpa_path(self) -> str:
        return f"/apis/autoscaling/v2/namespaces/{self.namespace}/horizontalpodautoscalers/{self.hpa}"

    def state(self) -> ClusterState:
        dep = self._call("GET", self._apps("deployments", self.deployment))
        selector = ",".join(f"{k}={v}" for k, v in dep["spec"]["selector"]["matchLabels"].items())
        rss = self._call("GET", self._apps("replicasets") + "?labelSelector=" + urllib.request.quote(selector))
        hpa = self._call("GET", self._hpa_path())
        return cluster_state(dep, rss.get("items", []), hpa, self.container)

    def rollback(self, from_image: str, to_image: str, reason: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        patch = {
            "metadata": {"annotations": {
                ANN + "rolled-back-from": from_image,
                ANN + "rolled-back-to": to_image,
                ANN + "rolled-back-at": now,
                "kubernetes.io/change-cause": f"aiops watcher rollback: {reason}"[:250],
            }},
            "spec": {"template": {"spec": {"containers": [{"name": self.container, "image": to_image}]}}},
        }
        self._call("PATCH", self._apps("deployments", self.deployment), patch,
                   "application/strategic-merge-patch+json")

    def set_max_replicas(self, max_replicas: int, original_max: int | None) -> None:
        """original_max: remember it (SCALE_UP) or None to forget it (SCALE_RESTORE)."""
        patch = {"metadata": {"annotations": {
                     ANN + "original-max-replicas": None if original_max is None else str(original_max)}},
                 "spec": {"maxReplicas": max_replicas}}
        self._call("PATCH", self._hpa_path(), patch, "application/merge-patch+json")
