# Night Watch

**A real-time fraud decision engine for Byte City Bank.** It reads the risk desk's rules in plain English, compiles them into exact executable rules, and decides on every transaction of a messy, out-of-order banking night within milliseconds.

*Byte City AI Hackathon · RUET CSE Fest 2K27 · Mission 01*

| | |
|---|---|
| **Live service** | https://night-watch-07wa.onrender.com |
| **Try it in the browser** | https://night-watch-07wa.onrender.com/docs (three ready-to-send examples) |
| **Health** | `GET /health` → `{"status":"ok"}` |
| **Decisions** | `POST /decide`: one event in, one decision out |

---

## Verified results

Every number below was measured against the **live deployment** unless marked *local*, with real LLM rule compilation and no precompiled answers.

| Check | Result |
|---|---|
| Night 0 (official practice night P-03), 3 nights in parallel | **120 / 120** checks |
| 22-night adversarial suite + Night 0, 2 copies in parallel | **1486 / 1486** checks |
| Same suite, 5 copies of every night at once (115 sessions) *local* | **3715 / 3715** checks |
| 30-request out-of-order rush-hour burst, fresh sessions, 3 runs | **190 / 190** every run |
| Differential test: 36 hard rule wordings in random nights vs. a reference engine | **8808 / 8808** checks, 36 / 36 wordings |
| Fuzzing: 6000 malformed or mutated events *local* | **0** crashes, **0** HTTP 500s |
| Latency, normal load | p50 **79 ms**, p95 **135 ms** |
| Offline test suite (`pytest`) | **26 / 26** pass |

---

## What it does

A night arrives as a stream of events: logins, SIM swaps, transfers, cash-outs, card payments, analyst verdicts. The network is messy, so events arrive **late, twice, out of order, or never**. For every event the service must:

1. **Put the night back in order**: buffer early events, wait at most `gap_timeout_ms` for a missing one, then give it up for good.
2. **Keep the books exact**: balances, holds, releases, captures, freezes, hourly analyst capacity.
3. **Understand the live rules**: the desk speaks each rule in English, and rules can change mid-night.
4. **Answer once and exactly**: decision, reasons, matched rules, actions, balance, and every fact the rules read. A duplicate gets the identical answer.

## Architecture

```
                ┌──────────────── FastAPI · one asyncio process ────────────────┐
 POST /decide ─▶│ parse ─▶ validate ─▶ session lookup        (400 / 409 codes)  │
                │                        │                                      │
                │                        ▼                                      │
                │   Sequencer  (one per night, no global lock)                  │
                │     reorder buffer · gap timeout · give-up · STALE_SEQ        │
                │     single-flight duplicates · PAYLOAD_MISMATCH               │
                │                        │  strictly in seq order               │
                │                        ▼                                      │
                │   Decision pipeline (Problem Statement §10.2)                 │
                │     money in → frozen → funds → RULES → capacity → freeze     │
                │     → apply & store                                           │
                │            │                              ▲ awaits (≤ budget) │
                │            ▼                              │                   │
                │   Fact engine                    Rule compiler                │
                │     49 features from one           English → rule JSON        │
                │     declarative table              3-way vote across keys     │
                │     8 built-in facts               grammar validation         │
                │     lazy + memoised                content-addressed cache    │
                └───────────────────────────────────────────────────────────────┘
```

### Rule compilation: turning English into exact rules

The desk's rules arrive as spoken English, for example: *"Decline it as an account takeover and freeze the account when the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee they have never paid before, and …"*.

* **The keyword table is data.** `nightwatch/keywords.py` defines every fact and feature once. The same table drives the fact engine, the validator and the LLM prompt, so they can never disagree.
* **A vote on every rule.** Each ruleset is compiled in one batched call on three independent LLM slots in parallel (the same model on different API keys, temperature 0). Every answer is validated against the grammar and reduced to a canonical form that keeps the meaning, and **each rule takes the form most voters agree on**. One call's random slip is outvoted.
* **Rate-limit aware.** Every (model, key) pair is its own budget. `retry-after` and `x-ratelimit-reset-*` headers put a slot on cooldown, and work moves to the next free slot or a fallback model.
* **Never on the critical path.** `SESSION_START` and `RULES_UPDATE` are acknowledged immediately. Compilation runs in the background, and the first event that needs the rules waits for them within its own time budget.
* **Safe failure (Rule Language §1.8).** If a starting ruleset cannot be compiled, the night runs on its default. If an update fails, the previous ruleset stays live.
* **Cached by content.** Identical rule texts compile once and are shared across concurrent nights.

### Exact rule semantics

* Strict types: `true` is never `1`. A missing fact makes every operator false except `is_missing`.
* `contains_any` compares after Unicode NFC normalisation and lower-casing, so Bangla text matches however it was typed.
* Rules run in `(priority, id)` order until a matching `stop` rule. The **most severe** matched decision wins (`DECLINE > HOLD > APPROVE`). `reason_codes` lists the matched reasons in order, without duplicates. A freeze applies only on a final DECLINE.
* `facts` carries every feature and built-in fact read by any enabled rule, even when evaluation short-circuits, as the spec requires.

### Robustness

* **Strict validation** with the exact error codes: `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`, `STALE_SEQ`, `PAYLOAD_MISMATCH`. A rejected event changes nothing.
* **Isolation:** every night is independent, and the same account IDs in two nights never share state.
* **Crash recovery (optional):** with `NW_JOURNAL_PATH` set, every applied event is journalled before its answer leaves. After a restart, the night is rebuilt and duplicates still get their original answers.
* **Always awake:** on free hosting the service pings its own public `/health`, so it never sleeps between events.

## Testing

