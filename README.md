# Night Watch

Deterministic, stateful banking fraud-rule engine for the RUET CSE Fest 2K27
BYTE CITY AI Hackathon, Mission 01.

The service exposes exactly two endpoints:

- `GET /health` -> `200 {"status":"ok"}` (cheap, no external calls)
- `POST /decide` -> one event in, one response out, synchronously

Runtime decisions are deterministic. Rule text is compiled into a validated AST
by a deterministic parser at `SESSION_START` / `RULES_UPDATE` time. No LLM or
external AI service is used at runtime or compile time.

## Tech stack

- Python 3.11+
- FastAPI + Uvicorn (exactly one worker, in-memory state)
- httpx (test transport)
- pytest / pytest-asyncio
- Deterministic parser for rule compilation (no external model calls)

## Layout

```text
night-watch/
├── main.py          # FastAPI app: /health, /decide, error mapping, failure guard
├── validate.py      # Hand-written schema-table validation (no Pydantic coercion)
├── session.py       # Session state, ordering queue, gap timer, idempotency
├── ledger.py        # Balances, holds, freezes, capacity, verdict effects
├── compiler.py      # English -> validated AST (deterministic parser)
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
cp .env.example .env
```

`.env` is git-ignored. On a host, set the same names as environment variables
instead of shipping a file.

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `NIGHTWATCH_COMPILE_BUDGET_S` | `5.5` | Hard budget for one ruleset compile. |
| `NIGHTWATCH_REQUEST_WAIT_S` | `7.0` | Per-request wait ceiling. |
| `NIGHTWATCH_LOG_LEVEL` | `INFO` | Log level. |

Rule compilation is deterministic and offline: the same spoken-English rule
always yields the same AST, with no network call and no model in the loop.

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

`tests/conftest.py` keeps the suite fast, offline and deterministic. The same
compiler path is exercised by the corpus test and by the rule rules in the API
tests.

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

- The original plan used **Google Gemini** for English-to-AST rule compilation
  (Gemini was the intended provider). In practice the available Gemini
  endpoints were unstable in this environment (repeated 404/503 and connect
  timeouts), and there was not enough time to stabilise a reliable provider
  integration before submission. We therefore shipped the **deterministic
  parser** as the sole compiler: it covers every phrasing in the official Rule
  Language and the full Night 0 scenario, is fully offline, and never sends
  event data or memos to any model. The code keeps a single, well-isolated
  compile entry point (`_compile_one` in `compiler.py`) so a provider can be
  re-added later without touching runtime logic.


- Implementation assistance: **DeepSeek V4.1 Flash Free** and **Nvidia Nemotron**.
- Libraries and services: [FastAPI](https://fastapi.tiangolo.com/),
  [Uvicorn](https://www.uvicorn.org/), [httpx](https://www.python-httpx.org/),
  [pytest](https://pytest.org/), and
  [pytest-asyncio](https://pytest-asyncio.readthedocs.io/).
- Problem statement, rule language and Night 0 scenario: RUET CSE Fest 2K27
  BYTE CITY AI Hackathon organisers.

## Deployment

- Live URL: **https://night-watch-api.fly.dev**
- Host: Fly.io, single machine (`shared-cpu-1x`, 1GB), region `sin`, always-on
  (`auto_stop_machines = false`, `min_machines_running = 1`).
- Commit hash of the deployed version: `8c49e06` (run `git rev-parse HEAD` to
  confirm).
- No secrets in the repo; environment variables are set via `fly secrets`.

## Deployment notes

- Build a fresh commit and deploy only once; do not redeploy during an active
  evaluation window.
- Set secrets in the host environment; never commit `.env`.
- Use exactly one always-on instance with public HTTPS.
- Keep an external uptime monitor on `/health` for the whole evaluation window.
- In-memory state is lost on restart, so the host must not sleep or restart
  mid-night.
