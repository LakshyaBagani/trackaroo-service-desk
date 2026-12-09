"""The message the desk sends back to the customer.

Written from what the agent actually did, not by the model: it only states facts the pipeline
has checked (the booking result, the job status and the amount due from the records), so it can
never promise a slot that was not booked. No extra model call and no extra tokens.
"""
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


def _slot(s) -> str:
    d = date.fromisoformat(s["date"])
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}, {s['window']}"


def _vehicle_record(customer, reg):
    vs = (customer or {}).get("vehicles") or []
    return next((v for v in vs if reg and v.get("reg_number", "").replace(" ", "").upper() == reg), None)


def compose(t: dict, customer: dict | None, *, vehicle_ambiguous=False, slot_why=None, llm_ok=True, today="") -> str:
    first = ((customer or {}).get("name") or "").split(" ")[0]
    hi = f"Hi {first}, " if first else "Hi, "
    model = t["vehicle"]["model"]
    your_car = f"your {model}" if model else "your car"
    intent, b, rs, esc = t["intent"], t["booking"], t["requested_slot"], t["escalation"]

    if not llm_ok:
        return f"{hi}thanks for your message. Someone from our service team will get back to you shortly."
    if esc["escalate"]:
        if esc["reason"] == "safety_risk":
            out = f"{hi}please don't drive the car for now. Our service manager is calling you right away to arrange help."
        elif esc["reason"] == "legal_threat":
            out = f"{hi}we're sorry this happened. I've passed it to our service manager, who will call you today."
        else:
            out = f"{hi}we're really sorry about this. Our service manager will call you shortly to sort it out."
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
        out = f"{hi}noted. I've asked the team to cancel your booking."
    elif intent == "complaint":
        out = f"{hi}sorry about this. I've raised it with the workshop and they'll get back to you today."
    else:
        out = f"{hi}thanks for your message. Our team will get back to you shortly."

    if not customer and intent not in ("other",) and not esc["escalate"]:
        out += " Could you also share your car's registration number? I couldn't find this number in our records."
    elif vehicle_ambiguous:
        cars = [v["model"] for v in (customer or {}).get("vehicles", [])]
        if len(cars) >= 2:
            out += f" Is this for your {cars[0]} or your {cars[1]}?"
    if t["sales_lead"]["is_lead"]:
        out += " " + LEAD.get(t["sales_lead"]["interest"], "Our sales team will also call you.")
    return out
