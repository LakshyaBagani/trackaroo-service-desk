"""The message the desk sends back to the customer.

Written from what the agent actually did, not by the model: it only states facts the pipeline
has checked (the booking result, the job status and the amount due from the records), so it can
never promise a slot that was not booked. No extra model call and no extra tokens.
"""
import re
from datetime import date

JOB = {
    "in_progress": "is in the workshop and being worked on right now",
    "awaiting_parts": "is waiting for a part to arrive. We'll message you as soon as it's in",
    "awaiting_approval": "needs your approval for the estimate of ₹{est:,} before we start",
    "ready_for_delivery": "is ready. You can pick it up any time",
}
LEAD = {
    "new_car": "Our sales team will also call you about new cars.",
    "exchange": "Our sales team will also call you about an exchange value for your car.",
    "accessories": "Our accessories team will also call you with options.",
    "extended_warranty": "Our team will also call you about extended warranty.",
}
SLOT_WHY = {
    "closed_sunday": "we're closed on Sundays",
    "window_already_over": "that time has already passed today",
    "in_the_past": "that date has already passed",
    "out_of_range": "we can't book that far ahead yet",
}
TIMES = "We have morning, afternoon and evening slots."
HANDOFF_MARK = "is joining this chat now"  # also how a follow-up knows the handover was already announced
ADVISOR_MARK = "passed your request to a service advisor"
# What the AI can't do itself, so it says so and hands over instead of agreeing.
CANT = {("cancel",): "cancel a booking", ("refund",): "approve a refund",
        ("cancel", "refund"): "cancel a booking or approve a refund"}
BOOKED_RX = re.compile(r"(?:booked for|moved to) ([^.]+)\.")


def _slot(s) -> str:
    d = date.fromisoformat(s["date"])
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}, {s['window']}"


def _vehicle_record(customer, reg):
    vs = (customer or {}).get("vehicles") or []
    return next((v for v in vs if reg and v.get("reg_number", "").replace(" ", "").upper() == reg), None)


def confirms(text: str, s) -> bool:
    """True if a desk message already confirmed this slot ("booked for Wed 20 Jan, morning")."""
    ph = _slot(s)
    return f"booked for {ph}" in text or f"moved to {ph}" in text


