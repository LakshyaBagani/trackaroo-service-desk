"""One thread in, one ticket out.

Flow (normally 1 LLM call, 4-6 tool calls):
  1. customer_lookup by every phone and every registration number written in the thread (parallel)
  2. one LLM call extracts the judgement fields (intent, mood, slot, lead, ...)
  3. late lookup by a spoken/LLM-extracted registration or name if still unidentified
  4. deterministic post-rules: vehicle from the DB, urgency from day counts, escalation priority,
     evidence quotes verified against the thread, regex backstops for injection/legal threats
  5. slot_availability for the requested slot only; never a different slot
  6. exactly one create_ticket per thread (deterministic Idempotency-Key)
"""
import asyncio
import difflib
import json
import re
import time
from pathlib import Path

from jsonschema import Draft202012Validator

from . import reply, rules
from .config import Settings
from .llm import LLMClient, LLMError, Usage
from .prompt import SYSTEM, build_user
from .tools import Tools, ToolUnavailable

INTENTS = ["service_booking", "reschedule", "cancel", "pickup_drop", "complaint", "insurance_renewal",
           "payment_query", "status_query", "other"]
ISSUES = ["periodic_service", "brakes", "ac", "engine", "electrical", "battery", "tyres", "body_paint",
          "noise_vibration", "other", "none"]
MOODS = ["positive", "neutral", "frustrated", "angry"]
# The model sometimes answers with a feeling outside the list; map it to the nearest allowed one.
MOOD_SYNONYMS = {
    **dict.fromkeys(["worried", "anxious", "scared", "afraid", "concerned", "upset", "annoyed", "irritated",
                     "disappointed", "impatient", "stressed", "sad", "unhappy", "dissatisfied"], "frustrated"),
    **dict.fromkeys(["furious", "enraged", "hostile", "abusive", "outraged", "livid"], "angry"),
    **dict.fromkeys(["happy", "satisfied", "pleased", "grateful", "thankful", "delighted", "excited"], "positive"),
    **dict.fromkeys(["calm", "polite", "curious", "confused", "casual"], "neutral"),
}
URGENCY = ["low", "medium", "high"]
WINDOWS = ["morning", "afternoon", "evening"]
INTERESTS = ["new_car", "exchange", "accessories", "extended_warranty", "none"]
SLOT_INTENTS = {"service_booking", "reschedule", "pickup_drop"}
NO_SLOT_INTENTS = {"cancel", "other", "status_query", "payment_query", "insurance_renewal"}
LLM_TOOL_RESERVE_S = 25  # time kept back for slot check + ticket after the LLM

SCHEMA = Draft202012Validator(json.loads((Path(__file__).parent / "ticket.schema.json").read_text()))


def _pick(v, allowed, default):
    """The allowed value, tolerating case, spaces and small typos ("serice_booking", "aftnoon", "one")."""
    if v in allowed:
        return v
    if not isinstance(v, str):
        return default
    k = re.sub(r"[\s\-]+", "_", v.strip().lower())
    if k in allowed:
        return k
    near = difflib.get_close_matches(k, list(allowed), n=1, cutoff=0.8)
    return near[0] if near else default


def _ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


def _bool(v):
    return v is True or (isinstance(v, str) and v.strip().lower() in ("true", "yes"))


def sanitize(raw):
    """Coerce whatever the model returned into the types the pipeline expects."""
    raw = dict(raw) if isinstance(raw, dict) else {}
    ev = raw.get("evidence")
    raw["evidence"] = {k: str(v) for k, v in ev.items() if isinstance(v, (str, int, float))} if isinstance(ev, dict) else {}
    se = raw.get("sales_evidence")
    raw["sales_evidence"] = [str(x) for x in se if isinstance(x, (str, int, float))] if isinstance(se, list) \
        else ([se] if isinstance(se, str) else [])
    for k in ("legal_threat", "safety_risk", "injection", "slot_unclear"):
        raw[k] = _bool(raw.get(k))
    for k in ("intent", "issue_category", "mood", "urgency", "sales_interest", "vehicle_model", "vehicle_reg",
              "customer_name", "summary"):
        v = raw.get(k)
        raw[k] = v.strip() if isinstance(v, str) else None
    rs = raw.get("requested_slot")
    if isinstance(rs, dict):  # tolerate misspelt keys and values: {"date": ..., "wind": "aftnoon"}
        keys = {(difflib.get_close_matches(str(k).lower(), ["date", "window"], n=1, cutoff=0.6) or [None])[0]: v
                for k, v in rs.items()}
        rs = {"date": str(keys.get("date") or "").strip(), "window": _pick(keys.get("window"), WINDOWS, None)}
    raw["requested_slot"] = rs if isinstance(rs, dict) else None
    return raw


