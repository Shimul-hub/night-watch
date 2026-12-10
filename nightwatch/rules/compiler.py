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
import re
import time
from pathlib import Path
from typing import Any

import httpx

from ..keywords import DECISIONS, KNOWN_FACTS, OPERATORS, REASONS
from .model import CompiledRule, Ruleset
from .prompt import PROMPT_VERSION, batch_prompt, system_prompt, user_prompt

log = logging.getLogger("nightwatch.compiler")

# OpenAI-compatible chat endpoints. A model is written "provider:model";
# a bare name ("anthropic/claude-sonnet-5.5") means OpenRouter.
PROVIDERS: dict[str, tuple[str, str]] = {
    "openrouter": (os.getenv("OPENROUTER_URL", "https://openrouter.ai/api/v1/chat/completions"), "OPENROUTER_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "GEMINI_API_KEY"),
    "cerebras": ("https://api.cerebras.ai/v1/chat/completions", "CEREBRAS_API_KEY"),
}
# Ranked candidates per provider (best first). Only providers with a key are used;
# OpenRouter's paid models only when that account has credit.
CANDIDATES: dict[str, list[str]] = {
    "openrouter": ["anthropic/claude-sonnet-5.5", "openai/gpt-5.2", "google/gemini-3.8-flash"],
    "gemini": ["gemini:gemini-2.5-flash"],
    "groq": ["groq:openai/gpt-oss-120b", "groq:qwen/qwen3.8-27b", "groq:openai/gpt-oss-20b"],
    "cerebras": ["cerebras:gpt-oss-120b"],
}
DEFAULT_FALLBACK = "anthropic/claude-haiku-5.5,groq:openai/gpt-oss-20b"


def split_model(spec: str) -> tuple[str, str, int]:
    """'groq@1:openai/gpt-oss-120b' -> ('groq', 'openai/gpt-oss-120b', 1).
    The @n picks the n-th key of a provider (each key is its own quota)."""
    head, sep, rest = spec.partition(":")
    prov, _, idx = head.partition("@")
    if sep and prov in PROVIDERS and prov != "openrouter":
        return prov, rest, int(idx or 0)
    return "openrouter", spec, 0
CALL_TIMEOUT_S = float(os.getenv("NW_LLM_TIMEOUT_S", "20"))
SOFT_DEADLINE_S = float(os.getenv("NW_SOFT_DEADLINE_S", "4.5"))   # stop waiting for agreement
HARD_DEADLINE_S = float(os.getenv("NW_HARD_DEADLINE_S", "25"))    # give up on primaries
CACHE_PATH = Path(os.getenv("NW_CACHE_PATH", "data/compile_cache.json"))


class CompileError(Exception):
    pass


def _parse_duration(v: str) -> float | None:
    """'26.8s', '1m2.5s', '450ms', '7' -> seconds."""
    import re
    v = v.strip()
    try:
        return float(v)
    except ValueError:
        pass
    total, found = 0.0, False
    for num, unit in re.findall(r"([0-9.]+)(ms|h|m|s)", v):
        found = True
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total if found else None


async def _pick(batch: "asyncio.Future", rid: str) -> dict:
    got = await asyncio.shield(batch)
    if rid not in got:
        raise CompileError(f"rule {rid} missing from batch answer")
    return got[rid]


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
    op = c["op"]
    if op in ("in", "not_in", "contains_any") and isinstance(v, list):
        v = sorted(v, key=lambda z: json.dumps(z, ensure_ascii=False))
    # exact equivalences (every numeric fact is an integer; eq and in share one equality)
    if op == "in" and isinstance(v, list) and len(v) == 1:
        op, v = "eq", v[0]
    if isinstance(v, int) and not isinstance(v, bool):
        if op == "lt":
            op, v = "lte", v - 1
        elif op == "gt":
            op, v = "gte", v + 1
    return {"fact": c["fact"], "op": op, "value": v}


# Same-window feature pairs that differ only in whether the current event counts.
_INCLUSION_PAIRS = {"f.senders_to_cp_60m": "f.payers_60m", "f.out_sum_30m_inc": "f.out_sum_30m"}
_EXCLUDE_CUES = ("not counting this", "not count this", "this one not counted", "this transfer not counted",
                 "excluding this", "not including this", "without counting this", "this one is not counted",
                 "among earlier transfers", "earlier transfers to", "previous transfers to", "prior transfers to")
_INCLUDE_CUES = ("counting this", "including this", "this one included", "this transfer included",
                 "this one counted", "this transfer too", "this one too", "this payment too", "this one also counts")


def repair_inclusion(rule: dict, text: str) -> dict:
    """Deterministic guard for the one distinction models most often miss: the
    desk says explicitly whether the current event counts.  Only acts when the
    text gives a single unambiguous cue and the rule reads exactly one member
    of an inclusive/exclusive pair."""
    low = " ".join(text.lower().split())
    exclude = any(c in low for c in _EXCLUDE_CUES)
    include = any(c in low for c in _INCLUDE_CUES) and not exclude
    if exclude == include:
        return rule
    swap = {}
    for inc, exc in _INCLUSION_PAIRS.items():
        swap[inc if exclude else exc] = exc if exclude else inc
    found = [f for f in _facts(rule["when"]) if f in swap]
    if len(set(found)) != 1:
        return rule

    def walk(c):
        if "all" in c or "any" in c:
            k = "all" if "all" in c else "any"
            return {k: [walk(x) for x in c[k]]}
        if "not" in c:
            return {"not": walk(c["not"])}
        return dict(c, fact=swap.get(c["fact"], c["fact"]))
    log.info("inclusion repair: %s -> %s", found[0], swap[found[0]])
    return dict(rule, when=walk(rule["when"]))


def _facts(c: dict) -> list[str]:
    if "all" in c or "any" in c:
        return [f for x in c.get("all", c.get("any")) for f in _facts(x)]
    if "not" in c:
        return _facts(c["not"])
    return [c["fact"]]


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


def env_keys(name: str) -> list[str]:
    """Keys from NAME (comma-separated) plus NAME1, NAME_2, ... (one per variable),
    de-duplicated, in a stable order."""
    pat = re.compile(rf"^{re.escape(name)}_?(\d+)$")
    numbered = sorted((int(m.group(1)), v) for k, v in os.environ.items() if (m := pat.match(k)))
    out: list[str] = []
    for raw in [os.getenv(name, "")] + [v for _, v in numbered]:
        for k in raw.split(","):
            k = k.strip().strip('"').strip("'").strip()
            if k and k not in out:
                out.append(k)
    return out


# ---------------------------------------------------------------------------
# Compiler
# ---------------------------------------------------------------------------
class RuleCompiler:
    def __init__(self, api_key: str | None = None, models: list[str] | None = None):
        # each provider may have several comma-separated keys (separate quotas)
        self.keys: dict[str, list[str]] = {name: env_keys(env) for name, (_, env) in PROVIDERS.items()}
        if api_key is not None:
            self.keys["openrouter"] = [api_key] if api_key else []
        self.api_key = any(self.keys.values())  # truthy when any provider is configured
        explicit = models or [m.strip() for m in os.getenv("NW_MODELS", "").split(",") if m.strip()]
        self.models = explicit or []
        self._auto_models = not explicit
        self._models_ready = bool(explicit)
        self.fallback_models = [m.strip() for m in os.getenv("NW_FALLBACK_MODELS", DEFAULT_FALLBACK).split(",") if m.strip()]
        self._system = system_prompt()
        self.stats = {"compiled": 0, "cache_hits": 0, "consensus": 0, "no_consensus": 0,
                      "fallback_used": 0, "failed": 0, "llm_errors": 0}
        self._cache: dict[str, dict] = {}
        self._inflight: dict[str, asyncio.Future] = {}
        self._cool_until: dict[str, float] = {}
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

    async def _resolve_models(self) -> None:
        """Choose the ensemble from the keys present (once, lazily)."""
        if self._models_ready:
            return
        chosen: list[str] = []
        if self.keys["openrouter"]:
            try:
                r = await self._http().get("https://openrouter.ai/api/v1/credits",
                                           headers={"Authorization": f"Bearer {self.keys['openrouter'][0]}"})
                d = r.json()["data"]
                if float(d["total_credits"]) - float(d["total_usage"]) > 0.5:
                    chosen += CANDIDATES["openrouter"]
                else:
                    log.warning("OpenRouter account has no credit: paid models disabled")
            except Exception:  # noqa: BLE001
                log.exception("could not read OpenRouter credit; trying its models anyway")
                chosen += CANDIDATES["openrouter"]
        for prov in ("gemini", "groq", "cerebras"):
            for spec in CANDIDATES[prov]:
                _, model_id, _ = split_model(spec)
                for i in range(len(self.keys[prov])):  # same model on every key = more quota
                    chosen.append(f"{prov}@{i}:{model_id}" if i else spec)
        self.models = chosen
        self.fallback_models = [m for m in self.fallback_models
                                if len(self.keys[split_model(m)[0]]) > split_model(m)[2] and m not in self.models]
        self._models_ready = True
        log.info("rule-compiler ensemble: %s (fallback %s)", self.models, self.fallback_models)

    # -- one model call ---------------------------------------------------
    def _payload(self, provider: str, model_id: str, user: str, max_tokens: int) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model_id,
            "temperature": 0,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": (
                    [{"type": "text", "text": self._system, "cache_control": {"type": "ephemeral"}}]
                    if provider == "openrouter" and model_id.startswith("anthropic/") else self._system)},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
        }
        if provider == "openrouter" and model_id.startswith(("openai/gpt-5", "google/gemini")):
            payload["reasoning"] = {"effort": "low"}
        elif provider in ("groq", "cerebras") and "gpt-oss" in model_id:
            payload["reasoning_effort"] = "low"
        elif provider == "groq" and model_id.startswith("qwen/"):
            payload["reasoning_effort"] = "none"
        elif provider == "gemini":
            payload["reasoning_effort"] = "low"
        return payload

    def _cooldown_from(self, model: str, resp: httpx.Response) -> None:
        """Remember when a rate-limited model may be used again."""
        wait = 10.0
        for h in ("retry-after", "x-ratelimit-reset-tokens", "x-ratelimit-reset-requests"):
            v = resp.headers.get(h)
            if v:
                wait = _parse_duration(v) or wait
                break
        self._cool_until[model] = time.monotonic() + min(wait, 90.0)

    async def _ask(self, model: str, user: str, max_tokens: int = 2000) -> Any:
        provider, model_id, key_idx = split_model(model)
        url, _ = PROVIDERS[provider]
        keys = self.keys.get(provider) or []
        key = keys[key_idx] if key_idx < len(keys) else ""
        if not key:
            raise CompileError(f"no API key for provider {provider}")
        t0 = time.perf_counter()
        async with self._gate:  # smooth bursts of concurrent nights (provider rate limits)
            r = await self._http().post(url, json=self._payload(provider, model_id, user, max_tokens),
                                        headers={"Authorization": f"Bearer {key}", "X-Title": "night-watch"})
        if r.status_code == 429:
            self._cooldown_from(model, r)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"].get("content") or ""
        out = _extract_json(content)
        log.info("model %s answered in %.2fs", model, time.perf_counter() - t0)
        return out

    async def _ask_retry(self, model: str, user: str, parse, until: float, max_tokens: int = 2000) -> Any:
        """One model; retried on transient/format errors while time remains.
        A rate limit is not retried here: the router moves on to another model."""
        loop = asyncio.get_running_loop()
        last: Exception | None = None
        for attempt in range(3):
            remaining = until - loop.time()
            if remaining < 1.0:
                break
            try:
                return parse(await asyncio.wait_for(self._ask(model, user, max_tokens), timeout=remaining))
            except httpx.HTTPStatusError as e:
                last = e
                self.stats["llm_errors"] += 1
                code, body = e.response.status_code, e.response.text[:300]
                log.warning("model %s HTTP %s: %s", model, code, body)
                if code == 429:
                    break
                transient = code >= 500 or (code == 402 and "in-flight" in body)
                if not transient:
                    break
                await asyncio.sleep(min(2.0, 0.6 * (attempt + 1)))
                continue
            except (CompileError, ValueError, KeyError, TypeError, httpx.HTTPError, asyncio.TimeoutError) as e:
                last = e
                self.stats["llm_errors"] += 1
                log.warning("model %s failed: %r", model, e)
            await asyncio.sleep(0.2 * (attempt + 1))
        raise CompileError(f"{model}: {last!r}")

    # -- strategies --------------------------------------------------------
    @property
    def strategy(self) -> str:
        forced = os.getenv("NW_STRATEGY")
        if forced in ("consensus", "route"):
            return forced
        # vote whenever there are at least 3 independent slots (paid models or extra keys)
        return "consensus" if len(self.models) >= 3 and (
            any(split_model(m)[0] == "openrouter" for m in self.models[:3])
            or sum(1 for m in self.models if split_model(m)[1] == split_model(self.models[0])[1]) >= 3
        ) else "route"

    def _ranked_available(self) -> list[str]:
        now = time.monotonic()
        ranked = self.models + [m for m in self.fallback_models if m not in self.models]
        ready = [m for m in ranked if self._cool_until.get(m, 0) <= now]
        cooling = sorted((m for m in ranked if m not in ready), key=lambda m: self._cool_until.get(m, 0))
        return ready + cooling

    async def _route(self, user: str, parse, max_tokens: int) -> Any:
        """Free-tier mode: best model that is not rate-limited; on a rate limit
        move to the next one; if all are cooling, wait for the first to recover."""
        loop = asyncio.get_running_loop()
        until = loop.time() + HARD_DEADLINE_S
        errors: list[str] = []
        for _round in range(2):
            for m in self._ranked_available():
                wait = self._cool_until.get(m, 0) - time.monotonic()
                if wait > 0:
                    if loop.time() + wait > until - 2:
                        continue
                    await asyncio.sleep(wait)
                try:
                    return await self._ask_retry(m, user, parse, until, max_tokens)
                except CompileError as e:
                    errors.append(str(e)[:200])
                if loop.time() > until - 1:
                    break
        raise CompileError("all models failed: " + "; ".join(errors))

    def _voters(self) -> list[str]:
        """Up to 3 slots to vote: paid ensemble when available, otherwise the best
        free model on different keys (its sampling noise is outvoted)."""
        if any(split_model(m)[0] == "openrouter" for m in self.models[:3]):
            return self.models[:3]
        return self._ranked_available()[:3]

    async def _consensus(self, user: str, parse, merge, max_tokens: int) -> Any:
        """Ask several slots in parallel; finish early when two agree completely,
        otherwise merge (majority per rule) whatever arrived by the soft deadline."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        hard_until, soft_until = start + HARD_DEADLINE_S, start + SOFT_DEADLINE_S
        voters = self._voters()
        tasks = {asyncio.create_task(self._ask_retry(m, user, parse, hard_until, max_tokens)): rank
                 for rank, m in enumerate(voters)}
        results: list[tuple[int, Any]] = []
        try:
            pending = set(tasks)
            while pending:
                timeout = max(0.0, soft_until - loop.time()) if results else None
                done, pending = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break
                for t in done:
                    try:
                        results.append((tasks[t], t.result()))
                    except Exception:  # noqa: BLE001
                        pass
                if not results:
                    continue
                merged, unanimous = merge(results, len(voters))
                if unanimous:
                    self.stats["consensus"] += 1
                    return merged
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
        if results:
            self.stats["no_consensus"] += 1
            return merge(results, len(voters))[0]
        self.stats["fallback_used"] += 1
        return await self._route(user, parse, max_tokens)

    async def _solve(self, user: str, parse, vote_key, max_tokens: int = 2000) -> Any:
        if not self.api_key:
            raise CompileError("no LLM API key configured")
        await self._resolve_models()
        if not self.models and not self.fallback_models:
            raise CompileError("no usable LLM model")
        if self.strategy == "consensus":
            return await self._consensus(user, parse, vote_key, max_tokens)
        return await self._route(user, parse, max_tokens)

    @staticmethod
    def merge_single(results: list[tuple[int, dict]], n: int) -> tuple[dict, bool]:
        """Majority over canonical forms; ties go to the better-ranked slot.
        'Settled' once a majority of the voters agree."""
        if not results:
            return None, False
        groups: dict[str, list[tuple[int, dict]]] = {}
        for rank, rule in results:
            groups.setdefault(canonical_key(rule), []).append((rank, rule))
        best = max(groups.values(), key=lambda g: (len(g), -min(r for r, _ in g)))
        settled = len(best) >= max(2, n // 2 + 1) or (n == 1 and len(best) == 1)
        return min(best, key=lambda x: x[0])[1], settled

    @staticmethod
    def merge_batch(results: list[tuple[int, dict]], n: int) -> tuple[dict, bool]:
        ids = {rid for _, res in results for rid in res}
        out, settled = {}, True
        for rid in ids:
            votes = [(rank, res[rid]) for rank, res in results if rid in res]
            out[rid], ok = RuleCompiler.merge_single(votes, n)
            settled = settled and ok
        return out, settled and bool(out)

    # -- public API ----------------------------------------------------------
    def _remember(self, text: str, rule: dict) -> dict:
        rule = repair_inclusion(rule, text)
        self._cache[self.text_key(text)] = rule
        self.stats["compiled"] += 1
        unknown = unknown_facts(rule["when"])
        if unknown:
            log.info("rule reads facts outside the keyword table (treated as missing): %s", unknown)
        return rule

    async def compile_text(self, text: str) -> dict:
        key = self.text_key(text)
        if key in self._cache:
            self.stats["cache_hits"] += 1
            return self._cache[key]
        fut = self._inflight.get(key)
        if fut is not None:
            try:
                return await asyncio.shield(fut)
            except Exception:  # noqa: BLE001 - a peer's batch failed: compile it ourselves
                if key in self._cache:
                    return self._cache[key]
                fut = self._inflight.get(key)
                if fut is not None and not fut.done():
                    return await asyncio.shield(fut)
        task = asyncio.ensure_future(self._solve(user_prompt(text), clean_rule, self.merge_single))
        self._inflight[key] = task
        try:
            rule = await asyncio.shield(task)
        except Exception:
            self.stats["failed"] += 1
            raise
        finally:
            self._inflight.pop(key, None)
        rule = self._remember(text, rule)
        self._save_cache()
        return rule

    async def _compile_batch(self, texts: dict[str, str]) -> dict[str, dict]:
        """All uncached rules of a ruleset in ONE call (one system prompt per
        ruleset instead of per rule).  Returns the rules that came back valid."""
        def parse(obj: Any) -> dict[str, dict]:
            # accept {"R-1": rule}, {"rules": {...}}, {"rules": [{"id":..., ...}]}, [{"id":...}]
            if isinstance(obj, dict) and len(obj) == 1 and isinstance(next(iter(obj.values())), (dict, list)) \
                    and next(iter(obj)) not in texts:
                obj = next(iter(obj.values()))
            if isinstance(obj, list):
                ids = list(texts)
                obj = {str(x.get("id", ids[i] if i < len(ids) else i)): x
                       for i, x in enumerate(obj) if isinstance(x, dict)}
            if not isinstance(obj, dict):
                raise CompileError("batch answer is not an object")
            out = {}
            for rid in texts:
                item = obj.get(rid)
                if isinstance(item, dict) and "rule" in item and isinstance(item["rule"], dict):
                    item = item["rule"]
                try:
                    out[rid] = clean_rule(item)
                except CompileError:
                    pass
            if not out:
                raise CompileError("no valid rule in batch answer")
            return out

        return await self._solve(batch_prompt(texts), parse, self.merge_batch,
                                 max_tokens=min(8000, 700 * len(texts) + 600))

    async def compile_ruleset(self, raw: dict) -> Ruleset:
        base = Ruleset.default_only(raw)
        rules_in = raw.get("rules")
        raw_rules = [r for r in (rules_in if isinstance(rules_in, list) else []) if isinstance(r, dict)]
        enabled = [r for r in raw_rules if r.get("enabled") is True]
        texts = {str(r.get("id")): str(r.get("text", "")) for r in enabled}

        # 1) one batched call for the texts nobody has compiled or is compiling
        todo = {rid: t for rid, t in texts.items()
                if self.text_key(t) not in self._cache and self.text_key(t) not in self._inflight}
        if len(todo) >= 2 and self.api_key:
            keys = {rid: self.text_key(t) for rid, t in todo.items()}
            batch = asyncio.ensure_future(self._compile_batch(todo))
            for rid, k in keys.items():  # concurrent nights wait on the batch, not a new call
                self._inflight[k] = asyncio.ensure_future(_pick(batch, rid))
            try:
                got = await asyncio.shield(batch)
                for rid, rule in got.items():
                    self._remember(todo[rid], rule)
                self._save_cache()
            except Exception as e:  # noqa: BLE001 - fall back to per-rule compilation
                log.warning("batch compile failed (%s); compiling rules one by one", e)
            finally:
                for k in keys.values():
                    self._inflight.pop(k, None)

        # 2) anything still missing (or a single rule) is compiled individually
        results = await asyncio.gather(*(self.compile_text(t) for t in texts.values()), return_exceptions=True)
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
