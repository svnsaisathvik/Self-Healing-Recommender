"""Groq chat completions (OpenAI-compatible API) with the standard library.

GROQ_API_KEY comes from a Kubernetes Secret that Ansible fills from Vault
(secret/recommender/groq); it is never in the repository or the image.

Free-tier limits are per model and per minute (tokens and requests). On HTTP 429
the client waits once if Groq asks for a short pause, then tries the smaller
fallback model, which has its own separate limit.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

API_URL = os.getenv("GROQ_API_URL", "https://api.groq.com/openai/v1/chat/completions")
MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b")
MAX_WAIT_S = 8.0


class GroqError(RuntimeError):
    pass


class RateLimited(GroqError):
    def __init__(self, message: str, wait_s: float | None):
        super().__init__(message)
        self.wait_s = wait_s


def build_payload(messages: list[dict], tools: list[dict] | None, model: str = MODEL,
                  max_tokens: int = 900) -> dict:
    payload = {"model": model, "messages": messages, "temperature": 0.2,
               "max_completion_tokens": max_tokens}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if model.startswith("openai/gpt-oss"):
        payload["reasoning_effort"] = "low"        # short private reasoning: faster, cheaper
    return payload


def _clean(detail: str) -> str:
    """Groq's error text, without account identifiers or upgrade links."""
    try:
        detail = json.loads(detail)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        pass
    detail = re.sub(r"in organization `[^`]*`", "", detail)
    detail = re.sub(r"\s*(Need more tokens\?|Upgrade|Visit).*$", "", detail, flags=re.S)
    return re.sub(r"\s+", " ", detail).strip()[:200]


def parse_wait(detail: str, header: str | None) -> float | None:
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    m = re.search(r"try again in (?:(\d+)m)?([\d.]+)(ms|s)", detail)
    if not m:
        return None
    seconds = float(m[2]) / (1000 if m[3] == "ms" else 1)
    return seconds + 60 * int(m[1] or 0)


def _post(payload: dict, timeout: float) -> dict:
    key = os.getenv("GROQ_API_KEY", "")
    if not key:
        raise GroqError("GROQ_API_KEY is not set (the chatops-groq Secret is missing)")
    req = urllib.request.Request(
        API_URL, method="POST", data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "User-Agent": "spe-chatops/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        raw = exc.read()[:600].decode(errors="replace")
        if exc.code == 429:
            raise RateLimited(f"Groq rate limit reached: {_clean(raw)}",
                              parse_wait(raw, exc.headers.get("retry-after"))) from exc
        raise GroqError(f"Groq HTTP {exc.code}: {_clean(raw)}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise GroqError(f"Groq unreachable: {exc}") from exc
    try:
        return body["choices"][0]["message"]
    except (KeyError, IndexError) as exc:
        raise GroqError(f"unexpected Groq answer: {str(body)[:200]}") from exc


def chat(messages: list[dict], tools: list[dict] | None = None, timeout: float = 45.0,
         sleep=time.sleep, post=_post) -> dict:
    """One completion; returns the assistant message ({content, tool_calls?})."""
    try:
        return post(build_payload(messages, tools), timeout)
    except RateLimited as exc:
        if exc.wait_s is not None and exc.wait_s <= MAX_WAIT_S:
            sleep(exc.wait_s + 0.2)
            try:
                return post(build_payload(messages, tools), timeout)
            except RateLimited:
                pass
        if not FALLBACK_MODEL or FALLBACK_MODEL == MODEL:
            raise
        return post(build_payload(messages, tools, model=FALLBACK_MODEL), timeout)