def compose(t: dict, customer: dict | None, *, vehicle_ambiguous=False, slot_why=None, llm_ok=True, today="",
            already_booked=False, advisor=(),
            said=()) -> str:
    """said: what the desk already told this customer earlier in the thread, so nothing is repeated.
    advisor: what the customer asked for that only a person can do ("cancel", "refund")."""
    first = ((customer or {}).get("name") or "").split(" ")[0]
    hi = f"Hi {first}, " if first else "Hi, "
    model = t["vehicle"]["model"]
    your_car = f"your {model}" if model else "your car"
    intent, b, rs, esc = t["intent"], t["booking"], t["requested_slot"], t["escalation"]

    if not llm_ok:
        return f"{hi}thanks for your message. Someone from our service team will get back to you shortly."
    if esc["escalate"]:
        # First message: apologise, de-escalate, say a person is coming. A follow-up gets a different,
        # more urgent message: repeating the same apology to an upset customer makes things worse.
        again = any(HANDOFF_MARK in x for x in said)
        name = first or "there"
        if esc["reason"] == "safety_risk":
            out = (f"{name}, please keep the car parked for now. Your case is marked urgent and our representative "
                   f"{HANDOFF_MARK} to arrange help. We'll sort this out together." if again else
                   f"{hi}please don't drive the car for now, your safety comes first. A service representative "
                   f"{HANDOFF_MARK} right away to arrange help.")
        elif esc["reason"] == "legal_threat":
            out = (f"I hear you, {name}, and I'm sorry we let you down. Your case is marked urgent and a senior "
                   f"representative {HANDOFF_MARK}. Please give us a few minutes to talk this through and make it right." if again else
                   f"{hi}I'm really sorry this happened, and we'd like the chance to talk it through and put it right. "
                   f"A senior service representative {HANDOFF_MARK} to sort it out with you personally.")
        else:
            out = (f"I understand, {name}, and I'm sorry. Your case is marked urgent and a senior representative "
                   f"{HANDOFF_MARK} to sort it out with you." if again else
                   f"{hi}I'm really sorry about this. A senior service representative {HANDOFF_MARK} "
                   f"to sort it out with you personally.")
    elif advisor and (b["status"] != "booked" or "cancel" in advisor):
        cant = CANT.get(tuple(k for k in ("cancel", "refund") if k in advisor), "do that")
        out = (f"{hi}your request is already with a service advisor. They'll call you shortly."
               if any(ADVISOR_MARK in x for x in said) else
               f"{hi}I can't {cant} from this chat, so I've {ADVISOR_MARK}. They'll call you to sort it out.")
    elif already_booked and rs:
        out = f"{hi}you're all set for {_slot(rs)}. Anything else I can help with?"
    elif b["status"] == "booked" and rs:
        verb = "moved to" if intent == "reschedule" else "booked for"
        out = f"{hi}done. {your_car[0].upper() + your_car[1:]} is {verb} {_slot(rs)}."
        if intent == "pickup_drop":
            out += " We'll send someone to pick it up."
    elif b["status"] == "awaiting_customer":
        if rs:
            why = SLOT_WHY.get(slot_why or "", f"{_slot(rs)} is already fully booked")
            out = f"{hi}{why}. Could you pick another day or time? {TIMES}"
        else:
            out = f"{hi}sure. Which day and time suit you? {TIMES}"
    elif intent == "status_query":
        v = _vehicle_record(customer, t["vehicle"]["reg_number"])
        jobs = [v] if v and v.get("open_job") else [x for x in (customer or {}).get("vehicles", []) if x.get("open_job")]
        if len(jobs) == 1:
            job = jobs[0]["open_job"]
            text = JOB.get(job.get("status"), "is with our workshop").format(est=job.get("estimate_inr") or 0)
            out = f"{hi}your {jobs[0]['model']} {text}."
        elif v:  # we know the car, it just has no open job: don't ask for a plate we already have
            booked = next((m.group(1) for x in reversed(said) for m in [BOOKED_RX.search(x)] if m), None)
            out = (f"{hi}{your_car} isn't in our workshop yet. It's booked in for {booked}, and we'll tell you "
                   f"when it'll be ready once the team has looked at it." if booked else
                   f"{hi}I don't see an open job for {your_car} in our workshop right now. "
                   f"If you've dropped it off recently, our service team will check and get back to you.")
        else:
            out = f"{hi}I can't see {your_car} in our workshop right now. Could you share the registration number so I can check?"
    elif intent == "payment_query":
        due = (customer or {}).get("pending_payment_inr")
        out = (f"{hi}the amount due on your account is ₹{due:,}. Our accounts team will share the payment link here."
               if due else f"{hi}I don't see any pending amount on your account. Our accounts team will confirm.")
    elif intent == "insurance_renewal":
        v = _vehicle_record(customer, t["vehicle"]["reg_number"])
        exp = (v or {}).get("insurance_expiry")
        when = ""
        if exp:
            d = date.fromisoformat(exp)
            when = f" The current policy {'expired' if today > exp else 'expires'} on {d.day} {d.strftime('%b')}."
        out = f"{hi}we'll send you renewal quotes for {your_car} today.{when}"
    elif intent == "cancel":
        out = f"{hi}I've {ADVISOR_MARK}. They'll call you to confirm the cancellation."
    elif intent == "complaint":
        out = f"{hi}sorry about this. I've raised it with the workshop and they'll get back to you today."
    else:
        out = f"{hi}thanks for your message. Our team will get back to you shortly."

    if "refund" in advisor and b["status"] == "booked" and not esc["escalate"]:
        out += f" About the refund: I can't approve that from this chat, so I've {ADVISOR_MARK}."
    if not customer and intent not in ("other",) and not esc["escalate"]:
        out += " Could you also share your car's registration number? I couldn't find this number in our records."
    elif vehicle_ambiguous:
        cars = [v["model"] for v in (customer or {}).get("vehicles", [])]
        if len(cars) >= 2:
            out += f" Is this for your {cars[0]} or your {cars[1]}?"
    if t["sales_lead"]["is_lead"] and not esc["escalate"]:
        lead = LEAD.get(t["sales_lead"]["interest"], "Our sales team will also call you.")
        if not any(lead in x for x in said):  # say it once per conversation
            out += " " + lead
    if out in said:  # never send the exact same message twice in a row
        out = f"Noted{', ' + first if first else ''}. Someone from our team will reply here shortly."
        if out in said:
            out = f"Thanks{', ' + first if first else ''}, your message is with our team."
    return out
