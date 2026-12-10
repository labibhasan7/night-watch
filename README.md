# Night Watch: real-time rule engine (Byte City AI Hackathon, RUET CSE Fest 2K27)

FastAPI service exposing `GET /health` and `POST /decide`.

## How it works
- **Per-night state** (`app/session.py`): every `session_id` has its own ledger, holds, freezes, history and ruleset.
- **Ordering**: events are applied strictly in `seq` order. An early arrival waits for missing seqs. A missing seq is given up after `gap_timeout_ms` (counted from the earliest waiting arrival). A late copy of a given-up seq gets `409 STALE_SEQ`.
- **Idempotency**: duplicates get the stored first answer (compared without `received_at`). A different payload gets `409 PAYLOAD_MISMATCH`. A duplicate of a still-pending event waits for the same answer.
- **Validation** (`app/validation.py`): `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`. Invalid events change nothing and do not take their seq's turn.
- **Pipeline**: money in → frozen → funds → rules → hold capacity (per Dhaka clock hour) → freeze → apply. Analyst verdicts release or capture holds, credit INTERNAL receivers on LEGIT, and mark payees as confirmed fraud.
- **Rules** (`app/rules.py`): an LLM translates each English rule text into the exact JSON rule language once. Results are cached by text, and identical texts compiling at the same time share one call. Evaluation is deterministic Python following Rule Language §1.4 (strict types, missing facts give false, NFC + lowercase `contains_any`). If compilation fails, the service answers `422 COMPILATION_FAILED` and keeps the previous rules.
- **Facts/features** (`app/features.py`): the full keyword table, computed from the night's history.
- **Several matched rules**: the most severe decision wins (DECLINE > HOLD > APPROVE). `reason_codes` lists the distinct non-NONE reasons in evaluation order. `stop` ends evaluation.

## Run locally
```bash
pip install -r requirements-dev.txt
python -m pytest -q                      # 85 tests incl. exact Night 0 replay
export LLM_PROVIDER=gemini LLM_API_KEY=your_key
python scripts/check_llm.py              # does your LLM translate Night 0 rules exactly?
uvicorn app.main:app --port 8000 --workers 1
python scripts/replay.py http://127.0.0.1:8000
```

## Environment variables
| Var | Values |
|---|---|
| `LLM_PROVIDER` | `gemini` (default), `openai` (or any OpenAI-compatible API via `LLM_BASE_URL`), `anthropic` |
| `LLM_API_KEY` | your key |
| `LLM_MODEL` | optional; defaults `gemini-flash-latest` / `gpt-4.1-mini` / `claude-haiku-4-5` |
| `LLM_THINKING_BUDGET` | optional, Gemini only (e.g. `0` for fastest) |

Always run with **one worker**, because state is kept in memory.
