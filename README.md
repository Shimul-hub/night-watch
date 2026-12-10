# Night Watch — real-time fraud rule engine for Byte City Bank

Byte City AI Hackathon · RUET CSE Fest 2K27 · Mission 01.

A single HTTP service that replays a banking night event by event. For each night it puts the events back in order, keeps the ledger exact, turns the risk desk's **spoken-English rules** into exact executable rules and answers every event with one deterministic decision.

```
GET  /health  -> {"status":"ok"}
POST /decide  -> one event in, one decision out (Problem Statement §7, §8)
GET  /stats   -> operational counters (not used by the grader)
```

## Architecture

```
            ┌──────────────── HTTP (FastAPI, 1 process, asyncio) ────────────────┐
 request ──▶│ parse → validate (400) → session lookup (UNKNOWN_SESSION/ACCOUNT)  │
            │        │                                                          │
            │        ▼                                                          │
            │  Sequencer (per night)                                            │
            │   • reorder buffer, waits for missing seq ≤ gap_timeout_ms        │
            │   • gives up lost seqs → late copies get 409 STALE_SEQ            │
            │   • idempotency: duplicate → stored answer, changed → 409          │
            │        │ strictly in seq order, one pump per night                │
            │        ▼                                                          │
            │  Decision pipeline (§10.2)                                        │
            │   1 money in → 2 frozen → 3 funds → 4 rule engine                 │
            │   → 5 analyst capacity → 6 freeze → 7 apply & store               │
            │        │                                   ▲                      │
            │        ▼                                   │ awaits               │
            │  FactContext (lazy, memoised)        Rule compiler                │
            │   event fields · built-ins ·          English → exact rule JSON   │
            │   40+ history features from a          • LLM ensemble, consensus  │
            │   declarative spec table               • grammar + keyword checks │
            │                                        • content-addressed cache  │
            └───────────────────────────────────────────────────────────────────┘
```

