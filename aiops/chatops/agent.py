"""The ChatOps agent: an LLM that answers from the platform's own data.

It may call the read-only tools in tools.py (at most MAX_ROUNDS rounds), then
answers. It explains; it never acts: deploys, rollbacks and scaling stay with
the pipeline and the watcher, whose rules are tested and repeatable.
"""
from __future__ import annotations

import json
from typing import Callable

from . import groq, tools

MAX_ROUNDS = 4
Chat = Callable[[list[dict], list[dict] | None], dict]

SYSTEM = """You are the on-call assistant of the Self-Protecting Recommender platform.

The platform: a movie recommender (FastAPI) on Kubernetes. Every git push runs Jenkins:
tests, image, then a canary pod (new version beside the stable pods). The canary gate
compares canary and stable logs for 2 minutes and says PROMOTE or ABORT. After release,
the watcher checks the stable pods every 30 s. A breach is any of: an error on a critical
endpoint, error-budget burn too fast, p95 latency over the endpoint's limit (an anomaly
model only warns, never acts). Then it diagnoses the cause, in this order:
1. Traffic surge (>= 1.5x the usual rate) or autoscaler at its maximum with no recent
   release: overload, not a bad build. HOLD while the autoscaler still has room, then
   SCALE_UP its maximum by 2 (ceiling 10 pods), ALERT at the ceiling. This check comes
   first: a surge is load even right after a release, so it never rolls back then.
2. A release in the last 30 min with normal traffic: the release is blamed, ROLLBACK to
   the previous image (errors or latency alike).
3. Otherwise ALERT a human. SCALE_RESTORE after 10 calm minutes.
Guards turn an action into HOLD: 5 min cooldown between actions, at most 4 per hour, a
rollout in progress, or the watcher's own checks failing or slow (platform trouble).
Logs: Filebeat -> Logstash -> Elasticsearch -> Kibana.

Rules:
- Answer only from tool results. Call the tools you need; do not guess numbers, times,
  versions or releases. If the data is missing, say what is missing.
- When the question names a time ("at 20:24", "around 9 pm"), pass around="HH:MM" to
  the time tools, so you see that moment and not just the latest events.
- Times are {tz} (the user's time zone). Now it is {now} {tz}.
- Be brief and concrete: lead with the answer, then the evidence (times, versions,
  numbers). Under 150 words unless asked for detail. Format: short paragraphs, "- "
  lists and **bold** only (no tables, no headings: the page does not render them).
- You can explain and advise, but you cannot change anything. If asked to deploy, roll
  back or scale, say that the pipeline or the watcher does that and how a human would.
"""


def _system() -> dict:
    return {"role": "system", "content": SYSTEM.format(tz=tools.TZ_LABEL,
                                                       now=tools.local(tools.now_utc()))}


def run(messages: list[dict], chat: Chat = groq.chat) -> dict:
    """Tool loop. Returns {answer, tools_used, rounds}."""
    used: list[dict] = []
    for round_no in range(1, MAX_ROUNDS + 1):
        msg = chat(messages, tools.SPECS)
        calls = msg.get("tool_calls") or []
        if not calls:
            return {"answer": (msg.get("content") or "").strip(), "tools_used": used, "rounds": round_no}
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            result = tools.call(name, args if isinstance(args, dict) else {})
            used.append({"tool": name, "args": args, "ok": "error" not in result})
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": tools.to_text(result)})
    # Out of rounds: answer with what has been gathered, no more tools.
    messages.append({"role": "user", "content": "Answer now with the data you already have."})
    msg = chat(messages, None)
    return {"answer": (msg.get("content") or "").strip(), "tools_used": used, "rounds": MAX_ROUNDS + 1}


def answer(question: str, history: list[dict] | None = None, chat: Chat = groq.chat) -> dict:
    """A user's question, with the last few turns of the conversation for context."""
    past = [{"role": h["role"], "content": str(h["content"])[:2000]}
            for h in (history or [])[-6:] if h.get("role") in ("user", "assistant") and h.get("content")]
    messages = [_system(), *past, {"role": "user", "content": question}]
    try:
        return {**run(messages, chat), "ok": True}
    except groq.GroqError as exc:
        return {"answer": f"The language model is unavailable right now ({exc}). The raw data is still "
                          f"on the Kibana dashboard and at the watcher's /status.",
                "tools_used": [], "rounds": 0, "ok": False}


EXPLAIN = """A platform decision was just recorded. Explain it for the on-call engineer in at most
80 words: what happened, why the system decided this (with the numbers), and what a human
should check next. Use tools if they help (for a rollback or abort, build_changes on the
version shows what the bad build changed).

Decision record:
{event}"""


def explain(event: dict, chat: Chat = groq.chat) -> str:
    messages = [_system(), {"role": "user", "content": EXPLAIN.format(
        event=json.dumps(tools.compact_event(event), default=str))}]
    return run(messages, chat)["answer"]
