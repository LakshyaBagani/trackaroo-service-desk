# DECISIONS

> **DRAFT. Not ready to submit.** Development used OpenAI `gpt-6-luna`, which is not on the free list. Before submitting, switch `LLM_PROVIDER`/`LLM_MODEL` to a free model, re-run `eval/`, regenerate `results.json`, and update the model section and every number below.

## Shape of the agent
One thread goes in and one ticket comes out, normally with **one LLM call** and 4–6 tool calls.
1. Look up the customer by every phone number and every registration number found in the thread, in parallel.
2. Make one LLM call with a static rules prompt, plus a calendar (date, weekday, days from now, this or next week), the customer record and the thread. It returns intent, mood, slot, lead, threats, injection and evidence quotes as JSON.
3. Apply deterministic rules for anything with a definitive answer:
   - Vehicle and registration come from the customer record, not the model.
   - Urgency is computed from the day count when a slot is given.
   - Escalation priority is legal threat, then safety risk, then angry.
   - Lead evidence is kept only if it is a verified quote from the customer.
   - Pattern backstops catch injections and legal threats the model misses.
4. Check the slot the customer asked for. Book it only if it is free. A different slot is never booked.
5. Create exactly one ticket per thread, using a deterministic `Idempotency-Key`. The retry after a commit-then-503 failure replays the saved ticket instead of creating a duplicate.

## Models
- Dev: OpenAI `gpt-6-luna` at `reasoning_effort=low` (the user's choice; `gpt-6.1-terra` ran the first dev pass). Usage: **TODO** after the luna run.
- Submission: **TODO** (a free model). The client is plain OpenAI-compatible HTTP, so switching provider is a matter of environment variables: `LLM_PROVIDER` = groq | gemini | openrouter | ollama.

## Rate limits (429)
- A client-side sliding window keeps requests and tokens per minute under the provider's limits (`LLM_RPM`, `LLM_TPM`), so the agent waits before the provider has to refuse.
- On a 429 it waits for `Retry-After` and backs off, up to 4 times. Then it tries `LLM_FALLBACK_MODEL`.
- If no answer can arrive within the thread's 100 s budget, it returns a rules-only ticket with `needs_human=true` and never books.
- Parameters a provider rejects (`temperature`, `reasoning_effort`, `response_format`) are dropped once and remembered.

## Tried and dropped
- **`temperature=0` and `reasoning_effort=minimal` on reasoning models:** both were rejected with HTTP 400. The client now drops a parameter the first time a provider refuses it.
- **Four model tiers on one test prompt** (luna, terra, astra, sol): terra ran the first full dev pass (1.0 call, about 2.4k tokens, field accuracy 0.995 in-sample). The final runs use luna.
- **A broad pattern for addressing an AI** (`service agent:`): it also matched normal messages to human staff, so it was narrowed to wording that clearly targets an AI.
- **Two prompt rules added after the first dev run:**
  - A complaint about the *price* of fixing a real fault keeps that fault's category.
  - Impatience about delays counts as `frustrated`.

  These are generic rules, but they came from dev errors, which is one reason the dev score is optimistic.
- **A prompt sentence routing angry or unsafe fault reports to `complaint`:** in repeated runs it lowered how often luna kept a requested slot that was full or on a Sunday (5 of 10 runs, against 13 of 16 without it). The same routing is now a code rule, applied only after escalation when there is no concrete slot. The prompt sentence was removed.

## Mood and complaint rules (added after a test on new chats)
- **Positive mood needs praise or delight.** If the quote the model cites for `positive` is only politeness (thanks, ok, ji, please, 🙏, in English, Hinglish or Devanagari), the mood is set to `neutral`. "Great thanks!" stays positive.
- **Off-list moods are mapped to the nearest allowed value**, for example "worried" to `frustrated`.
- **An escalated fault with no concrete slot is a complaint.** This applies to a legal threat, a safety risk, or anger about a real fault. Requests to pick up, tow or check the car are part of that complaint. It is not a booking left waiting on the customer, because that would send the thread to a human for the wrong reason.
- **Check:** replaying the rules on 92 labelled threads fixed 5 and broke none. The final holdout (D081–D100) was kept out of the design and measured once afterwards: field accuracy went from 0.973 to 0.986.

## Where it still fails / honest caveats
- The dev numbers are **in-sample**: the prompt's rules were written after reading the 60 labels. On a blind holdout (40 unlabelled threads, labelled independently), the agent scored **TODO**.
- **Slot capacity is shared across threads in one run.** Labels assume each thread sees fresh slots, so in a sequential run an earlier booking can fill a slot a later thread expects (dev D055).
- **Ambiguous threads:** a date with no time window, a vague reschedule, or a customer who owns two cars without saying which. These are flagged `needs_human`, not guessed.