| Module | Responsibility |
|---|---|
| `nightwatch/keywords.py` | The keyword table as **data**: every event field, built-in fact and feature (kind, event types, key, window, whether the current event counts, filter). It drives both the engine and the LLM prompt, so the two can never disagree. |
| `nightwatch/validation.py` | Strict schema validation → `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`. |
| `nightwatch/session.py` | Per-night state and the **Sequencer**: reorder buffer, gap timeout, give-up, `STALE_SEQ`, `PAYLOAD_MISMATCH`, exact duplicate replay. |
| `nightwatch/ledger.py` | Available balance, holds (reserve/release/capture), INTERNAL credits, freezes, hourly analyst capacity (Dhaka clock). |
| `nightwatch/facts.py` | Feature engine: windowed counts, distinct counts (type-aware), sums, maxima, "latest earlier" and "minutes since" over the night's history. |
| `nightwatch/rules/evaluator.py` | Exact boolean semantics: strict types (booleans aren't numbers), missing → false (even for `neq`/`not_in`), NFC + case-folded `contains_any`. |
| `nightwatch/rules/model.py` | Priority/id ordering, stop flags, combining several matches, freeze. |
| `nightwatch/rules/compiler.py` | LLM compilation with consensus, validation, canonicalisation, caching and safe fallbacks. |
| `nightwatch/service.py` | Request handling and the 7-step decision pipeline, plus the explanations. |

### Rule compilation: accurate, deterministic, never blocking

* **Off the critical path.** `SESSION_START` and `RULES_UPDATE` are acknowledged at once (the expected answer is always `ACK`). Compilation runs in the background, and the first event that actually needs the rules waits for it within its own time budget.
* **Multi-provider, any OpenAI-compatible API.** Groq, OpenRouter, Gemini and Cerebras are supported, each with **several API keys** (comma-separated). Every (model, key) pair is its own slot with its own rate-limit budget. The best available model is picked automatically; paid OpenRouter models are used only when the account has credit.
* **Per-rule majority vote.** Three slots compile each ruleset in parallel (all rules of a ruleset in one batched call, temperature 0). Each output is validated against the grammar (operators, value types, enums, freeze only with DECLINE) and reduced to a canonical form that keeps the meaning (all/any flattened and sorted, undefined keywords collapsed to "missing"). **Each rule takes the form most voters agree on**, so the sampling noise of a single call is outvoted. Without agreement by the soft deadline (4.5 s), the best-ranked valid answer is used.
* **Rate-limit aware routing.** `retry-after` and `x-ratelimit-reset-*` headers put a slot on cooldown, and calls move to the next free slot or the fallback models. Identical rule texts compiling at the same moment share one call.
* **Deterministic repairs.** A post-pass fixes the one confusion the models make most: payee-sender features that include versus exclude the current transfer, swapped only when the text has an unambiguous cue.
* **Content-addressed cache.** The same rule text always compiles to the same rule, across concurrent nights and restarts (in memory and on disk).
* **Failure semantics follow the spec (§1.8).** If `SESSION_START` fails, the night runs on the default only. If `RULES_UPDATE` fails, the previous ruleset stays live.

### Combining several matching rules

Rules run in `(priority, id)` order until a matching `stop` rule. The **most severe matched decision wins** (`DECLINE > HOLD > APPROVE`). `reason_codes` lists the matched reasons in evaluation order, without duplicates, with `NONE` dropped when a real reason is present. Freeze applies when the final decision is DECLINE and any matched DECLINE rule freezes. The policy can be switched with `NW_DECISION_POLICY=first`.

## Running

```bash
pip install -r requirements-dev.txt
echo GROQ_API_KEY=gsk_key1,gsk_key2,gsk_key3 > .env   # never commit this file
uvicorn nightwatch.app:app --port 8000 --workers 1
```

**Always use exactly one worker.** Nights are held in memory.

| Env var | Default | Meaning |
|---|---|---|
| `GROQ_API_KEY` (+ `GROQ_API_KEY1`, `GROQ_API_KEY2`, ...) | — | Groq keys, comma-separated or one per numbered variable (each key is an independent rate-limit budget) |
| `OPENROUTER_API_KEY` / `GEMINI_API_KEY` / `CEREBRAS_API_KEY` | — | Optional further providers, comma-separated keys |
| `NW_MODELS` | *(auto)* | Override the model ranking, e.g. `groq:openai/gpt-oss-120b,openrouter:anthropic/claude-sonnet-5.5` |
| `NW_FALLBACK_MODELS` | `anthropic/claude-haiku-5.5,groq:openai/gpt-oss-20b` | Used when every primary slot is cooling down |
| `NW_STRATEGY` | *(auto)* | `consensus` (vote) or `route` (single fastest free slot) |
| `NW_KEEPALIVE_S` | `240` | Self-ping interval of the public `/health` (uses `RENDER_EXTERNAL_URL` or `NW_KEEPALIVE_URL`) so a free instance never sleeps; `0` disables |
| `NW_SOFT_DEADLINE_S` / `NW_HARD_DEADLINE_S` | `4.5` / `25` | Stop waiting for agreement / give up on primaries |
| `NW_DECISION_POLICY` | `severity` | `severity` or `first` |
| `NW_CACHE_PATH` | `data/compile_cache.json` | Persistent compile cache |
| `NW_JOURNAL_PATH` | *(off)* | Write-ahead journal for crash recovery. Point it at a persistent disk, e.g. `/var/data/journal.jsonl` |
| `NW_LLM_CONCURRENCY` | `24` | Max concurrent LLM calls (smooths provider rate limits) |
| `LOG_LEVEL` | `INFO` | Logging level |

### Crash recovery

With `NW_JOURNAL_PATH` set, every applied event, its answer, and every given-up seq is appended to a JSON-lines journal before the answer leaves the process. On restart the journal is replayed through the same deterministic pipeline. Ledgers, holds, freezes, history and live rulesets are rebuilt, and the recorded answers are restored verbatim, so a duplicate sent after a restart still gets its original answer. A record torn by a crash mid-write is skipped safely. To survive container restarts on Render, attach a persistent disk at `/var/data` and also set `NW_CACHE_PATH=/var/data/compile_cache.json`.

## Testing

```bash
python -m pytest -q                                              # engine hard cases (offline)
python tools/replay.py Night_Watch_Night_0.json --seed tests/golden_rules.json --sessions 50
python tools/replay.py Night_Watch_Night_0.json --url https://<deployed>   # against the live service
python tools/replay.py night_watch_monster_suite.json --sessions 5         # 22 adversarial nights, real LLM compile
python tools/bench_batch.py tests/golden_rules.json --size 4               # compiler accuracy, production batching
python tools/bench_models.py tests/golden_rules.json <model,model,...>     # per-model accuracy + latency
```

### Test suite (offline, deterministic: `python -m pytest`)

| Suite | What it proves |
|---|---|
| `test_engine.py` | Hard cases: holds, verdicts, capacity, freeze, INTERNAL, insufficient funds, duplicates, PAYLOAD_MISMATCH, STALE_SEQ, gap timeout, out-of-order waves, every validation error, windows, severity, isolation |
| `test_differential_features.py` | Every feature and built-in fact against an **independent reference implementation**, on 400 random histories packed at window edges (W min, ±1 s), checking both value and type. Mutation-tested: off-by-one windows, rounding, and current-event inclusion are all caught |
| `test_chaos.py` | Random nights replayed with shuffled waves and duplicates (also 12 nights at once on one engine) must equal in-order runs. An independent ledger oracle re-derives every `balance_after`, and a ddmin minimizer shrinks any failure to a minimal repro |
| `test_rules_lifecycle.py` | Compile failure on start or update, slow compiles, partial rulesets, disabled rules |
| `test_recovery.py` | Crash mid-night → journal replay → identical answers, given-up seqs survive, torn records are skipped |

`tools/fuzz.py` sends 6000 mutated and malformed events (wrong types, nulls, missing fields, NaN, deep nesting, broken rulesets): every one must get a proper 4xx/2xx answer, never a 500 or an exception.

`tools/paraphrase_check.py` checks that every wording in `tests/paraphrases.json` compiles to the same (expected) rule.

`tools/replay.py` plays a night the way the grader does (sequential waves, staggered out-of-order blocks, many sessions at once) and scores every graded field. It also runs suite files with many nights (parallel groups, timed late deliveries).

`night_watch_monster_suite.json` has 22 adversarial nights: thresholds at equality, current-event inclusion, missing vs. null vs. empty string, bool vs. int, Unicode NFC, a 30-request out-of-order burst, hold capacity and hour rollover, INTERNAL verdicts, freeze precedence, invalid-seq resurrection, idempotency collisions, cross-session isolation, gap timeout, nested logic, empty groups, priority ties. **Result: 703/703 checks; 3715/3715 with 5 copies of every night (plus Night 0) running concurrently**, all with live LLM compilation.

`tests/golden_rules.json` holds hard phrasings with their exact expected compilation: nesting, `not`, empty lists, type mismatches, undefined windows, plain-word enums, Bangla text.

## Tech stack

* **Python 3.12**, **FastAPI** + **Uvicorn** (one asyncio process), **httpx** (async LLM client)
* **Groq** (OpenAI gpt-oss-120b, with qwen and gpt-oss-20b as fallbacks) for LLM access; OpenRouter (Anthropic Claude, OpenAI GPT, Google Gemini), Gemini and Cerebras also supported.
* **Docker** image, deployed on **Render** (single instance, `/health` health check, auto-deploy from `main`). Interactive API docs with ready examples at `/docs`
* **pytest** for tests

## AI tools used

* **Claude Code** (Anthropic), an AI coding assistant, was used to design, write and test this service, as the rulebook allows. Every team member can explain the code.
* At runtime, LLMs (listed above) **only translate the risk desk's English rule texts** into the rule language. Every decision, balance and feature is computed by deterministic code. Nothing is hard-coded: there are no stored answers and no Night 0 special cases.

## Credits

FastAPI, Uvicorn, Starlette, Pydantic, httpx, pytest (all open source, MIT/BSD licensed); OpenRouter; Anthropic, OpenAI and Google models.
