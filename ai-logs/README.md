# AI logs

How this agent was built: one person directing Claude Code. Codex CLI gave second opinions, and in the last round Codex running GPT-6.2 Astra wrote code to briefs that Claude Code wrote and then reviewed.

| File | What it is |
|---|---|
| `01-claude-code-main-session.md` | The main Claude Code session, start to finish: every prompt, Claude's replies and a one-line record of each tool call (long output cut). Where the context filled up, Claude Code's own summary of the earlier part is included. |
| `02-claude-code-subagent-briefs.md` | The brief given to each sub-agent Claude Code started: blind labelling of the holdout, model benchmarks, UI research, and a 16-agent "arena" that competed on the mood and complaint rules. |
| `03`–`05` `codex-*.md` | Codex sessions: a read-only code review, a `docker compose` check (blocked: Docker Desktop was broken on this machine, so CI now runs it, see `.github/workflows/compose.yml`), and an honest score against the rubric, which set the last round of fixes. |
| `06`–`08` `codex-astra-*.md` | Astra sessions, each starting from Claude Code's full brief: the public-review escalation rule with its tests and offline re-score, the landing page rebuild, and the cockpit redesign. Claude Code checked each result in a browser and sent a second brief with fixes; the follow-up turns are in the same file. |

## Redaction
- API keys (OpenAI, Groq, Gemini, Render, GitHub), `KEY=value` pairs and email addresses are replaced with `[REDACTED…]`.
- The export also checks the output against the real key values and refuses to write a file that still contains one.
- Thinking blocks, screenshots and system reminders are left out.

## Where directing the AI changed the result
- **Free models only.** Development started on a paid model. The rubric review flagged that `results.json` described a model graders would not run. The chain was switched to free Groq models, and the numbers were re-measured with the model that answered each thread recorded.
- **A measurement caught a real bug.** The first free-chain run showed 14 of 33 threads falling back to rules. Every Groq model was busy for a few seconds, and the last model was refusing on billing. The chain now waits for whichever model frees up first. A test replays that exact case.
- **Holdout labelled blind.** A separate sub-agent labelled the unlabelled threads without seeing the agent's code or outputs, so there is an out-of-sample number next to the in-sample dev score.
- **Rules kept general.** Fixes for mood and complaint routing were checked against every labelled thread before they were kept. One prompt change that lowered slot accuracy was dropped (see `DECISIONS.md`).
- **Escalation misses traced to one gap.** The dev run caught 7 of 9 escalations. Both misses were customers threatening to post a bad review, which the schema lists under `angry`. Astra wrote a rule for public-review threats in English, Hinglish and Devanagari, with tests for phrases that must not match (a happy customer promising a Google review). Saved outputs were re-scored offline before any live run; the live re-run caught 9 of 9 with no false escalations.
- **Design from a written system, checked by eye.** The first UI read as generic. Claude Code wrote a design brief built on a printed Indian workshop job card (paper, ballpoint blue, rubber stamps, number plates, Ek Type fonts with Devanagari) with a list of patterns to avoid. Astra built both pages from it. Claude Code then reviewed them in a browser at desktop and phone widths, in light and dark, and sent the fixes back.
- **Every set measured.** The blind holdout and the real-world set had been labelled but never scored. Both were run on the free chain and are reported next to the in-sample dev number, with the model that answered each chat.
