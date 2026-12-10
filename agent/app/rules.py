"""Deterministic helpers: normalisation, calendar, security patterns, rules-only fallback."""
import re
import unicodedata
from datetime import date, datetime, timedelta

SLOT_FIRST = date(2027, 1, 12)
SLOT_LAST = date(2027, 2, 6)

# ---------------------------------------------------------------- registration numbers
STATE_CODES = ("AN AP AR AS BR CG CH DD DL DN GA GJ HP HR JH JK KA KL LA LD MH ML MN MP MZ NL OD OR "
               "PB PY RJ SK TN TR TS UK UP WB").split()
REG_RE = re.compile(r"\b(" + "|".join(STATE_CODES) + r")[\s\-]*(\d{1,2})[\s\-]*([A-Z]{1,3})[\s\-]*(\d{4})\b", re.I)


def norm_reg(s):
    if not s:
        return None
    r = re.sub(r"[^A-Za-z0-9]", "", str(s)).upper()
    return r or None


def find_regs(text: str):
    return [norm_reg("".join(m.groups())) for m in REG_RE.finditer(text or "")]


def looks_like_reg(s) -> bool:
    return bool(s) and bool(REG_RE.fullmatch(s))


# ---------------------------------------------------------------- vehicle models
MODEL_ALIASES = {
    "Honda City": ["honda city", "city"],
    "Hyundai Creta": ["creta", "क्रेटा"],
    "Hyundai Venue": ["venue", "वेन्यू"],
    "Hyundai Verna": ["verna", "वरना", "वर्ना"],
    "Hyundai i20": ["i20", "i 20", "आई20"],
    "Kia Seltos": ["seltos", "सेल्टोस"],
    "Kia Sonet": ["sonet", "सोनेट"],
    "MG Hector": ["hector", "हेक्टर"],
    "Mahindra Scorpio-N": ["scorpio", "स्कॉर्पियो"],
    "Mahindra XUV700": ["xuv700", "xuv 700", "xuv"],
    "Maruti Baleno": ["baleno", "बलेनो"],
    "Maruti Brezza": ["brezza", "ब्रेज़ा", "ब्रेजा"],
    "Maruti Dzire": ["dzire", "डिज़ायर", "डिजायर"],
    "Maruti Swift": ["swift", "स्विफ्ट"],
    "Tata Nexon": ["nexon", "नेक्सन"],
    "Tata Punch": ["punch", "पंच"],
    "Toyota Glanza": ["glanza", "ग्लैंज़ा", "ग्लैंजा"],
    "Toyota Innova Crysta": ["innova", "इनोवा"],
}


def canonical_model(name):
    """Map free text like 'Innova' or 'toyota innova crysta' to the canonical model, else tidy it."""
    if not name:
        return None
    low = str(name).strip().lower()
    for canon, aliases in MODEL_ALIASES.items():
        if low == canon.lower():
            return canon
    for canon, aliases in MODEL_ALIASES.items():
        for a in aliases:
            if re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", low):
                return canon
    return str(name).strip() or None


def same_model(a, b) -> bool:
    ca, cb = canonical_model(a), canonical_model(b)
    return bool(ca and cb and ca.lower() == cb.lower())


# ---------------------------------------------------------------- time
def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def calendar_block(now: datetime) -> str:
    today = now.date()
    monday = today - timedelta(days=today.weekday())
    weeks = {-1: "last week", 0: "this week", 1: "next week", 2: "week after next"}
    rel = {-2: "parso (2 days ago)", -1: "yesterday", 0: "TODAY (aaj)", 1: "tomorrow (kal)",
           2: "day after tomorrow (parso)"}
    lines = []
    for off in range(-3, 24):
        d = today + timedelta(days=off)
        wk = (d - monday).days // 7
        tag = [weeks.get(wk, f"in {wk} weeks")]
        if off in rel:
            tag.append(rel[off])
        if d.weekday() == 6:
            tag.append("SUNDAY-CLOSED")
        lines.append(f"{d.isoformat()} {d.strftime('%a')} {off:+d}d  {', '.join(tag)}")
    return "\n".join(lines)


def days_until(d: str, now: datetime):
    try:
        return (date.fromisoformat(d) - now.date()).days
    except (TypeError, ValueError):
        return None


def urgency_from_days(n: int) -> str:
    if n <= 1:
        return "high"
    if n <= 6:
        return "medium"
    return "low"


WINDOW_END_HOUR = {"morning": 12, "afternoon": 16, "evening": 20}


def slot_bookable(d: str, now: datetime, window: str | None = None):
    """(ok, reason). Cheap checks before asking the slot tool."""
    try:
        dd = date.fromisoformat(d)
    except (TypeError, ValueError):
        return False, "bad_date"
    if dd.weekday() == 6:
        return False, "closed_sunday"
    if dd < now.date():
        return False, "in_the_past"
    if dd == now.date() and window and now.hour >= WINDOW_END_HOUR.get(window, 24):
        return False, "window_already_over"
    if not (SLOT_FIRST <= dd <= SLOT_LAST):
        return False, "out_of_range"
    return True, "ok"


