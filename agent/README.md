# Service Desk Agent

`POST /process` takes one thread (`schema/thread.schema.json`) and returns one ticket (`schema/ticket.schema.json`).

## Run
```bash
cp .env.example .env        # set GROQ_API_KEY (and GEMINI_API_KEY if you have one)
docker compose up --build   # mock tools on :8081, agent on :8000, free model chain by default
```
Without Docker:
```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r agent/requirements.txt -r mock-tools/requirements.txt -r eval/requirements.txt pytest
(cd mock-tools && ../.venv/bin/python app.py) &
(cd agent && set -a && . ../.env && set +a && ../.venv/bin/uvicorn app.main:app --port 8000) &
```

## Evaluate
```bash
# runs the 60 labelled dev threads and the 20-thread holdout, scores both, writes results.json;
# the model chain and the model that answered each thread are read from the agent, not typed in
.venv/bin/python eval/make_results.py --agent http://localhost:8000 --tools http://localhost:8081 --run
.venv/bin/python eval/diff.py                      # every wrong field, with the label's note
.venv/bin/python -m pytest agent/tests -q          # offline robustness tests (duplicates, 429s, flaky tools, injection)
```

## Layout
| File | Role |
|---|---|
| `app/pipeline.py` | Orchestration: lookups, one LLM call, post-rules, booking, one ticket |
| `app/prompt.py` | The extraction prompt (static rules + per-thread calendar, record and thread) |
| `app/llm.py` | OpenAI-compatible client over a model chain: per-model RPM/TPM limiter, picks the model free soonest, 429 back-off, billing cooldown, param auto-drop |
| `app/tools.py` | Mock-tools client: retries 503s, deterministic Idempotency-Key |
| `app/rules.py` | Registration/model normalisation, calendar, injection and legal-threat backstops, rules-only fallback |
| `app/store.py` | Recent tickets and traces for the cockpit (`/api/tickets`, `/api/stats`) |