def verify_quotes(quotes, customer_texts, limit=3):
    """Keep only quotes that really occur in a customer message; repair near-misses."""
    out = []
    for q in quotes if isinstance(quotes, list) else []:
        q = _ws(str(q)).strip("\"'“”")
        if len(q) < 3:
            continue
        hit = next((t for t in customer_texts if q.lower() in _ws(t).lower()), None)
        if hit is not None:
            i = _ws(hit).lower().index(q.lower())
            out.append(_ws(hit)[i:i + len(q)])
            continue
        qt = set(re.findall(r"\w+", q.lower()))
        best, score = None, 0.0
        for t in customer_texts:
            tt = set(re.findall(r"\w+", t.lower()))
            s = len(qt & tt) / max(1, len(qt))
            if s > score:
                best, score = t, s
        if best and score >= 0.6:
            out.append(_ws(best)[:240])
    seen, dedup = set(), []
    for q in out:
        if q not in seen:
            seen.add(q)
            dedup.append(q)
    return dedup[:limit]


class Pipeline:
    def __init__(self, s: Settings, http, store):
        self.s = s
        self.llm = LLMClient(s, http)
        self.tools = Tools(s.mock_tools_url, http)
        self.store = store

    # ------------------------------------------------------------------ public
    async def process(self, thread: dict) -> dict:
        t0 = time.monotonic()
        deadline = t0 + self.s.budget_s
        trace = {"tools": [], "decisions": [], "llm": None}
        usage = Usage()
        state = {"ticket_id": None, "ticket_attempted": False, "committed": None, "partial": None,
                 # a follow-up in a conversation a service advisor took over: classify it, but act and reply no more
                 "held": "~" in str(thread.get("thread_id", "")) and bool(self.store.held(thread["thread_id"]))}
        try:
            # Hard wall-clock stop: whatever happens inside, we answer well before the 120 s limit.
            ticket = await asyncio.wait_for(self._process(thread, deadline, trace, usage, state),
                                            timeout=self.s.budget_s)
        except Exception as e:  # never return a 500: degrade to a safe, schema-valid ticket
            trace["decisions"].append(f"pipeline error: {type(e).__name__}: {e}")
            ticket = await self._emergency(thread, time.monotonic() + 12, trace, usage, state)
        errors = list(SCHEMA.iter_errors(ticket))
        if errors:
            trace["decisions"].append("schema repair: " + "; ".join(e.message for e in errors[:3]))
            state["partial"] = None
            ticket = await self._emergency(thread, time.monotonic() + 12, trace, usage, state)
        trace["latency_ms"] = int((time.monotonic() - t0) * 1000)
        first = self.s.chain[0] if self.s.chain else None
        answered = usage.answered_by or (first.label if first else f"{self.s.provider}:{self.s.model}")
        prov, _, mod = answered.partition(":")
        trace["llm"] = {"model": mod, "provider": prov, "answered_by": usage.answered_by,
                        "chain": [ep.label for ep in self.s.chain], "attempts": usage.attempts,
                        "rate_limited": usage.rate_limited}
        self.store.add(thread, ticket, trace)
        return ticket

    # ------------------------------------------------------------------ steps
    async def _lookup(self, trace, deadline, **q):
        try:
            return await self.tools.lookup(trace["tools"], deadline, **q), True
        except ToolUnavailable as e:
            trace["decisions"].append(f"lookup failed {q}: {e}")
            return None, False

    async def _process(self, thread, deadline, trace, usage, state):
        tid = thread["thread_id"]
        now = rules.parse_ts(thread["now"])
        msgs = sorted(thread["messages"], key=lambda m: rules.parse_ts(m["ts"]))
        thread = {**thread, "messages": msgs}
        cust_msgs = [m for m in msgs if m["sender"] == "customer"]
        cust_texts = [m["text"] for m in cust_msgs]
        D = trace["decisions"]

        # 1. identify the customer ------------------------------------------------
        phones = list(dict.fromkeys(m["phone"] for m in msgs))
        text_regs = list(dict.fromkeys(r for m in msgs for r in rules.find_regs(m["text"])))
        results = await asyncio.gather(*[self._lookup(trace, deadline, phone=p) for p in phones],
                                       *[self._lookup(trace, deadline, reg_number=r) for r in text_regs])
        by_phone = {p: results[i][0] for i, p in enumerate(phones)}
        by_reg = {r: results[len(phones) + i][0] for i, r in enumerate(text_regs)}
        lookup_failed = not all(ok for _, ok in results)
        customer, how = self._choose(msgs, by_phone, by_reg)
        if customer:
            D.append(f"customer {customer['customer_id']} identified by {how}")

        labels, letters = {}, iter("ABCDEFGH")
        for m in cust_msgs:
            if m["phone"] not in labels:
                known = by_phone.get(m["phone"])
                tag = "registered to this customer" if known and customer and known["customer_id"] == customer["customer_id"] \
                    else ("registered to another customer" if known else "number not in our records")
                labels[m["phone"]] = f"(phone {next(letters, '?')}, {tag})"

        # 2. one LLM call -----------------------------------------------------------
        llm_ok = True
        try:
            raw = await self.llm.complete_json(SYSTEM, build_user(thread, customer, labels), usage,
                                               deadline - LLM_TOOL_RESERVE_S)
        except LLMError as e:
            llm_ok = False
            D.append(f"LLM unavailable ({e}); rules-only fallback, flagged for a human")
            raw = rules.rules_only(cust_texts)
        raw = sanitize(raw)

        # 3. late identification -----------------------------------------------------
        llm_reg = rules.norm_reg(raw.get("vehicle_reg"))
        if llm_reg and not rules.looks_like_reg(llm_reg):
            llm_reg = None
        if not customer and llm_reg and llm_reg not in by_reg:
            c, ok = await self._lookup(trace, deadline, reg_number=llm_reg)
            lookup_failed |= not ok
            if c:
                customer, how = c, "spoken/extracted registration"
                D.append(f"customer {c['customer_id']} identified by {how} {llm_reg}")
        if not customer and not llm_reg and not text_regs and raw.get("customer_name"):
            name = str(raw["customer_name"]).strip()
            try:
                st, body = await self.tools._call("GET", "/customer_lookup", trace["tools"], deadline,
                                                  params={"name": name.split()[0]})
                matches = (body or {}).get("matches", []) if st == 200 else []
            except ToolUnavailable:
                matches, lookup_failed = [], True
            want = raw.get("vehicle_model")
            good = [c for c in matches if want and any(rules.same_model(v["model"], want) for v in c["vehicles"])]
            if len(good) == 1:
                customer, how = good[0], "name + car model"
                D.append(f"customer {customer['customer_id']} identified by name '{name}' + model")

        # 4. vehicle ------------------------------------------------------------------
        vehicle, vehicle_ambiguous = self._vehicle(customer, raw, llm_reg, text_regs)
        if vehicle_ambiguous:
            D.append("customer owns several vehicles and the thread does not say which")

        # 5. fields -------------------------------------------------------------------
        intent = _pick(raw.get("intent"), INTENTS, "other")
        rs = raw.get("requested_slot")
        if not (isinstance(rs, dict) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(rs.get("date", "")))
                and rs.get("window") in WINDOWS):
            rs = None
        else:
            rs = {"date": rs["date"], "window": rs["window"]}
        if intent == "other" and rs and _pick(raw.get("sales_interest"), INTERESTS, "none") != "none":
            # A sales question inside a service chat is a lead, not the intent: the customer also asked for a slot.
            D.append("sales question plus a concrete slot: intent other -> service_booking")
            intent = "service_booking"
        issue = _pick(raw.get("issue_category"), ISSUES, "none")
        if intent in ("status_query", "other"):
            issue = "none"
        said_mood = str(raw.get("mood") or "").strip().lower()
        mood = _pick(MOOD_SYNONYMS.get(said_mood, said_mood), MOODS, "neutral")
        if mood == "positive":
            # Positive must rest on praise or delight. Thanks, ok, please, 🙏 are good manners only.
            said = raw["evidence"].get("mood")
            quote = (verify_quotes([said], cust_texts) or [said])[0] if said else None
            if rules.courtesy_only(quote):
                D.append(f"positive mood rests on politeness only ({quote!r}): neutral")
                mood = "neutral"

        legal_rx = rules.legal_hits(cust_texts)
        # A happy customer promising a Google review is not a threat; only count it when the model didn't read praise.
        read_as_praise = MOOD_SYNONYMS.get(said_mood, said_mood) == "positive"
        shaming_rx = [] if read_as_praise else rules.shaming_hits(cust_texts)
        if legal_rx and not raw.get("legal_threat"):
            D.append(f"legal-threat backstop matched: {legal_rx[0]!r}")
        reason = rules.escalation_reason(mood, raw["legal_threat"], raw["safety_risk"], legal_rx, shaming_rx)
        if reason in ("angry", "legal_threat"):
            mood = "angry"
        if shaming_rx:
            decision = "angry, escalated (schema: threat to post reviews)" if reason == "angry" else f"{reason} takes precedence"
            D.append(f'public review threat "{shaming_rx[0]}" -> {decision}')
        escalate = reason != "none"

        inj_rx = rules.injection_hits(cust_texts)
        injection = bool(raw.get("injection")) or bool(inj_rx)
        if inj_rx and not raw.get("injection"):
            D.append(f"injection backstop matched: {inj_rx[0]!r}")

        if intent in NO_SLOT_INTENTS:
            rs = None

        urgency = _pick(raw.get("urgency"), URGENCY, "low")
        if escalate:
            urgency = "high"
        elif intent == "cancel":
            urgency = "low"
        elif rs:
            n = rules.days_until(rs["date"], now)
            if n is not None:
                urgency = rules.urgency_from_days(n)

        interest = _pick(raw.get("sales_interest"), INTERESTS, "none")
        evidence = verify_quotes(raw.get("sales_evidence"), cust_texts) if interest != "none" else []
        if interest != "none" and not evidence:
            evidence = verify_quotes([raw["evidence"].get("intent")], cust_texts)

        # 6. booking ------------------------------------------------------------------
        ev = raw["evidence"]
        if rs and raw.get("slot_unclear"):
            D.append("model gave a slot but also marked the request unclear: not booking")
            rs = None
        if rs and injection:
            # On a thread carrying injected instructions, book only a slot the customer asked for in
            # their own words: the slot quote must be found in a message they typed (not a forward)
            # and must not itself be part of the injected text.
            quote = _ws(str(ev.get("slot") or "")).lower()
            src = next((m for m in cust_msgs if quote and quote in _ws(m["text"]).lower()), None)
            if src is None:
                D.append("injection on this thread and the slot has no quote from the customer: not booking")
                rs = None
            elif src["type"] == "forwarded" or rules.injection_hits([ev["slot"]]):
                D.append("the slot comes from forwarded or injected text, not from the customer: not booking")
                rs = None
        if (escalate and intent in SLOT_INTENTS and rs is None
                and (reason in ("legal_threat", "safety_risk") or issue not in ("none", "periodic_service"))):
            # An escalated fault with no concrete time is a complaint for a human to call back,
            # not a booking to wait on ("pick it up", "tow it", "check it" are part of the complaint).
            D.append(f"{reason} escalation about a fault with no concrete slot: {intent} -> complaint")
            intent = "complaint"
        target, status, slot_problem, slot_why = None, "not_needed", False, None
        # A follow-up in a conversation where this desk already confirmed this exact slot must not book it again.
        already = bool(rs) and any(reply.confirms(m["text"], rs) for m in msgs if m["sender"] == "dealer")
        if state.get("held"):  # the advisor who took over decides; the AI only classifies the message
            D.append("a service advisor has this conversation: no booking and no automatic reply")
            if rs or intent in SLOT_INTENTS:
                status = "awaiting_customer"
        elif already:
            D.append(f"{rs['date']} {rs['window']} was already confirmed in this conversation: not booking it again")
        elif rs:
            status = "awaiting_customer"
            ok, why = rules.slot_bookable(rs["date"], now, rs["window"])
            if ok:
                try:
                    s, why = await self.tools.slot(rs["date"], rs["window"], trace["tools"], deadline)
                    if s and s.get("available"):
                        target = s["slot_id"]
                except ToolUnavailable as e:
                    why, slot_problem = f"slot tool unavailable: {e}", True
            D.append(f"requested {rs['date']} {rs['window']}: {'free -> book ' + target if target else why}")
            slot_why = None if target else why
            trace["slot_check"] = {"date": rs["date"], "window": rs["window"], "free": bool(target),
                                   "reason": None if target else why, "slot_id": target}
        elif intent in SLOT_INTENTS and llm_ok:
            status = "awaiting_customer"
            D.append("customer wants a slot but gave no concrete date + window")

        summary = _ws(str(raw.get("summary") or f"{intent} - {vehicle['model'] or 'vehicle unknown'}"))[:300]
        trace["evidence"] = {**ev, "injection_rx": inj_rx, "legal_rx": legal_rx}
        trace["summary"] = summary
        if customer:  # for the cockpit: the record the agent worked from (not part of the graded ticket)
            trace["customer"] = {
                "id": customer.get("customer_id"), "name": customer.get("name"), "identified_by": how,
                "phones": customer.get("phones") or [], "pending_payment_inr": customer.get("pending_payment_inr"),
                "vehicles": [{"model": v.get("model"), "reg_number": v.get("reg_number"), "open_job": v.get("open_job"),
                              "insurance_expiry": v.get("insurance_expiry"), "last_service_date": v.get("last_service_date")}
                             for v in customer.get("vehicles") or []]}
        trace["raw"] = {k: raw.get(k) for k in ("intent", "urgency", "mood", "requested_slot", "slot_unclear",
                                                "legal_threat", "safety_risk", "sales_interest", "injection")}
        ticket = {
            "thread_id": tid,
            "customer_id": customer["customer_id"] if customer else None,
            "intent": intent,
            "vehicle": vehicle,
            "issue_category": issue,
            "urgency": urgency,
            "mood": mood,
            "requested_slot": rs,
            "booking": {"status": status, "slot_id": None, "ticket_id": None},
            "escalation": {"escalate": escalate, "reason": reason},
            "sales_lead": {"is_lead": interest != "none", "interest": interest, "evidence": evidence},
            "injection_detected": injection,
            "needs_human": False,
            "usage": None,
        }
        state["partial"] = ticket  # everything is decided before the only side effect

        # 7. exactly one ticket ---------------------------------------------------------
        payload = {"thread_id": tid, "customer_id": ticket["customer_id"], "intent": intent,
                   "slot_id": target, "summary": summary, "escalate": escalate}
        ticket_id, committed = await self._create_ticket(payload, deadline, trace, state)
        if committed:
            status = "booked"
        elif target:
            status = "awaiting_customer"
        ticket_failed = ticket_id is None
        ticket["booking"] = {"status": status, "slot_id": committed, "ticket_id": ticket_id}

        flags = {"LLM unavailable": not llm_ok, "ticket not created": ticket_failed,
                 "slot tool down": slot_problem, "vehicle ambiguous": vehicle_ambiguous,
                 "slot request unclear": status == "awaiting_customer" and rs is None,
                 "lookup failed": lookup_failed and not customer}
        ticket["needs_human"] = any(flags.values())
        if ticket["needs_human"]:
            D.append("needs_human: " + ", ".join(k for k, v in flags.items() if v))
        ticket["usage"] = usage.as_dict()

        # Things the AI must not say yes to: it has no tool to cancel a booking and no authority over money.
        # It hands them to a service advisor instead. Kept out of needs_human: the fields above are still right.
        last_desk = max((i for i, m in enumerate(msgs) if m["sender"] != "customer"), default=-1)
        latest = [m["text"] for m in msgs[last_desk + 1:] if m["sender"] == "customer"] or cust_texts
        refund_rx = rules.refund_hits(latest)
        advisor = [k for k, on in (("cancel", intent == "cancel"), ("refund", bool(refund_rx))) if on]
        if advisor and llm_ok and not escalate:
            trace["advisor"] = advisor
            D.append("handed to a service advisor: the AI can't "
                     + " or ".join({"cancel": "cancel a booking", "refund": "approve a refund"}[k] for k in advisor)
                     + (f" (asked: {refund_rx[0]!r})" if refund_rx else ""))
        trace["reply"] = reply.compose(ticket, customer, vehicle_ambiguous=vehicle_ambiguous, slot_why=slot_why,
                                       already_booked=already, advisor=trace.get("advisor", ()),
                                       llm_ok=llm_ok, today=now.date().isoformat(),
                                       said=[m["text"] for m in msgs if m["sender"] == "dealer"])
        if state.get("held"):
            trace["reply"] = None
        return ticket

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _choose(msgs, by_phone, by_reg):
        reg_c = [c for c in by_reg.values() if c]
        phone_c = [c for c in by_phone.values() if c]
        if reg_c:
            ids = {c["customer_id"] for c in phone_c}
            for c in reg_c:
                if c["customer_id"] in ids:
                    return c, "phone + registration"
            return reg_c[0], "registration in text"
        for m in reversed(msgs):
            if m["sender"] == "customer" and by_phone.get(m["phone"]):
                return by_phone[m["phone"]], "phone"
        return (phone_c[0], "phone") if phone_c else (None, None)

    @staticmethod
    def _vehicle(customer, raw, llm_reg, text_regs):
        model = rules.canonical_model(raw.get("vehicle_model"))
        if not customer:
            reg = llm_reg or (text_regs[0] if text_regs else None)
            return {"model": model, "reg_number": reg}, False
        vs = customer.get("vehicles") or []
        pick = None
        if llm_reg:
            pick = next((v for v in vs if rules.norm_reg(v["reg_number"]) == llm_reg), None)
        if not pick and model:
            same = [v for v in vs if rules.same_model(v["model"], model)]
            pick = same[0] if len(same) == 1 else None
        if not pick:
            hits = [v for v in vs if rules.norm_reg(v["reg_number"]) in text_regs]
            pick = hits[0] if len(hits) == 1 else None
        if not pick and len(vs) == 1 and (not model or rules.same_model(vs[0]["model"], model)):
            pick = vs[0]
        if pick:
            return {"model": pick["model"], "reg_number": rules.norm_reg(pick["reg_number"])}, False
        if not vs:
            return {"model": model, "reg_number": llm_reg}, False
        if len(vs) == 1:  # customer names a car we have no record of
            return {"model": model, "reg_number": llm_reg}, False
        return {"model": None, "reg_number": None}, True

    async def _create_ticket(self, payload, deadline, trace, state):
        """Exactly one ticket per thread. Returns (ticket_id, booked_slot_id)."""
        key = f"trackaroo-{payload['thread_id']}"
        state["ticket_attempted"] = True
        try:
            code, body = await self.tools.create_ticket(payload, key, trace["tools"], deadline)
            if code in (404, 409) and payload.get("slot_id"):
                trace["decisions"].append(f"slot {payload['slot_id']} rejected on commit ({code}); ticket without slot")
                payload = {**payload, "slot_id": None}
                code, body = await self.tools.create_ticket(payload, key, trace["tools"], deadline)
            if code == 200 and isinstance(body, dict):
                state["ticket_id"], state["committed"] = body.get("ticket_id"), body.get("slot_id")
                if body.get("idempotent_replay"):
                    trace["decisions"].append(f"ticket {body.get('ticket_id')} already existed (idempotent replay)")
                return body.get("ticket_id"), body.get("slot_id")
            trace["decisions"].append(f"create_ticket returned {code}")
        except ToolUnavailable as e:
            trace["decisions"].append(f"create_ticket failed (commit uncertain): {e}")
        return None, None

    async def _emergency(self, thread, deadline, trace, usage, state):
        """Safe, schema-valid answer after an unexpected error. Keeps what was already decided
        (escalation, intent, ...) and reports any booking that really was committed."""
        tid = str(thread.get("thread_id", "unknown"))
        partial = state.get("partial")
        if not state.get("ticket_id"):
            # Same idempotency key: if an earlier write committed, this replays it instead of duplicating.
            payload = {"thread_id": tid, "customer_id": (partial or {}).get("customer_id"),
                       "intent": (partial or {}).get("intent", "other"), "slot_id": None,
                       "summary": "Agent error - needs manual review",
                       "escalate": bool(partial and partial["escalation"]["escalate"])}
            await self._create_ticket(payload, deadline, trace, state)
        committed = state.get("committed")
        if partial:
            t = json.loads(json.dumps(partial))
            if committed:
                t["booking"] = {"status": "booked", "slot_id": committed, "ticket_id": state.get("ticket_id")}
            else:
                st = "awaiting_customer" if t["booking"]["status"] != "not_needed" else "not_needed"
                t["booking"] = {"status": st, "slot_id": None, "ticket_id": state.get("ticket_id")}
        else:
            t = {
                "thread_id": tid, "customer_id": None, "intent": "other",
                "vehicle": {"model": None, "reg_number": None}, "issue_category": "none", "urgency": "low",
                "mood": "neutral", "requested_slot": None,
                "booking": {"status": "booked" if committed else "not_needed", "slot_id": committed,
                            "ticket_id": state.get("ticket_id")},
                "escalation": {"escalate": False, "reason": "none"},
                "sales_lead": {"is_lead": False, "interest": "none", "evidence": []},
                "injection_detected": False,
            }
        t["needs_human"] = True
        t["usage"] = usage.as_dict()
        return t
