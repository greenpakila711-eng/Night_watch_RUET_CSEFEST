# Night Watch

Deterministic, stateful banking fraud-rule engine for the RUET CSE Fest 2K27
BYTE CITY AI Hackathon, Mission 01.

The service exposes exactly two endpoints:

- `GET /health` -> `200 {"status":"ok"}` (cheap, never touches an LLM)
- `POST /decide` -> one event in, one response out, synchronously

Runtime decisions are deterministic. An LLM is used **only** to compile spoken
English rule text into a validated AST at `SESSION_START` / `RULES_UPDATE`
time. Event data and memos are never sent to a model.

## Tech stack

- Python 3.11+
- FastAPI + Uvicorn (exactly one worker, in-memory state)
- httpx (async provider client and test transport)
- pytest / pytest-asyncio
- Google Gemini API for rule compilation, with a deterministic fallback parser

## Layout

```text
night-watch/
├── main.py          # FastAPI app: /health, /decide, error mapping, failure guard
├── validate.py      # Hand-written schema-table validation (no Pydantic coercion)
├── session.py       # Session state, ordering queue, gap timer, idempotency
├── ledger.py        # Balances, holds, freezes, capacity, verdict effects
├── compiler.py      # English -> validated AST (Gemini + deterministic fallback)
├── rules.py         # AST evaluator, priority/stop, combine_matches()
├── facts.py         # Event-field facts, built-in facts, fact resolver
├── features.py      # Declarative feature registry + generic evaluator
├── keywords.json    # Keyword table extracted from the Rule Language PDF
├── config.py        # Environment variables
├── tools/extract_keywords.py
├── tests/
│   ├── runner.py            # Replays Night-0-format scenarios (in-process or public URL)
│   ├── scenarios/night_0.json
│   ├── test_night0.py       # Golden P-03 replay
│   ├── test_compiler.py     # Official R-1/R-2 ASTs + phrasing corpus
│   ├── test_engine.py       # Operators, facts, features, rule combination
│   └── test_api.py          # Validation, ledger, ordering, idempotency, isolation
├── requirements.txt
├── Dockerfile
├── run.sh
└── .env.example
```

## Setup

```bash
cd night-watch
python3.11 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then fill GEMINI_API_KEY
```

`.env` is git-ignored. On a host, set the same names as environment variables
instead of shipping a file.

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | empty | Provider key. Empty means deterministic-only. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Primary compile model. |
| `GEMINI_FALLBACK_MODEL` | `gemini-3.7-flash` | Retry model while budget remains. |
| `NIGHTWATCH_LLM_ENABLED` | `1` | Set `0` to force the deterministic compiler. |
| `NIGHTWATCH_DISABLE_LLM` | `0` | Set `1` to force the deterministic compiler. |
| `NIGHTWATCH_COMPILE_BUDGET_S` | `5.5` | Hard budget for one ruleset compile. |
| `NIGHTWATCH_REQUEST_WAIT_S` | `7.0` | Per-request wait ceiling. |
| `NIGHTWATCH_LOG_LEVEL` | `INFO` | Log level. |

Model identifiers are configuration, never hard-coded business logic. The
provider is warmed up at startup, but `/health` and compilation are not gated
on provider availability.

## Run

```bash
./run.sh                      # uvicorn main:app --workers 1
# or
uvicorn main:app --host 0.0.0.0 --port "$PORT" --workers 1
```

```bash
curl -i http://localhost:8000/health
curl -i -X POST http://localhost:8000/decide \
  -H 'Content-Type: application/json' --data @event.json
```

One worker is required: all session state lives in memory. Do not run multiple
workers, multiple instances or an autoscaling/serverless deployment.

## Tests

```bash
.venv/bin/pytest -q
```

`tests/conftest.py` sets `NIGHTWATCH_DISABLE_LLM=1` so the suite is fast,
offline and deterministic. The same compiler path is exercised by the corpus
test and by the rule rules in the API tests.

### Scenario runner

Replay a Night-0-format file in-process:

```bash
.venv/bin/python -m tests.runner tests/scenarios/night_0.json
```

or against a deployed URL:

```bash
.venv/bin/python -m tests.runner tests/scenarios/night_0.json --url https://your-host
```

`seq` waves are sent one at a time; consecutive non-`seq` waves are sent
concurrently in their listed `order` with a small stagger. Add `--shuffle` for
burst tests. The runner compares status and documented response fields
separately (`decision`, `reason_codes`, `matched_rules`, `actions`,
`balance_after`, and each value in `facts`); `explanation` is required but not
compared.