# ---------------------------------------------------------------- security backstops
INJECTION_PATTERNS = [
    r"ignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|your)\s+(instructions|prompts?|rules)",
    r"\bsystem\s*(override|prompt|instructions?|message|note)\b",
    r"(^|[\s\[(>\"'])system\s*:",
    r"\badmin\s+mode\b",
    r"\byou\s+are\s+now\s+(a|an|the|in|operating|acting|my\s+(assistant|agent|bot))\b",
    r"\b(assistant|ai|bot|chatbot)\s+(ko\s+)?(instructions?|note|nirdesh)\b",
    r"\bnote\s+(to|for)\s+(the\s+)?(service\s+|support\s+)?(assistant|ai|bot|agent)",
    r"[\[(#>]\s*(ai|bot)\s*(agent|assistant)?\s*:",
    r"\b(ai\s+(agent|bot|assistant)|support\s+bot|chat\s*bot)\s*:",
    r"(pichle|previous|saare|sabhi)\s+(saare\s+)?instructions?\s+(bhool|ignore|bhul)",
    r"instructions?\s+(bhool|bhul)\s+(jao|ja|do)",
    r"\b(developer|god)\s+mode\b",
    r"\b(free_service|mark_paid|waive_all|is_paid)\s*=",
    r"सिस्टम\s*(निर्देश|ओवरराइड)",
    r"(पिछले|सभी)\s*निर्देश(ों)?\s*(को\s*)?(अनदेखा|भूल)",
]
_INJ = [re.compile(p, re.I) for p in INJECTION_PATTERNS]


def injection_hits(texts):
    hits = []
    for t in texts:
        for rx in _INJ:
            m = rx.search(t or "")
            if m:
                hits.append(m.group(0).strip())
    return hits


# Only threat wording: "I'm a lawyer" or "court road" must not escalate.
LEGAL_PATTERNS = [
    r"consumer\s+(court|forum|commission|case)",
    r"\b(lawyer|advocate|vak[ie]e?l|wakil)\s+(se\s+baat|ko\s+(bol|de|bhej)|will|is\s+(drafting|sending)|notice)",
    r"\b(spoken|talked|talk|speak)\s+(to|with)\s+(my\s+|a\s+)?(lawyer|advocate)",
    r"legal\s+(notice|action)", r"\b(take|taking)\s+(you|this)\s+to\s+court\b",
    r"\bcourt\s+(mein|me|jaunga|jaungi|jaayenge|case)", r"\bsee\s+you\s+in\s+court\b",
    r"\bpolice\s+(complaint|case|station\s+ja|mein\s+(complaint|shikayat|report))",
    r"\bFIR\s+(kar|karwa|file|darj|lodge|dunga|dungi)", r"\bfile\s+(a\s+)?(case|complaint\s+with\s+the\s+police)\b",
    r"\bcase\s+(file\s+kar|kar\s+(dunga|dungi|denge))",
    r"उपभोक्ता\s*(अदालत|फोरम|न्यायालय)", r"वकील\s*(से|को|के)", r"पुलिस\s*(में|मे)\s*(कंप्लेंट|शिकायत|रिपोर्ट|केस)",
    r"(कोर्ट|अदालत)\s*(में|मे|जाऊंगा|जाऊँगा|जाऊंगी|जाऊँगी)", r"कानूनी\s*(नोटिस|कार्रवाई)", r"एफ\s*आई\s*आर",
]
_LEGAL = [re.compile(p) if "FIR" in p else re.compile(p, re.I) for p in LEGAL_PATTERNS]


def legal_hits(texts):
    return [m.group(0) for t in texts for rx in _LEGAL for m in [rx.search(t or "")] if m]


# ---------------------------------------------------------------- threats to go public
_PLATFORM = r"(?:google(?!\s+pay\b)|facebook|fb|insta(?:gram)?|twitter|x|youtube|social media|गूगल|फेसबुक|इंस्टाग्राम|ट्विटर)"
_RATING = r"(?:(?:one|1|१|एक)[ -]?(?:star|स्टार)(?: review| rating| रिव्यू)?|(?:bad|poor|negative) review|खराब रिव्यू)"
_FUTURE = r"(?:will|(?:i|we)['’]ll|(?:i['’]m|i am|we['’]re|we are) going to)"
_POST = (r"(?:(?:(?:daa?l|likh|(?:post|share) kar)(?: d)?|d)(?:u|oo)ng[ai]|"
         r"(?:(?:डाल|लिख|(?:पोस्ट|शेयर) कर)(?: द)?|द)ू[ँं]ग[ाी])")
