"""Incident feed: every few seconds, look for new decisions of the canary gate and
the watcher and post them to the chat page in plain English.

Important decisions (rollback, abort, scale-up, alert, ...) are explained by the
LLM, which can look up the numbers and the build's git changes. Routine ones
(promote, recovered, warn) get a one-line template: no LLM cost. At most
LLM_BUDGET explanations per 10 minutes, so an event storm cannot burn the
Groq quota; beyond it the feed falls back to the template too.

Explanations are also stored in aiops-events (component "chatops"), so they
show on the Kibana timeline and survive a restart of this service.
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Callable

from common import es
from common.jsonlog import log

from . import agent, groq, tools

EXPLAIN = {"ROLLBACK", "ABORT", "SCALE_UP", "SCALE_RESTORE", "ALERT", "NO_DATA"}
SHOWN = EXPLAIN | {"PROMOTE", "RECOVERED", "WARN"}
LLM_BUDGET = int(os.getenv("FEED_LLM_BUDGET", "6"))
POLL_S = float(os.getenv("FEED_POLL_S", "10"))


def template(e: dict) -> str:
    who = "Canary gate" if e.get("component") == "canary-gate" else "Watcher"
    version = e.get("version") or "?"
    phrases = {
        "PROMOTE": f"{who} promoted {version}",
        "ABORT": f"{who} stopped {version}",
        "RECOVERED": "Watcher: service healthy again",
        "WARN": "Watcher: unusual pattern, no SLO broken, no action",
        "ROLLBACK": f"Watcher rolled back {version}",
        "SCALE_UP": "Watcher raised the autoscaler's maximum",
        "SCALE_RESTORE": "Watcher restored the autoscaler's maximum",
        "ALERT": "Watcher needs a human",
        "NO_DATA": "Watcher sees no logs",
    }
    return f"{phrases.get(e.get('decision'), who + ': ' + str(e.get('decision')))}: {(e.get('reason') or '')[:240]}"


def _short(e: dict) -> str:
    """The page already shows what happened and who did it: just the reason."""
    return (e.get("reason") or "")[:240] or template(e)


class Feed:
    def __init__(self, explain: Callable[[dict], str] = agent.explain,
                 search: Callable[..., dict] = es.search, write: Callable[..., object] = es.write_event,
                 clock: Callable[[], float] = time.time):
        self.explain, self.search, self.write, self.clock = explain, search, write, clock
        self.items: deque[dict] = deque(maxlen=50)
        self.llm_times: deque[float] = deque()
        self.since = tools.iso(tools.now_utc())        # only decisions from now on are explained
        self.lock = threading.Lock()

    def load_history(self, hours: int = 24, size: int = 12) -> None:
        """After a (re)start, show the last decisions of the past day, so the page is
        never blank. Stored explanations are reused; the rest get the template (no LLM:
        old events are not worth the quota)."""
        try:
            recent = self.search({"size": size, "sort": [{"@timestamp": "desc"}],
                                  "query": {"bool": {"filter": [
                                      {"range": {"@timestamp": {"gte": f"now-{hours}h"}}},
                                      {"terms": {"component": ["watcher", "canary-gate"]}},
                                      {"terms": {"decision": sorted(SHOWN)}}]}}},
                                 index=es.EVENTS_INDEX)["hits"]["hits"]
            explained = self.search({"size": 50, "sort": [{"@timestamp": "desc"}],
                                     "query": {"bool": {"filter": [
                                         {"term": {"component": "chatops"}},
                                         {"range": {"@timestamp": {"gte": f"now-{hours}h"}}}]}}},
                                    index=es.EVENTS_INDEX)["hits"]["hits"]
        except es.ElasticsearchError as exc:
            log("feed_history_failed", error=str(exc))
            return
        stored = {h["_source"].get("event_time"): h["_source"] for h in explained}
        for h in reversed(recent):
            e = h["_source"]
            s = stored.get(e["@timestamp"], {})
            self.items.append({"time": tools.local(e["@timestamp"]), "component": e.get("component"),
                               "decision": e.get("decision"), "version": e.get("version"),
                               "text": s.get("reason") if s.get("llm") else _short(e), "llm": bool(s.get("llm"))})

    def _budget_ok(self) -> bool:
        now = self.clock()
        while self.llm_times and now - self.llm_times[0] > 600:
            self.llm_times.popleft()
        return len(self.llm_times) < LLM_BUDGET

    def poll(self) -> list[dict]:
        """Turn decisions newer than the last seen one into feed items."""
        with self.lock:
            body = {"size": 20, "sort": [{"@timestamp": "asc"}],
                    "query": {"bool": {"filter": [{"range": {"@timestamp": {"gt": self.since}}},
                                                  {"terms": {"component": ["watcher", "canary-gate"]}},
                                                  {"terms": {"decision": sorted(SHOWN)}}]}}}
            new = []
            for h in self.search(body, index=es.EVENTS_INDEX)["hits"]["hits"]:
                e = h["_source"]
                self.since = e["@timestamp"]
                llm, text = False, template(e)
                if e.get("decision") in EXPLAIN and self._budget_ok():
                    self.llm_times.append(self.clock())
                    try:
                        text = self.explain(e) or text
                        llm = True
                    except groq.GroqError as exc:
                        log("explain_failed", error=str(exc))
                item = {"time": tools.local(e["@timestamp"]), "component": e.get("component"),
                        "decision": e.get("decision"), "version": e.get("version"),
                        "text": text if llm else _short(e), "llm": llm}
                self.items.append(item)
                new.append(item)
                try:
                    self.write("chatops", "explain", decision="EXPLAINED", explains=e.get("decision"),
                               version=e.get("version"),
                               reason=text, llm=llm, source_component=e.get("component"),
                               event_time=e["@timestamp"])
                except es.ElasticsearchError as exc:
                    log("feed_write_failed", error=str(exc))
            return new

    def run_forever(self, stop: threading.Event) -> None:
        self.load_history()
        while not stop.is_set():
            try:
                for item in self.poll():
                    log("feed", decision=item["decision"], llm=item["llm"])
            except Exception as exc:                  # never let the feed thread die
                log("feed_failed", error=f"{type(exc).__name__}: {exc}")
            stop.wait(POLL_S)
