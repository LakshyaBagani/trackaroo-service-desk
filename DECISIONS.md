# DECISIONS

## Shape of the agent
One thread in, one ticket out: normally **one LLM call** and 4–6 tool calls.
1. Look up the customer by every phone and registration number in the thread, in parallel.
2. One LLM call (static rules prompt + calendar + customer record + thread) returns intent, mood, slot, lead, threats, injection and evidence quotes as JSON.
3. Deterministic rules decide everything with a definite answer: vehicle and registration come from the record, urgency from the day count, escalation priority is legal > safety > angry, lead evidence must be a verified customer quote, pattern backstops catch injections and legal threats the model misses.
4. Check only the slot the customer asked for and book it only if free. Never a different slot. On a thread with injected text, the slot must be quoted from a message the customer typed.
5. Exactly one ticket per thread (deterministic `Idempotency-Key`; a commit-then-503 replays the saved ticket).
6. The reply is written from what was actually done, never by the model. The AI never agrees to something it can't do: there is no cancel tool and it has no say over money. So a cancellation, or a refund or money-back request in the latest message, gets "I can't … from this chat, I've passed your request to a service advisor". The conversation also goes to *Needs you* in the cockpit. The scored ticket fields stay unchanged: `needs_human` would cost 70% of each field on a correctly read cancel.

## Models
Free tier only. `LLM_CHAIN` (default, also in `.env.example` and compose):
`groq:openai/gpt-oss-120b → groq:qwen/qwen3.8-27b → groq:openai/gpt-oss-20b → gemini:gemini-3.8-flash`
- **Why this order.** Measured on the same 43 dev threads: gpt-oss-120b field 0.934 / intent F1 0.837 / escalation recall 1.0; qwen3.8-27b 0.963 / 0.989 / 0.857 (~3.1k tokens); gpt-oss-20b 0.924 / 0.820 / 1.0 (0.778 in another run). 120b first because it never missed an escalation; qwen second because it is the most accurate on fields and intent; 20b only when both are busy. Gemini Flash is a last resort and **unmeasured**: our key was refused for billing (HTTP 402).
- **Results** (`results.json`: this exact chain and code, 60 official dev threads, mock tools failing 15% of calls): intent F1 **0.891**, field accuracy **0.935**, escalation recall **0.778**, 1.0 LLM call and ~2.8k tokens per thread; booking 0.95, leads 1.0/1.0, injections 1.0; no errors, duplicate tickets or schema failures. Earlier runs that day had used most of the better models' daily quota, so **gpt-oss-20b answered 43 of the 60** (per-model numbers in `details.per_model`). The previous code version, run with fresh quota (29 threads on 120b, 17 on qwen, 14 on 20b), scored 0.926 / 0.878 / 0.889 on dev and 0.986 / 1.0 / 1.0 on the blind holdout.

## Rate limits
- **Per-model sliding window** for requests/min and tokens/min (Groq free: ~8k TPM). It counts the tokens each reply really used, so we wait a little instead of taking a 429.
- **Model choice per thread:** the model that can answer soonest, but an earlier (more accurate) model is preferred if it is free within 40 s of that and still inside the thread's time budget. A 429 with a long `Retry-After` goes back to this choice instead of being slept out; short ones are retried.
- **401/402/403** (bad key, billing) skips that model for 5 minutes. Rejected parameters (`temperature`, `reasoning_effort`, `response_format`) are dropped once and remembered.
- **The daily quota is the real limit.** Groq's free tier gives each model 200k tokens/day (from the 429 body: "Limit 200000"), 8k tokens/min and 1,000 requests/day. At ~2.8k tokens a thread that is ~70 threads per model, ~210 across the three. A 200-thread run fits only if nothing else used the quota that day. If every model is out, the thread still gets a rules-only ticket with `needs_human=true` and never books. A thread never runs past its 100 s budget.

## Hosted demo
- **Seeded inbox.** The Render instance keeps tickets in `/tmp`, so a restart starts it empty. With `DEMO_SEED=1` (set only on Render, never in compose), an empty store loads `agent/app/demo_seed.jsonl`: 9 conversations from `eval/real_world` and `dev/labelled`. Each is a real output of this agent and these free models, recorded by `eval/record_demo_seed.py`. The recorder refuses to save a rules-only answer. Ashok's chat (R005) was recorded twice. On the first run the backup model `gpt-oss-20b` read "agle Tuesday" as Sunday 17 Jan and replied "we're closed on Sundays", so that conversation was recorded again on `gpt-oss-120b` alone (`--only 1`). Only the "how long ago" and board-column fields are set by hand. The seeded tickets are filed again in the fresh mock without slots, so new chats get the next ticket number and no slot capacity is used.
- **The mock listens on 127.0.0.1.** On `0.0.0.0`, Render's port scan once picked the mock's port after a restart and served the mock at the public URL. `PORT=10000` is also pinned in the service settings.

## Tried and dropped
- **A paid model (OpenAI `gpt-6-luna`) for development.** Field accuracy 0.984 on dev, but not allowed for the submission; the numbers above are re-measured on the free chain.
- **"Move to the next model after a 2 s wait."** The first free-chain run sent 14 of 33 threads to the rules-only fallback: all three Groq models were busy for 4–36 s and Gemini refused on billing. Replaced by "wait for whichever frees up first". A test replays that exact trace.
- **Gemini first in the chain:** unmeasurable (402), moved to last.
- **A prompt sentence routing angry or unsafe fault reports to `complaint`:** it lowered how often the model kept a requested slot that was full or on a Sunday (5 of 10 runs vs 13 of 16). Now a code rule, applied after escalation only when there is no concrete slot.
- **A broad pattern for text addressed to an AI** (`service agent:`) also caught normal messages to staff; narrowed.
- **Trusting the model's JSON spelling.** qwen sometimes returns `"serice_booking"`, `"wind": "aftnoon"`, `"one"`; these were silently dropped. Values and slot keys are now matched to the closest allowed one.

## Where it still fails
- **Dev is in-sample:** prompt rules were written after reading the 60 labels. A 20-thread holdout was labelled blind by a separate agent, and a 20-thread **real-world set** (`eval/real_world/`, each thread rebuilt from a public complaint by an Indian car owner, see `SOURCES.md`) was built and labelled the same way. Neither could be measured on this code: the daily quota was spent, and they returned rules-only tickets, which measure the quota, not the model.
- **Answers depend on which model is free.** gpt-oss-20b is the weakest. On dev it missed two angry customers who should have been escalated (D033, D051). Across models, the most common misses are `pickup_drop` vs `service_booking` (the slot is still booked right), mood one step off, and a fault category on vague descriptions.
- **Slot capacity is shared across threads** in one run, while labels assume fresh slots, so an earlier booking can fill a slot a later thread expects.
- **Ambiguous threads** (a date with no time window, a vague reschedule, two cars and no hint which) are flagged `needs_human`, not guessed.