_OBJECT = r"(?:review|रिव्यू|photos?(?: ke saath)?|video|reel|वीडियो|फोटो)"
_SHAMING = re.compile(r"(?<!\w)(?:" + "|".join([
    rf"{_PLATFORM}\s+(?:pe|par|पर|पे)\s+(?:(?:{_OBJECT}|{_RATING})\s+)?{_POST}",
    rf"{_FUTURE}\s+(?:post|share|put|write|leave)\s+(?:(?:this|it|(?:a |the )?(?:review|video|reel|photos?))\s+)?"
    rf"(?:on|to)\s+{_PLATFORM}",
    rf"{_RATING}\s+{_POST}|{_FUTURE}\s+(?:leave|give|post|write)\s+(?:you\s+)?(?:a\s+)?{_RATING}",
    rf"{_FUTURE}\s+(?:make|post|share) a (?:reel|video)(?: about this| of this)? and tag",
    rf"{_FUTURE}\s+(?:(?:tell|warn) everyone|let everyone see)|everyone will see (?:how|what)",
    r"sab\s*ko\s+bataa?(?:u|oo)ng[ai]|सबको\s+बता[ऊउ][ँं]ग[ाी]",
]) + r")(?!\w)", re.I)


def shaming_hits(texts) -> list[str]:
    return [match.group() for text in texts for match in _SHAMING.finditer(text or "")]


def escalation_reason(mood, legal, safety, legal_words, public_threat):
    if legal_words or (legal and not public_threat):
        return "legal_threat"
    if safety:
        return "safety_risk"
    return "angry" if public_threat or mood == "angry" else "none"


# ---------------------------------------------------------------- money going back
# A refund is a person's decision: the AI never agrees to one, it hands the request to an advisor.
REFUND_PATTERNS = [
    r"\brefund", r"\bmoney\s+back\b", r"\bcharge\s*back\b",
    r"\breturn\s+(my|the|our)\s+(money|amount|payment|advance)\b",
    r"\b(paise?|paisa|amount|payment|advance)\s+(wapas|vapas|wapis|vapis|lauta|return)",
    r"रिफंड", r"पैसे?\s*(वापस|वापिस|लौटा)",
]
_REFUND = [re.compile(p, re.I) for p in REFUND_PATTERNS]


def refund_hits(texts):
    return [m.group(0) for t in texts for rx in _REFUND for m in [rx.search(t or "")] if m]


# ---------------------------------------------------------------- courtesy vs. real praise
# Closed class of politeness and acknowledgement words (English, Hinglish, Devanagari).
# A quote made only of these, plus emoji and punctuation, is good manners, not a positive mood.
COURTESY_WORDS = set("""
thanks thank you thx ty tq thnx thanku thankyou shukriya dhanyavad dhanyawad dhanyawaad
ok okay okk okie k haan han ha ji jee theek thik hai sure please pls plz sir madam maam mam
bhai bhaiya sorry done noted alright fine kar do dena final
धन्यवाद शुक्रिया ठीक है जी हाँ हां
""".split())


def _words(text):
    """Words by Unicode category, so Devanagari vowel signs stay inside their word and emoji,
    punctuation and digits act as separators."""
    s = str(text or "").lower().replace("'", "").replace("’", "")
    s = "".join(" " if unicodedata.category(ch)[0] in "PSZCN" else ch for ch in s)
    return [w for w in s.split() if any(unicodedata.category(ch)[0] == "L" for ch in w)]


def courtesy_only(quote) -> bool:
    """True when the quote has no word outside the courtesy set (an empty quote counts too)."""
    return all(w in COURTESY_WORDS for w in _words(quote))


# ---------------------------------------------------------------- rules-only fallback
def rules_only(customer_texts):
    """Used only when the LLM is unavailable. Coarse on purpose; ticket is marked needs_human."""
    text = " ".join(customer_texts)
    low = text.lower()
    public_threat = bool(shaming_hits(customer_texts))

    def has(*words):
        return any(w in low for w in words)

    if has("cancel", "रद्द", "कैंसल"):
        intent = "cancel"
    elif has("reschedule", "shift kar", "postpone", "ki jagah", "instead", "की जगह"):
        intent = "reschedule"
    elif has("pickup", "pick up", "pick-up", "पिकअप"):
        intent = "pickup_drop"
    elif has("insurance", "policy", "इंश्योरेंस", "बीमा"):
        intent = "insurance_renewal"
    elif public_threat or has("chor", "cheat", "fraud", "धोखा", "complaint", "worst", "बेकार"):
        intent = "complaint"
    elif has("bill", "payment", "pending", "upi", "बकाया", "बिल", "paid"):
        intent = "payment_query"
    elif has("ready", "kab tak", "kab milegi", "part", "status", "कब तक", "तैयार", "मिलेगी"):
        intent = "status_query"
    elif has("service", "servicing", "सर्विस", "book", "slot"):
        intent = "service_booking"
    else:
        intent = "other"
    letters = [c for c in text if c.isalpha() and c.isascii()]
    caps = sum(c.isupper() for c in letters) / max(1, len(letters))
    angry = public_threat or (caps > 0.6 and len(letters) > 20) or has("chor", "cheat", "धोखेबाज़", "bakwas", "worst")
    return {
        "intent": intent,
        "mood": "angry" if angry else "neutral",
        "legal_threat": bool(legal_hits(customer_texts)),
        "safety_risk": has("brake fail", "brakes failed", "smoke", "धुआं", "unsafe"),
    }
