# Service Desk Agent

`POST /process` takes one thread (`schema/thread.schema.json`) and returns one ticket (`schema/ticket.schema.json`).

## Run
```bash
cp .env.example .env        # set LLM_PROVIDER, LLM_MODEL, LLM_API_KEY
docker compose up --build   # mock tools on :8081, agent on :8000
```
Without Docker:
```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r agent/requirements.txt -r mock-tools/requirements.txt -r eval/requirements.txt pytest
(cd mock-tools && ../.venv/bin/python app.py) &
(cd agent && set -a && . ../.env && set +a && ../.venv/bin/uvicorn app.main:app --port 8000) &
```

## Evaluate
```bash
.venv/bin/python eval/run_dev.py --agent http://localhost:8000/process --tools http://localhost:8081 --threads dev/labelled/threads --out eval/outputs
.venv/bin/python eval/score.py --outputs eval/outputs --labels dev/labelled/labels --tools http://localhost:8081
.venv/bin/python eval/diff.py                      # every wrong field, with the label's note
.venv/bin/python eval/make_results.py --provider openai --model gpt-6.1-terra   # writes results.json from the scored run
.venv/bin/python -m pytest agent/tests -q          # offline robustness tests (duplicates, 429s, flaky tools, injection)
```

## Layout
| File | Role |
|---|---|
| `app/pipeline.py` | Orchestration: lookups, one LLM call, post-rules, booking, one ticket |
| `app/prompt.py` | The extraction prompt (static rules + per-thread calendar, record and thread) |
| `app/llm.py` | OpenAI-compatible client: RPM/TPM limiter, 429 back-off, fallback model, param auto-drop |
| `app/tools.py` | Mock-tools client: retries 503s, deterministic Idempotency-Key |
| `app/rules.py` | Registration/model normalisation, calendar, injection and legal-threat backstops, rules-only fallback |
| `app/store.py` | Recent tickets and traces for the cockpit (`/api/tickets`, `/api/stats`) |