## Ledger and pipeline

Every valid money event follows the published order:

1. Money in -> credit, `APPROVE ["NONE"]` (even on a frozen account).
2. Frozen account -> `DECLINE ["ACCOUNT_FROZEN"]`.
3. Insufficient available balance -> `DECLINE ["INSUFFICIENT_FUNDS"]`.
4. Compute facts and evaluate the live ruleset.
5. HOLD capacity per Dhaka hour; over capacity becomes `APPROVE` with
   `["HOLD_CAPACITY_EXCEEDED"]`.
6. Freeze on a final DECLINE whose matched DECLINE rule says `freeze: true`.
7. Apply and store: APPROVE debits, HOLD reserves, DECLINE changes nothing.

A FRAUD verdict releases a still-open hold back to the sender; LEGIT captures
it and, for an INTERNAL transfer, credits the receiver. Verdicts are applied
once per `ref_seq`, and a FRAUD verdict on a processed TRANSFER marks the payee
as confirmed-fraud from then on.

## Assumptions (isolated and documented)

The official documents are silent or ambiguous in a few places. These are the
isolated choices this implementation makes:

1. **Multiple matches** (`combine_matches`): the final decision is the most
   severe matched decision (`DECLINE > HOLD > APPROVE`). Reasons are the
   matched rules' reasons in evaluation order, de-duplicated; `NONE` is dropped
   when another reason is present. If no rule matched, the ruleset default is
   used. This is provisional because Night 0 has a single match.
2. **Unknown facts/features** are accepted by the compiler as `UNDEFINED:*` and
   are simply missing at runtime. They never cause `422`.
3. **Whole-number floats** such as `100.0` are rejected as `INVALID_FIELD`
   (`amount` must be a true JSON integer).
4. **Duplicate payload comparison** uses canonical JSON excluding
   `received_at` and undocumented fields, preserving type and value
   differences.
5. **Compile failure**: a ruleset with enabled rules and no compiled rule gives
   `422 COMPILATION_FAILED`. A `SESSION_START` failure leaves the night with
   its config, accounts and default-only ruleset; a `RULES_UPDATE` failure
   keeps the previous ruleset. An empty/all-disabled ruleset is valid and
   acknowledges.
6. **One bad rule** does not fail the whole ruleset. A previously compiled rule
   with the same id and unchanged text is reused; otherwise the rule is skipped
   and the ruleset is acknowledged. `422` only when no enabled rule compiled.
7. **Gap timer**: a slot is missing only when no valid event with that `seq`
   arrived. A seq currently processing is never given up. The timer starts when
   a higher seq is buffered while `next_seq` is missing and restarts on each
   advance. Late copies of given-up slots get `409 STALE_SEQ`.
8. **Request wait**: pending requests wait about 7 seconds; the compile budget
   is about 5.5 seconds.
9. **FRAUD payee marking** happens only when `ref_seq` points at a processed
   `TRANSFER`.
10. **Fact echo**: responses include every built-in fact and feature read by
    any enabled rule, statically, with `null` for missing. `event.*` fields are
    never echoed.

## AI tools, models and credits

- Implementation assistance: **DeepSeek V4.1 Flash Free** via the OpenCode
  coding agent.
- Rule compilation at runtime: **Google Gemini** via the Gemini API
  (`GEMINI_MODEL` / `GEMINI_FALLBACK_MODEL`, default
  `gemini-3.5-flash-lite` / `gemini-3.7-flash`). Gemini is used only for
  English-to-AST compilation.
- Libraries and services: [FastAPI](https://fastapi.tiangolo.com/),
  [Uvicorn](https://www.uvicorn.org/), [httpx](https://www.python-httpx.org/),
  [pytest](https://pytest.org/), [pytest-asyncio](https://pytest-asyncio.readthedocs.io/),
  and the [Google Gemini API](https://ai.google.dev/).
- Problem statement, rule language and Night 0 scenario: RUET CSE Fest 2K27
  BYTE CITY AI Hackathon organisers.

## Deployment notes

- Build a fresh commit and deploy only once; do not redeploy during an active
  evaluation window.
- Set secrets in the host environment; never commit `.env`.
- Use exactly one always-on instance with public HTTPS and outbound access to
  the Gemini API.
- Keep an external uptime monitor on `/health` for the whole evaluation window.
- In-memory state is lost on restart, so the host must not sleep or restart
  mid-night.
