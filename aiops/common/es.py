"""Minimal Elasticsearch client: JSON over HTTP with the standard library.

The AIOps services only run searches and write small event documents, so a
full client library is not needed. ES_URL points at the Elasticsearch on the
laptop (http://host.minikube.internal:9200 from inside the cluster).
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone

ES_URL = os.getenv("ES_URL", "http://127.0.0.1:9200").rstrip("/")
LOG_INDEX = os.getenv("LOG_INDEX", "recommender-logs-*")
EVENTS_INDEX = os.getenv("EVENTS_INDEX", "aiops-events")


class ElasticsearchError(RuntimeError):
    pass


def _request(method: str, path: str, body: dict | None = None, timeout: float = 15.0) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{ES_URL}/{path.lstrip('/')}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise ElasticsearchError(f"{method} {path}: HTTP {exc.code} {exc.read()[:300]!r}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ElasticsearchError(f"{method} {path}: {exc}") from exc


def search(body: dict, index: str = LOG_INDEX) -> dict:
    """Run a search; a missing index counts as no hits."""
    return _request("POST", f"{index}/_search?ignore_unavailable=true&allow_no_indices=true", body)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def write_event(component: str, action: str, **fields) -> dict:
    """Record an AIOps decision in EVENTS_INDEX so it shows on the Kibana timeline."""
    doc = {"@timestamp": now_iso(), "component": component, "action": action, **fields}
    _request("POST", f"{EVENTS_INDEX}/_doc?refresh=wait_for", doc)
    return doc
