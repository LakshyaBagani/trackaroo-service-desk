# Pitwall: an AI agent for dealership service desks

Pitwall reads a car dealership's service WhatsApp and SMS threads (English, Hindi, Hinglish) and fills the job card: who the customer is, which car, what's wrong, how urgent, how they feel, and which slot they asked for. Then it acts. It books the slot it was asked for and nothing else. Angry customers, legal threats and unsafe cars go to the service manager. Hidden buyers go to sales, with the customer's own words as evidence.

- **Landing page:** https://trackaroo-agent.onrender.com/
- **Service desk (cockpit):** https://trackaroo-agent.onrender.com/app/. Press `N` to chat as a customer and watch the ticket fill in.
- **API:** `POST https://trackaroo-agent.onrender.com/process`. One thread in, one ticket out.

![The service desk: queue, conversation with the evidence underlined, and the job card](docs/desk.jpg)

## Run it
```bash
cp .env.example .env              # put your Groq key in GROQ_API_KEY (or LLM_API_KEY with LLM_PROVIDER=groq)
docker compose up --build         # mock tools on :8081, agent on :8000
curl -s localhost:8000/process -H 'Content-Type: application/json' --data @dev/labelled/threads/D001.json
```
Free models only. The default chain is `gpt-oss-120b → qwen3.8-27b → gpt-oss-20b` on Groq, with Gemini Flash as a last resort if `GEMINI_API_KEY` is set. Without any key the agent still answers from rules, marks the ticket `needs_human` and never books.

## How a thread becomes a ticket
1. **Look up the customer** by every phone number and registration in the thread, in parallel (mock tools, retried on 503).
2. **One model call** returns the judgement fields (intent, mood, slot, lead, threats, injection) and the exact words it relied on.
3. **Rules settle everything with a definite answer.**
   - Vehicle and registration come from the workshop record.
   - Urgency comes from the day count.
   - Escalation priority is legal > safety > angry. Threats to post a public review count as angry, as the schema defines.
   - Evidence must be a real customer quote.
   - Regex backstops catch prompt injection and legal threats the model misses.
4. **Book only the slot the customer asked for**, and only if it is free.
5. **Exactly one ticket per thread**, with a deterministic `Idempotency-Key`. A save that fails after committing replays the stored ticket.
6. **The reply is written from what was actually done**, never by the model. The AI never agrees to cancellations or refunds: it hands them to an advisor.

Normally 1 model call and about 2.8k tokens per thread. Rate limits, model order and what was dropped are covered in [DECISIONS.md](DECISIONS.md).

## Results
Measured with `eval/make_results.py` on the free chain, with the mock tools failing 15% of calls. Numbers are copied from [`results.json`](results.json).

| Set | Threads | Intent F1 | Field accuracy | Escalation recall | Model calls / thread | Tokens / thread | Answered by |
|---|---:|---:|---:|---:|---:|---:|---|
| Practice set (dev, in-sample) | 60 | 0.883 | 0.928 | 1.000 | 1.0 | 2,901 | gpt-oss-120b 43, qwen3.8-27b 17 |
| Blind holdout | 20 | 1.000 | 0.977 | 1.000 | 1.0 | 3,183 | qwen3.8-27b 13, gpt-oss-20b 6, gpt-oss-120b 1 |
| Real-world complaints | 20 | 0.853 | 0.936 | 1.000 | 1.0 | 2,863 | gpt-oss-20b 19, gpt-oss-120b 1 |

On the practice set: bookings 0.95, sales leads 1.0 recall and precision, injections caught 1.0, escalation precision 1.0, 0 duplicate tickets, 0 errors, time per thread p50 11 s and p95 46 s (the agent waits up to 40 s for a better model when the free tier is busy).

- **Practice set** (`dev/labelled`, 60 threads, official labels): in-sample. Its labels were read while the prompt rules were written.
- **Blind holdout** (`dev/unlabelled`, 20 threads): labelled by a separate agent that never saw the code or the outputs.
- **Real-world set** (`eval/real_world`, 20 threads): each thread rebuilt from a public complaint by an Indian car owner (sources in `SOURCES.md`), labelled the same way.

The holdout is small, so its perfect intent score is luck as much as skill. On the hidden set, expect numbers between the real-world and practice rows. Over 200 threads each free model runs out of daily quota after about 70, so all three models will answer some threads.

## The service desk
- **Queue:** who needs a person comes first. Each row has a waiting counter and the car's number plate.
- **Evidence on the chat:** the words the AI relied on are underlined in the conversation. Focus a field on the job card to jump to its words.
- **Job card:** the ticket as a workshop form, with a rubber stamp for the outcome (booked, escalated, sales lead, injection blocked) and one key to take over (`H`). Once an advisor takes over, the AI stays out of that chat.
- **Board:** drag a slip, or move it with ← →, across Needs a person / Waiting on customer / With an advisor / Handled by AI / Resolved.
- **Activity and Overview:** model calls, tokens, time and tool retries for every message, with a live meter at the bottom of every screen.
- **Keyboard first:** `1`–`4` switch views, `J`/`K` move through the queue, `⌘K` opens the command palette, `?` lists every shortcut.

## Repo map
| Path | What it is |
|---|---|
| `agent/app/` | The agent: pipeline, prompt, model chain and rate limiter, tools client, rules, reply templates |
| `agent/web/app/`, `agent/web/landing/` | The cockpit and the landing page (single-file HTML, no build step) |
| `agent/tests/` | Offline tests: duplicates, 429s, flaky tools, injection, escalation rules, the demo seed |
| `eval/` | The run, score and results scripts, the blind holdout labels, the real-world set |
| `DECISIONS.md` | Models, rate limits, what was tried and dropped, where it still fails |
| `ai-logs/` | The Claude Code and Codex sessions that built this |
| `docs/STARTER_KIT.md` | The starter kit's original README |

`cd agent && python -m pytest -q` runs the offline tests. CI runs them and a real `docker compose up` on every push.
