"""LLM rule compiler: English rule text -> exact compiled rule.

Design
------
* One compilation per distinct rule text (content-addressed cache, in memory
  and on disk), shared by every concurrent night -> identical text always
  compiles identically (determinism across nights and restarts).
* Ensemble consensus: several strong models are asked in parallel at
  temperature 0.  Outputs are validated against the language grammar and the
  keyword table, canonicalised, and the first canonical form reached by two
  models wins.  With no agreement, the highest-ranked valid answer is used.
* Never blocks the HTTP request that delivered the ruleset: compilation runs as
  a task; events that reach the rule engine await it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

from ..keywords import DECISIONS, KNOWN_FACTS, OPERATORS, REASONS
from .model import CompiledRule, Ruleset
from .prompt import PROMPT_VERSION, system_prompt, user_prompt

log = logging.getLogger("nightwatch.compiler")

OPENROUTER_URL = os.getenv("OPENROUTER_URL", "https://openrouter.ai/api/v1/chat/completions")
DEFAULT_MODELS = "anthropic/claude-sonnet-5.5,openai/gpt-5.2,google/gemini-3.8-flash"
DEFAULT_FALLBACK = "anthropic/claude-haiku-5.5,deepseek/deepseek-v4-pro"
CALL_TIMEOUT_S = float(os.getenv("NW_LLM_TIMEOUT_S", "20"))
SOFT_DEADLINE_S = float(os.getenv("NW_SOFT_DEADLINE_S", "4.5"))   # stop waiting for agreement
HARD_DEADLINE_S = float(os.getenv("NW_HARD_DEADLINE_S", "25"))    # give up on primaries
CACHE_PATH = Path(os.getenv("NW_CACHE_PATH", "data/compile_cache.json"))


class CompileError(Exception):
    pass


# ---------------------------------------------------------------------------
# Validation + canonicalisation of model output
# ---------------------------------------------------------------------------
def _clean_condition(c: Any, depth: int = 0) -> dict:
    if depth > 12 or not isinstance(c, dict):
        raise CompileError("condition must be an object")
    keys = set(c)
    if keys == {"all"} or keys == {"any"}:
        k = next(iter(keys))
        if not isinstance(c[k], list):
            raise CompileError(f"{k} must be a list")
        return {k: [_clean_condition(x, depth + 1) for x in c[k]]}
    if keys == {"not"}:
        return {"not": _clean_condition(c["not"], depth + 1)}
    if "fact" in c and "op" in c:
        fact, op = c["fact"], c["op"]
        if not isinstance(fact, str) or not fact:
            raise CompileError("fact must be a string")
        if op not in OPERATORS:
            raise CompileError(f"unknown operator {op!r}")
        value = c.get("value")
        if op == "is_missing":
            value = None
        elif op in ("in", "not_in", "contains_any"):
            if not isinstance(value, list):
                raise CompileError(f"{op} needs a list")
            if op == "contains_any" and not all(isinstance(v, str) for v in value):
                raise CompileError("contains_any needs strings")
        elif op in ("gt", "gte", "lt", "lte"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CompileError(f"{op} needs a number")
        return {"fact": fact, "op": op, "value": value}
    raise CompileError(f"bad condition keys {sorted(keys)}")


def clean_rule(obj: Any) -> dict:
    if not isinstance(obj, dict):
        raise CompileError("rule must be an object")
    then = obj.get("then") if isinstance(obj.get("then"), dict) else obj
    decision, reason = then.get("decision"), then.get("reason")
    if decision not in DECISIONS:
        raise CompileError(f"bad decision {decision!r}")
    if reason not in REASONS:
        raise CompileError(f"bad reason {reason!r}")
    freeze, stop = then.get("freeze", False), obj.get("stop", then.get("stop"))
    if not isinstance(freeze, bool) or not isinstance(stop, bool):
        raise CompileError("freeze/stop must be booleans")
    return {
        "when": _clean_condition(obj.get("when")),
        "decision": decision,
        "reason": reason,
        "freeze": bool(freeze and decision == "DECLINE"),
        "stop": stop,
    }


def _canon_cond(c: dict) -> Any:
    """Semantics-preserving normal form used only for voting."""
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        kids = []
        for x in c[k]:
            cx = _canon_cond(x)
            if isinstance(cx, dict) and k in cx:  # flatten all(all(..)) / any(any(..))
                kids.extend(cx[k])
            else:
                kids.append(cx)
        if len(kids) == 1:
            return kids[0]
        kids.sort(key=lambda z: json.dumps(z, sort_keys=True, ensure_ascii=False))
        return {k: kids}
    if "not" in c:
        return {"not": _canon_cond(c["not"])}
    if c["fact"] not in KNOWN_FACTS:
        # Every undefined keyword reads as missing: only the operator matters.
        return {"fact": "<undefined>", "op": "is_missing" if c["op"] == "is_missing" else "*", "value": None}
    v = c["value"]
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if c["op"] in ("in", "not_in", "contains_any") and isinstance(v, list):
        v = sorted(v, key=lambda z: json.dumps(z, ensure_ascii=False))
    return {"fact": c["fact"], "op": c["op"], "value": v}


def canonical_key(rule: dict) -> str:
    body = dict(rule, when=_canon_cond(rule["when"]))
    return json.dumps(body, sort_keys=True, ensure_ascii=False)


def unknown_facts(cond: dict) -> list[str]:
    out = []
    if "all" in cond or "any" in cond:
        for x in cond.get("all", cond.get("any")):
            out += unknown_facts(x)
    elif "not" in cond:
        out += unknown_facts(cond["not"])
    elif cond["fact"] not in KNOWN_FACTS:
        out.append(cond["fact"])
    return out


def _extract_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise CompileError("no JSON object in model output")
    return json.loads(text[start:end + 1])


# ---------------------------------------------------------------------------
# Compiler
# ---------------------------------------------------------------------------
class RuleCompiler:
    def __init__(self, api_key: str | None = None, models: list[str] | None = None):
        self.api_key = api_key or os.getenv("OPENROUTER_API_KEY", "")
        self.models = models or [m.strip() for m in os.getenv("NW_MODELS", DEFAULT_MODELS).split(",") if m.strip()]
        self.fallback_models = [m.strip() for m in os.getenv("NW_FALLBACK_MODELS", DEFAULT_FALLBACK).split(",") if m.strip()]
        self._system = system_prompt()
        self.stats = {"compiled": 0, "cache_hits": 0, "consensus": 0, "no_consensus": 0,
                      "fallback_used": 0, "failed": 0, "llm_errors": 0}
        self._cache: dict[str, dict] = {}
        self._inflight: dict[str, asyncio.Task] = {}
        self._client: httpx.AsyncClient | None = None
        self._gate = asyncio.Semaphore(int(os.getenv("NW_LLM_CONCURRENCY", "24")))
        self._load_cache()

    # -- cache -------------------------------------------------------------
    @staticmethod
    def text_key(text: str) -> str:
        norm = " ".join(text.split())
        return hashlib.sha256(f"{PROMPT_VERSION}\n{norm}".encode()).hexdigest()

    def _load_cache(self) -> None:
        try:
            if CACHE_PATH.exists():
                self._cache.update(json.loads(CACHE_PATH.read_text(encoding="utf-8")))
                log.info("loaded %d cached rule compilations", len(self._cache))
        except Exception:  # corrupt cache must never break the service
            log.exception("could not load compile cache")

    def _save_cache(self) -> None:
        try:
            CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = CACHE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._cache, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(CACHE_PATH)
        except Exception:
            log.exception("could not persist compile cache")

    def seed(self, text: str, compiled: dict) -> None:
        self._cache[self.text_key(text)] = clean_rule(compiled)

    # -- LLM ---------------------------------------------------------------
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(CALL_TIMEOUT_S, connect=5.0),
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
                http2=False,
            )
        return self._client

    async def _ask(self, model: str, text: str) -> dict:
        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0,
            "max_tokens": 2000,
            "messages": [
                {"role": "system", "content": (
                    [{"type": "text", "text": self._system, "cache_control": {"type": "ephemeral"}}]
                    if model.startswith("anthropic/") else self._system)},
                {"role": "user", "content": user_prompt(text)},
            ],
            "response_format": {"type": "json_object"},
        }
        if model.startswith(("openai/gpt-5", "google/gemini")):
            payload["reasoning"] = {"effort": "low"}
        t0 = time.perf_counter()
        async with self._gate:  # smooth bursts of concurrent nights (provider rate limits)
            r = await self._http().post(
                OPENROUTER_URL, json=payload,
                headers={"Authorization": f"Bearer {self.api_key}", "X-Title": "night-watch"},
            )
        r.raise_for_status()
        data = r.json()
        content = data["choices"][0]["message"].get("content") or ""
        rule = clean_rule(_extract_json(content))
        log.info("model %s compiled in %.2fs", model, time.perf_counter() - t0)
        return rule

    async def _ask_retry(self, model: str, text: str, until: float) -> dict:
        """One model, retried on transient/format errors while time remains."""
        loop = asyncio.get_running_loop()
        last: Exception | None = None
        for attempt in range(3):
            remaining = until - loop.time()
            if remaining < 1.0:
                break
            try:
                return await asyncio.wait_for(self._ask(model, text), timeout=remaining)
            except httpx.HTTPStatusError as e:
                last = e
                self.stats["llm_errors"] += 1
                code, body = e.response.status_code, e.response.text[:300]
                log.warning("model %s HTTP %s: %s", model, code, body)
                transient = code == 429 or code >= 500 or (code == 402 and "in-flight" in body)
                if not transient:
                    break  # e.g. bad request / no credits for this model: try other models
                await asyncio.sleep(min(2.0, 0.6 * (attempt + 1)))
                continue
            except (CompileError, ValueError, KeyError, httpx.HTTPError, asyncio.TimeoutError) as e:
                last = e
                self.stats["llm_errors"] += 1
                log.warning("model %s failed: %r", model, e)
            await asyncio.sleep(0.2 * (attempt + 1))
        raise CompileError(f"{model}: {last!r}")

    async def _consensus(self, text: str) -> dict:
        if not self.api_key:
            raise CompileError("no OPENROUTER_API_KEY configured")
        loop = asyncio.get_running_loop()
        start = loop.time()
        hard_until = start + HARD_DEADLINE_S
        soft_until = start + SOFT_DEADLINE_S
        tasks = {asyncio.create_task(self._ask_retry(m, text, hard_until)): rank
                 for rank, m in enumerate(self.models)}
        votes: dict[str, list[tuple[int, dict]]] = {}
        errors: list[str] = []

        def best_so_far() -> dict:
            return min((min(v, key=lambda x: x[0]) for v in votes.values()), key=lambda x: x[0])[1]

        try:
            pending = set(tasks)
            while pending:
                timeout = None
                if votes:  # have an answer: don't wait for agreement past the soft deadline
                    timeout = max(0.0, soft_until - loop.time())
                done, pending = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    log.warning("consensus soft deadline hit; using best available answer")
                    return best_so_far()
                for t in done:
                    rank = tasks[t]
                    try:
                        rule = t.result()
                    except Exception as e:  # noqa: BLE001 - one model failing is expected
                        errors.append(str(e)[:300])
                        continue
                    key = canonical_key(rule)
                    votes.setdefault(key, []).append((rank, rule))
                    if len(votes[key]) >= 2 or len(self.models) == 1:
                        self.stats["consensus"] += 1
                        return min(votes[key], key=lambda x: x[0])[1]
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
        if votes:
            self.stats["no_consensus"] += 1
            log.warning("no consensus for rule (%d distinct answers)", len(votes))
            return best_so_far()
        # Every primary model failed: walk the fallback chain one by one.
        for m in self.fallback_models:
            try:
                rule = await self._ask_retry(m, text, loop.time() + 15)
                self.stats["fallback_used"] += 1
                return rule
            except CompileError as e:
                errors.append(str(e)[:300])
        raise CompileError("all models failed: " + "; ".join(errors))

    async def compile_text(self, text: str) -> dict:
        key = self.text_key(text)
        if key in self._cache:
            self.stats["cache_hits"] += 1
            return self._cache[key]
        task = self._inflight.get(key)
        owner = task is None
        if owner:
            task = asyncio.create_task(self._consensus(text))
            self._inflight[key] = task
            task.add_done_callback(lambda _t, k=key: self._inflight.pop(k, None))
        try:
            rule = await asyncio.shield(task)
        except Exception:
            if owner:
                self.stats["failed"] += 1
            raise
        if owner:  # count/persist each distinct rule text once
            self.stats["compiled"] += 1
            self._cache[key] = rule
            self._save_cache()
        unknown = unknown_facts(rule["when"])
        if unknown:
            log.info("rule reads facts outside the keyword table (treated as missing): %s", unknown)
        return rule

    async def compile_ruleset(self, raw: dict) -> Ruleset:
        base = Ruleset.default_only(raw)
        raw_rules = [r for r in (raw.get("rules") or []) if isinstance(r, dict)]
        enabled = [r for r in raw_rules if r.get("enabled") is True]
        results = await asyncio.gather(*(self.compile_text(str(r.get("text", ""))) for r in enabled),
                                       return_exceptions=True)
        compiled: list[CompiledRule] = []
        failures = []
        for r, res in zip(enabled, results):
            if isinstance(res, BaseException):
                failures.append((r.get("id"), res))
                continue
            compiled.append(CompiledRule(
                id=str(r.get("id")), priority=int(r.get("priority", 0)), enabled=True,
                when=res["when"], decision=res["decision"], reason=res["reason"],
                freeze=res["freeze"], stop=res["stop"], text=str(r.get("text", "")),
            ))
        if failures:
            log.error("rules failed to compile: %s", failures)
            if not compiled and enabled:
                raise CompileError(f"no rule of ruleset {base.version!r} compiled")
        base.rules = sorted(compiled, key=lambda x: x.order_key)
        return base

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
