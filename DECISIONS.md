# DECISIONS

## Shape of the agent
One thread in, one ticket out: **one model call** and 4–6 tool calls. Customer lookups run in parallel. The model returns the judgement fields with the exact words it relied on. Rules then decide everything with a definite answer:
- vehicle from the workshop record;
- urgency from the day count;
- escalation legal > safety > angry, where a threat to post a public review counts as angry (the schema's definition);
- evidence must be a real customer quote;
- regex backstops for injection and legal threats.

It books only the slot the customer asked for, files exactly one ticket per thread (deterministic `Idempotency-Key`) and writes the reply from what it actually did. Cancellations and refunds go to an advisor: it has no cancel tool and no say over money.

## Models: free tier only
`groq:openai/gpt-oss-120b → groq:qwen/qwen3.8-27b → groq:openai/gpt-oss-20b → gemini:gemini-3.8-flash`
- **120b first:** no missed escalation in any of our runs (both earlier misses came from 20b).
- **qwen second:** it is the most accurate on fields and intent, for about 10% more tokens.
- **20b only when both are busy:** it is the weakest (it once read "agle Tuesday" as Sunday).
- **Gemini last and unmeasured:** our key was refused for billing.
- **Graders' keys:** `LLM_API_KEY` with `LLM_PROVIDER=groq` feeds all three Groq models.

**Measured** in `results.json` (this chain and code, mock tools failing 15% of calls):

| Set | Intent F1 | Fields | Escalation recall |
|---|---|---|---|
| Practice set (60, in-sample) | **0.883** | **0.928** | **1.000** |
| Blind holdout (20) | 1.000 | 0.977 | 1.000 |
| Real-world complaints (20, gpt-oss-20b answered 19) | 0.853 | 0.936 | 1.000 |

Each thread took 1 model call and about 2.9k tokens, with 0 duplicates and 0 errors. On the practice set, qwen scored 0.973 fields (17 threads) against 120b's 0.910 (43). Rules now guarantee the escalations, so **qwen first is the next change to measure**.

## Rate limits
- **Sliding windows per model** for requests and tokens per minute (Groq free: about 8k TPM). They count the tokens actually used, so the agent waits briefly instead of taking a 429.
- **Model choice:** the model free soonest, unless a more accurate one frees up within 40 s of the thread's 100 s budget. This trades latency (p95 about 46 s when busy) for accuracy.
- **Errors:** a long `Retry-After` sends the thread back to model choice; a 401/402/403 benches that model for 5 minutes.
- **The daily quota is the real limit:** 200k tokens per model per day, about 70 threads each. With every model out, the ticket is rules-only, `needs_human=true`, no booking.

## Tried and dropped
- **A paid model (`gpt-6-luna`)** scored 0.984 fields but isn't allowed. Every number here is re-measured on the free chain.
- **"Next model after 2 s"** sent 14 of 33 threads to the rules fallback. It was replaced by "whichever frees up first", and a test replays that trace.
- **A prompt sentence routing angry fault reports to `complaint`** made the model drop requested slots (5 of 10 kept vs 13 of 16). It is now a code rule.
- **Keyword anger detection** ("review", "insta") fired on "installment" and "Google maps". It is now a threat pattern that needs a posting verb, checked on all 100 labelled threads.
- **Trusting the model's spelling** (`"serice_booking"`, `"aftnoon"`): values are now snapped to the nearest allowed one.

## Where it still fails
- **Intent:** `pickup_drop` (F1 0.57) and `reschedule` (0.60) get confused with `service_booking`, though the slot is still booked right. Fault category is 0.82 on vague descriptions.
- **Accuracy depends on which model has quota:** gpt-oss-20b answered 19 of 20 real-world chats and is weaker on dates and mood.
- **Slot capacity is shared** across threads in one run, while labels assume fresh slots.
- **Ambiguous threads** (a date with no time window, two cars and no hint which) get `needs_human`, not a guess.