| Layer | What it proves |
|---|---|
| `tests/test_engine.py` | Hand-written hard cases: holds, verdicts, capacity, freeze, INTERNAL transfers, insufficient funds, duplicates, stale seqs, gap timeout, out-of-order waves, every validation error |
| `tests/test_differential_features.py` | All features against an **independent reference implementation** on 400 random histories at window edges (±1 s), value and type. Mutation-tested |
| `tests/test_chaos.py` | Random nights with shuffled waves and duplicates must equal in-order runs. A ledger oracle re-derives every balance, and a delta-debugging minimiser shrinks any failure |
| `tests/test_rules_lifecycle.py` | Compile failure on start and update, slow compiles, partial rulesets, disabled rules |
| `tests/test_recovery.py` | Crash mid-night, then journal replay gives identical answers. Torn records are skipped |
| `tools/replay.py` | Plays nights exactly as the grader does (waves, stagger, parallel nights, timed late deliveries) and scores every graded field |
| `tools/differential.py` | Hard rule wordings in random nights, compared field by field with a reference engine |
| `tools/fuzz.py` | 6000 malformed and mutated events: never a 500, never an exception |
| `tools/bench_batch.py`, `tools/paraphrase_check.py` | Compiler accuracy and consistency across paraphrases |

```bash
pip install -r requirements-dev.txt
python -m pytest -q                                                       # offline, deterministic
python tools/replay.py nights/Night_Watch_Night_0.json --url https://night-watch-07wa.onrender.com
python tools/replay.py nights/monster_suite.json --url https://night-watch-07wa.onrender.com --sessions 2
python tools/differential.py https://night-watch-07wa.onrender.com
python tools/fuzz.py
```

## Run it yourself

```bash
pip install -r requirements.txt
echo GROQ_API_KEY=gsk_key1,gsk_key2,gsk_key3 > .env      # never commit this file
uvicorn nightwatch.app:app --port 8000 --workers 1       # exactly ONE worker: nights live in memory
```

Or with Docker:

```bash
docker build -t night-watch .
docker run -p 8000:8000 -e GROQ_API_KEY=gsk_... night-watch
```

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `GROQ_API_KEY`, `GROQ_API_KEY1`, `GROQ_API_KEY2`, … | none | Groq keys, comma-separated or one per variable. Each key is an independent rate-limit budget |
| `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `CEREBRAS_API_KEY` | none | Optional further providers (same multi-key format) |
| `NW_MODELS` | auto | Override the model ranking, e.g. `groq:openai/gpt-oss-120b` |
| `NW_STRATEGY` | auto | `consensus` (vote) or `route` (single fastest slot) |
| `NW_SOFT_DEADLINE_S` / `NW_HARD_DEADLINE_S` | `4.5` / `25` | Stop waiting for agreement / give up on primary models |
| `NW_DECISION_POLICY` | `severity` | `severity` or `first` |
| `NW_KEEPALIVE_S` | `240` | Self-ping interval of the public `/health`. `0` disables |
| `NW_JOURNAL_PATH` | off | Write-ahead journal for crash recovery (point it at a persistent disk) |
| `NW_CACHE_PATH` | `data/compile_cache.json` | Persistent compile cache |
| `LOG_LEVEL` | `INFO` | Logging level |

## Deployment

Docker image on **Render** (Singapore region, one instance, health check `/health`). `render.yaml` describes the service. API keys are set in the Render dashboard and never committed. `GET /stats` shows live counters and the compiler's health.

## Project layout

```
nightwatch/
  app.py            HTTP layer, /docs examples, keep-alive
  service.py        request handling and the 7-step decision pipeline
  session.py        per-night sequencer: reorder, gap timeout, idempotency
  ledger.py         balances, holds, freezes, hourly analyst capacity
  facts.py          feature engine over the night's history
  keywords.py       the keyword table as data (single source of truth)
  validation.py     strict request validation and error codes
  journal.py        write-ahead journal for crash recovery
  rules/
    compiler.py     LLM compilation, voting, validation, caching, routing
    prompt.py       compiler prompt, generated from the keyword table
    evaluator.py    exact operator semantics
    model.py        rule ordering, stop flags, combining matches
tests/              offline test suite and hard rule wordings
tools/              replay, differential, fuzz and benchmark tools
nights/             Night 0 and the 22-night adversarial suite
```

## Design decisions and trade-offs

* **Python + asyncio, one process.** A night's state must be consistent, so all nights live in one process, and each night's sequencer serialises its own events. Python keeps the domain code close to the spec's wording; median latency is under 100 ms.
* **LLM compilation with voting, rather than a hand-written parser.** Hidden nights use *"other wording and other rules"*. A grammar of English phrasings misreads what it has never seen without noticing. An LLM generalises, and voting plus strict validation removes most of its noise. The cost is an external dependency, mitigated with several keys, cooldown routing, caching and safe fallbacks.
* **ACK, then compile.** The spec says the expected answer to a ruleset is always `ACK`, so compilation never delays it. The failure semantics of §1.8 are kept exactly.
* **In-memory state.** Nights are short, isolated and never resumed. The optional journal covers crashes when a persistent disk is available.

## AI tools used

* **Claude Code** (Anthropic), an AI coding assistant, was used to design, write and test this service, as the rulebook allows. Every team member can explain the code.
* At runtime, LLMs (OpenAI gpt-oss-120b via Groq, with qwen and gpt-oss-20b as fallbacks) **only translate the risk desk's English rule texts** into the rule language. Every decision, balance and fact is computed by deterministic code. Nothing is hard-coded: there are no stored answers and no special cases for any night.

## Credits

Built with FastAPI, Uvicorn, Starlette, Pydantic, httpx and pytest (open source, MIT/BSD licensed). LLM inference by Groq.
