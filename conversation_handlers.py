"""respond(state, merchant_message) -> {"action": send|wait|end, ...}

Decision order (first match wins):
  1. opt-out / explicit stop            -> end   (blocklist the merchant)
  2. auto-reply (canned or repeated)    -> 1st: one owner-directed nudge, 2nd: wait 24h, 3rd+: end
  3. abusive                            -> 1st: calm one-liner that stays on mission, 2nd: end
  4. not interested                     -> end   (graceful)
  5. "later / busy"                     -> wait
  6. off-topic ask (GST, loans, ...)    -> polite decline + back to the original topic
  7. commitment ("let's do it")         -> ACTION MODE immediately (no qualifying questions)
  8. customer reply (slot pick etc.)    -> booking confirmation flow
  9. anything else (question/curveball) -> LLM answer grounded in contexts, else safe fallback
Safety rails: turn cap, anti-repetition, language mirroring per turn.
"""
import json
import re
import time

import composer as C
import llm

MAX_TURNS = 8

# ---------------------------------------------------------------- classifiers


def _n(s):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s\u0900-\u097F']", " ", (s or "").lower())).strip()


AUTO_PATTERNS = [
    r"thank(s| you) for (contacting|reaching out|messaging|getting in touch)",
    r"(our|the) team (will|shall) (get back|respond|reply|reach|contact|revert)",
    r"(we|i) (will|'ll|shall) (get back|respond|reply|revert) (to you )?(shortly|soon|as soon)",
    r"will respond (to you )?shortly",
    r"automated (assistant|reply|response|message|greeting)",
    r"auto[- ]?reply",
    r"this is an automated",
    r"(currently|presently) (unavailable|closed|away|not available)",
    r"(outside|out of) (of )?(our )?(business|working|office) hours",
    r"our (business|working|office) hours (are|is)",
    r"aapki jaankari ke liye",
    r"bahut[- ]?bahut shukriya",
    r"(hamari|humari) team tak",
    r"team tak pahunch",
    r"(main|mai) ek automated",
    r"aapke sandesh ke liye (dhanyavaad|shukriya)",
    r"message (dene|karne) ke liye (dhanyavaad|shukriya).*(sampark|jaldi)",
    r"we have received your (message|query|enquiry|inquiry)",
    r"thanks? for your (message|enquiry|inquiry)\b.*\b(team|shortly|soon)",
]
AUTO_RE = [re.compile(p) for p in AUTO_PATTERNS]

OPTOUT_RE = re.compile(
    r"\b(stop (messaging|texting|sending|contacting|whatsapp)|don'?t (message|text|contact|call) me|do not (message|contact)|"
    r"unsubscribe|remove (my )?(number|me)|leave me alone|mat bhejo|message mat|band karo|band kar do|"
    r"bhejna band|pareshan mat|opt[- ]?out|block)\b|^stop$")
ABUSE_RE = re.compile(
    r"\b(fuck\w*|shit\w*|idiot\w*|stupid\w*|bastard\w*|useless|nonsense|rubbish|spam\w*|scam\w*|fraud\w*|bakwas|bekaar|chutiya\w*|harami\w*|"
    r"madarchod|bhenchod|gandu\w*|shut up|pagal|waste of time|morons?|crap)\b")
NOT_INTERESTED_RE = re.compile(
    r"\b(not interested|no thanks|no thank you|nahi chahiye|nahin chahiye|nahi chahiye|rehne do|no need|don'?t need|"
    r"interest nahi|zaroorat nahi|not required|nahi karna|mujhe nahi)\b")
LATER_RE = re.compile(
    r"\b(later|busy|baad mein|baad me|kal baat|kal karte|abhi nahi|not now|remind me|call me (later|tomorrow)|"
    r"free nahi|in a meeting|meeting mein|will let you know|let you know|get back to you|sochkar|soch ke|think about it)\b")
TOMORROW_RE = re.compile(r"\b(tomorrow|kal|next week|agle hafte)\b")
OFFTOPIC_RE = re.compile(
    r"\b(gst|itr|income tax|tax return|accounting|bookkeeping|loan|insurance|legal (case|notice)|lawyer|court|visa|passport|"
    r"salary|payroll|recipe|cricket|ipl score|stock|crypto|bitcoin|horoscope|politics|election|homework|resume|job)\b")
COMMIT_RE = re.compile(
    r"\b(?:let'?s do it|lets do it|let'?s go|lets go|go ahead|go for it|do it|proceed|sounds good|works for me|"
    r"what'?s next|whats next|how do i (start|join)|i want to join|want to join|i'?ll join|"
    r"(?:yes|yeah|yep|yup|sure|ok(?:ay)?|haan|han|haanji|ji haan|theek hai|thik hai|chalega|chalo|kar do|karo|kardo|bhej do|bhejo|send(?: it| me)?)|"
    r"jud\w{0,3}na (?:hai|chah\w*)|join (?:karna|krna|kar)\w*|shuru (karo|kar do)|start (karo|kar do|it)|confirm)\b", re.I)
QUESTION_RE = re.compile(r"(\?|\b(what|how|why|when|which|who|kya|kaise|kyun|kyu|kitna|kitne|kab|kaun|kahan|price|cost|charges?)\b)")
HINDI_MARK = re.compile(r"\b(hai|hain|nahi|nahin|kya|kaise|karo|kar|mujhe|aap|aapka|haan|theek|chahiye|bhai|ji|accha|achha|kal|abhi|mera|meri|hum|kitna|bhej|shukriya|dhanyavaad|bilkul|zaroor|baat|baad|mein|isme|usme|abhi|sab|bas)\b")


def is_auto_reply(msg, prior_merchant_msgs):
    t = _n(msg)
    if not t:
        return False
    if any(r.search(t) for r in AUTO_RE):
        return True
    # verbatim repeat of an earlier merchant message (>= 15 chars to avoid "ok"/"yes")
    if len(t) >= 15 and sum(1 for p in prior_merchant_msgs if _n(p) == t) >= 1:
        return True
    return False


def classify(msg, prior_merchant_msgs, from_role="merchant"):
    t = _n(msg)
    if OPTOUT_RE.search(t):
        return "optout"
    if from_role == "merchant" and is_auto_reply(msg, prior_merchant_msgs):
        return "auto_reply"
    if ABUSE_RE.search(t):
        return "abusive"
    if NOT_INTERESTED_RE.search(t):
        return "not_interested"
    if OFFTOPIC_RE.search(t):
        return "offtopic"
    if LATER_RE.search(t) and not COMMIT_RE.match(t):
        return "later"
    if COMMIT_RE.search(t) and len(t) <= 140 and not re.search(r"\b(but|lekin|par|magar|however|first|pehle)\b", t):
        return "commit"
    if QUESTION_RE.search(t):
        return "question"
    return "other"


def reply_is_hinglish(msg, default):
    """Mirror the language of THIS turn; fall back to the merchant default only for tiny ambiguous inputs."""
    t = _n(msg)
    if re.search(r"[\u0900-\u097F]", msg or ""):
        return True
    hits = len(HINDI_MARK.findall(t))
    words = t.split()
    if hits >= 2 or (hits >= 1 and len(words) <= 4):
        return True
    if hits == 0 and len(words) >= 2 and re.search(r"[a-z]", t):
        return False
    return default


# ---------------------------------------------------------------- helpers


def _ctx(state):
    return state.get("category") or {}, state.get("merchant") or {}, state.get("trigger") or {}, state.get("customer")


def _sal(state):
    cat, m, _, _ = _ctx(state)
    return C.salutation(cat, m) if m else "there"


def _remember(state, body):
    state.setdefault("bot_bodies", []).append(body)


def _send(state, body, cta, why):
    """Anti-repetition guard + bookkeeping."""
    prev = state.get("bot_bodies", [])
    if body.strip() in prev:
        return {"action": "end", "rationale": "Would repeat an earlier message verbatim; exiting instead of spamming."}
    _remember(state, body)
    return {"action": "send", "body": body, "cta": cta, "rationale": why}


# ---------------------------------------------------------------- canned replies


def _topic(state, hi=False):
    """Short noun phrase for what the conversation is about."""
    cat, m, trig, _ = _ctx(state)
    kind = C.norm_kind(trig.get("kind"))
    rs = C.resolve(cat, m, trig, state.get("customer"))
    item = rs["payload"].get("top_item") or {}
    return item.get("title") or C._headline(C.Ctx(cat, m, trig, state.get("customer"), rs, None)) \
        or (C.humanize(kind) if kind else ("aapki listing" if hi else "your listing"))


def action_mode(state, hi):
    """Merchant said yes: do the work now. No qualifying questions."""
    cat, m, trig, cust = _ctx(state)
    kind = C.norm_kind(trig.get("kind"))
    rs = C.resolve(cat, m, trig, cust)
    sal = _sal(state)
    offer = (rs["active_offers"] or [None])[0]
    if kind == "research_digest":
        it = rs["payload"].get("top_item") or {}
        title, src = it.get("title", "the digest item"), it.get("source", "")
        body = (f"{sal}, sending now: (1) the 2-min abstract of '{title}'{' — ' + src if src else ''}, and (2) a patient-education WhatsApp draft below. "
                f"Draft: \"Hello, a quick note from our clinic: {title}{' (' + src + ')' if src else ''}. Reply here to book your recall visit.\" "
                f"Reply CONFIRM and I'll queue it for your patient list; send edits and I'll redo it."
                if not hi else
                f"{sal}, bhej raha hoon: (1) '{title}' ka 2-min abstract{' — ' + src if src else ''}, aur (2) patient-education WhatsApp ka draft neeche. "
                f"Draft: \"Namaste, hamare clinic se ek chhota note: {title}{' (' + src + ')' if src else ''}. Recall visit book karne ke liye yahin reply karein.\" "
                f"CONFIRM likhein, main patient list ke liye queue kar dunga; badlav chahiye to bata dein.")
        return body, "binary_yes_stop", "Merchant accepted; delivered the promised artifacts immediately with a single CONFIRM step."
    if kind in ("perf_dip", "perf_spike", "dormant_with_vera", "milestone_reached"):
        body = (f"On it, {sal}. Drafting your listing post{' around ' + offer if offer else ''} and a 3-step fix list now — "
                f"you'll see both here in a few minutes. Reply CONFIRM to publish the post as soon as it lands."
                if not hi else
                f"Ho gaya samjho, {sal}. Listing post{' ' + offer + ' ke saath' if offer else ''} aur 3-step fix list abhi draft kar rahi hoon — "
                f"kuch minute mein yahin milegi. Post publish karne ke liye CONFIRM likh dena.")
        return body, "binary_yes_stop", "Commitment detected; switched from pitch to execution with a single confirm step."
    if kind in ("recall_due", "customer_lapsed", "appointment_tomorrow", "unplanned_slot_open") or cust:
        body = ("Done — your slot is noted. We'll send the confirmation here shortly; reply CHANGE if you need a different time."
                if not hi else "Done — aapka slot note kar liya hai. Confirmation yahin bhej denge; time badalna ho to CHANGE likh dein.")
        return body, "none", "Customer accepted; confirmed immediately."
    topic = _topic(state, hi)
    body = (f"Great, {sal} — starting now on {topic}. I'm drafting everything and will send it here in a few minutes; reply CONFIRM once you've seen it and I'll proceed."
            if not hi else
            f"Badhiya, {sal} — {topic} par abhi kaam shuru kar rahi hoon. Draft yahin bhejti hoon, dekh kar CONFIRM likh dena, main aage badh jaungi.")
    return body, "binary_yes_stop", "Commitment detected; starting the action immediately."


def auto_reply_nudge(state, hi):
    sal = _sal(state)
    return ((f"Lagta hai yeh auto-reply hai. {sal} ya manager jab free ho, bas ek baar 'YES' likh dein — 2 minute ka kaam hai, baaki main sambhal lungi."
             if hi else
             f"Looks like an auto-reply. When {sal} or the manager sees this, just reply 'YES' — it's a 2-minute job and I'll handle the rest."),
            "binary_yes_stop")


def exit_polite(state, hi, reason):
    sal = _sal(state)
    if reason == "optout":
        return ("Theek hai, main aur message nahi bhejungi. Kabhi zaroorat ho to yahin likh dena. Shukriya!" if hi
                else "Understood — I won't message again. If you ever want help with your listing, just write here. Thank you!")
    if reason == "auto":
        return (f"Samajh gayi — main {sal} se seedha connect karne ki koshish karungi. Aapka din accha rahe!" if hi
                else f"Understood — I'll reach the owner directly. Have a good day!")
    return (f"Koi baat nahi, {sal}. Jab bhi zaroorat ho yahin likh dena. Shubhkamnayein!" if hi
            else f"No problem, {sal}. Whenever it's useful, just write here. Best wishes!")


def abusive_first(state, hi):
    cat, m, trig, _ = _ctx(state)
    return ("Maafi chahti hoon agar message pareshan kar gaya. Main sirf aapke listing ke kaam ki baatein bhejti hoon — aap kahein to rok deti hoon (STOP likh dein), ya bas ek kaam ki cheez dikha dun?"
            if hi else
            "Sorry if this came at a bad time. I only send things that matter to your listing — reply STOP and I'll stop, or tell me what would actually be useful.")


def offtopic_reply(state, hi, msg):
    topic = _topic(state, hi)
    return ((f"Yeh mere scope se bahar hai — main sirf aapki magicpin/Google listing, offers aur customers ke liye madad kar sakti hoon, iske liye kisi CA/expert se baat karna behtar rahega. "
             f"Jahan hum the: {topic} — aage badhaun? Reply YES.")
            if hi else
            (f"That one's outside what I can help with — I handle your listing, offers and customer outreach, so for that you'd want a specialist. "
             f"Back to where we were: {topic}. Want me to go ahead? Reply YES."))


def wait_seconds(msg):
    return 86400 if TOMORROW_RE.search(_n(msg)) else 3600


# ---------------------------------------------------------------- customer flow


def customer_flow(state, msg, hi):
    """Customer replying to a merchant-on-behalf message (slot pick, question, etc.)."""
    cat, m, trig, cust = _ctx(state)
    t = _n(msg)
    biz = C.g(m, "identity", "name", default="our clinic")
    name = C.g(cust or {}, "identity", "name", default="")
    raw = trig.get("payload", {}).get("slots") or trig.get("payload", {}).get("available_slots") or m.get("available_slots") or []
    slots = [C.clean(s.get("label") if isinstance(s, dict) else s) for s in raw[:2]]
    pick = None
    if re.fullmatch(r"1|one|first|pehla", t) and len(slots) >= 1:
        pick = slots[0]
    elif re.fullmatch(r"2|two|second|dusra", t) and len(slots) >= 2:
        pick = slots[1]
    else:
        for s in slots:
            if s and s.lower() in t:
                pick = s
    if pick:
        return _send(state, (f"Done {name}! Aapka slot {pick} ke liye confirm hai. {biz} mein milte hain." if hi
                             else f"Done{', ' + name if name else ''}! You're booked for {pick} at {biz}. See you then."),
                     "none", "Customer chose a real slot; confirmed.")
    return None


# ---------------------------------------------------------------- LLM reply


REPLY_SYSTEM = """You are Vera, magicpin's merchant assistant, continuing a WhatsApp conversation. Reply to the merchant's latest message.

Rules: ground every fact in the JSON (never invent numbers, offers, studies, availability); mirror the merchant's language of THIS turn (Roman-script Hindi-English if they write that way); short (<= 70 words); exactly one CTA as the last sentence; no re-introduction; no hype; respect category voice and taboo words.
- If the message is a question: answer it directly from the data in 1-2 sentences, (if the data isn't there say you'll confirm rather than guess), then return to the next step with one CTA.
- If it's neither a question nor a commitment: acknowledge specifically, add one new piece of value, one CTA.
- Never ask a qualifying question when the merchant has already agreed.
Output ONLY JSON: {"body": "...", "cta": "open_ended"|"binary_yes_stop"|"none", "rationale": "..."}"""


def llm_reply(state, msg, intent, hi, deadline=None):
    if not llm.available():
        return None
    cat, m, trig, cust = _ctx(state)
    rs = C.resolve(cat, m, trig, cust)
    blob = {
        "intent_detected": intent,
        "language_mode": "hinglish" if hi else "English",
        "salutation_hint": rs["salutation"],
        "category": C._compact_category(cat, rs["payload"]),
        "merchant": {k: v for k, v in m.items() if k != "conversation_history"},
        "trigger": {**{k: v for k, v in trig.items() if k != "payload"}, "payload": rs["payload"]},
        "customer": cust,
        "conversation": state.get("turns", [])[-8:],
        "merchant_latest_message": msg,
        "already_said_do_not_repeat": state.get("bot_bodies", [])[-3:],
    }
    tmo = 15 if not deadline else min(15, max(4, deadline - time.monotonic() - 2))
    out = C.parse_json(llm.complete(REPLY_SYSTEM, json.dumps(blob, ensure_ascii=False, default=str), max_tokens=500, timeout=tmo))
    if not out or not isinstance(out.get("body"), str):
        return None
    rs2 = dict(rs, hinglish=hi)
    probs = C.validate(out, cat, m, trig, cust, rs2, state.get("bot_bodies", []))
    # question answers may legitimately restate context numbers; only hard-fail on taboo/dup/lang
    hard = [p for p in probs if "taboo" in p or "identical" in p or "Devanagari" in p or "too short" in p]
    if hard:
        return None
    if intent == "commit" and re.search(r"\b(would you|do you|can you tell|what if|how about)\b", out["body"].lower()):
        return None
    return out


# ---------------------------------------------------------------- main entry


def respond(state: dict, merchant_message: str, from_role: str = "merchant", turn_number: int = 2,
            deadline: float = None) -> dict:
    """state is mutated (turns, counters). Returns the /v1/reply response dict."""
    msg = (merchant_message or "").strip()
    turns = state.setdefault("turns", [])
    prior = [t["body"] for t in turns if t["from"] in ("merchant", "customer")]
    mstats = state.setdefault("mstats", {"auto_count": 0, "history": []})  # shared across this merchant's conversations
    per_merchant_prior = list(mstats["history"])
    mstats["history"] = (mstats["history"] + [msg])[-12:]
    turns.append({"from": from_role, "body": msg})

    default_hi = C.is_hinglish(state.get("merchant") or {}, state.get("customer"))
    hi = reply_is_hinglish(msg, default_hi) if msg else default_hi

    # turn cap / unanswered-nudge cap
    if len([t for t in turns if t["from"] == "vera"]) >= MAX_TURNS or turn_number > MAX_TURNS + 2:
        return {"action": "end", "rationale": "Turn cap reached; exiting rather than over-messaging."}

    intent = classify(msg, prior + per_merchant_prior, from_role)
    state["last_intent"] = intent

    if intent != "auto_reply":
        mstats["auto_count"] = 0  # a genuine human reply resets the streak
    if intent == "optout":
        state["blocked"] = True
        mstats["blocked"] = True
        return {"action": "end", "body": exit_polite(state, hi, "optout"), "rationale": "Explicit opt-out; honoring immediately and suppressing future sends."}

    if intent == "auto_reply":
        mstats["auto_count"] += 1
        n = mstats["auto_count"]
        if n == 1:
            body, cta = auto_reply_nudge(state, hi)
            return _send(state, body, cta, "Canned auto-reply detected; one owner-directed nudge instead of continuing to pitch a bot.")
        if n == 2:
            return {"action": "wait", "wait_seconds": 86400,
                    "rationale": "Second identical/canned auto-reply; backing off 24h so the real owner can see the thread."}
        mstats["blocked_until"] = time.time() + 86400
        return {"action": "end", "rationale": "Auto-reply repeated 3+ times; no human on the other side. Exiting gracefully."}

    if intent == "abusive":
        state["abuse_count"] = state.get("abuse_count", 0) + 1
        if state["abuse_count"] >= 2:
            return {"action": "end", "body": exit_polite(state, hi, "optout"), "rationale": "Repeated hostility; ending politely."}
        return _send(state, abusive_first(state, hi), "open_ended", "Hostile message: de-escalate, offer STOP, stay on mission.")

    if intent == "not_interested":
        return {"action": "end", "body": exit_polite(state, hi, "ni"), "rationale": "Merchant declined; exiting gracefully without a counter-pitch."}

    if intent == "later":
        return {"action": "wait", "wait_seconds": wait_seconds(msg), "rationale": "Merchant asked for time; backing off."}

    if intent == "offtopic":
        return _send(state, offtopic_reply(state, hi, msg), "binary_yes_stop", "Off-topic request declined politely; steered back to the open item.")

    if from_role == "customer":
        res = customer_flow(state, msg, hi)
        if res:
            return res

    if intent == "commit":
        out = llm_reply(state, msg, "commit", hi, deadline)
        if out:
            return _send(state, C.clean(out["body"]), out.get("cta", "binary_yes_stop"), out.get("rationale", "Commitment → action"))
        body, cta, why = action_mode(state, hi)
        return _send(state, body, cta, why)

    # question / other
    out = llm_reply(state, msg, intent, hi, deadline)
    if out:
        return _send(state, C.clean(out["body"]), out.get("cta", "open_ended"), out.get("rationale", "Grounded answer + next step"))

    cat, m, trig, cust = _ctx(state)
    rs = C.resolve(cat, m, trig, cust)
    offer = (rs["active_offers"] or [None])[0]
    sal = _sal(state)
    if intent == "question":
        t = _n(msg)
        if re.search(r"price|cost|charges?|kitna|rate|fees?", t) and offer:
            body = (f"{sal}, abhi active offer hai: {offer}. Isse aage badhaun? Reply YES." if hi
                    else f"Your active offer right now is {offer}. Want me to build the next step around it? Reply YES.")
        else:
            body = (f"Achha sawaal, {sal} — exact number main confirm karke bhejti hoon, andaaze se nahi batana chahti. Tab tak {_topic(state, hi)} par aage badhaun? Reply YES." if hi
                    else f"Good question, {sal} — I'd rather confirm the exact figure than guess, and I'll come back with it. Meanwhile, shall I move ahead on {_topic(state, hi)}? Reply YES.")
        return _send(state, body, "binary_yes_stop", "Question answered from available data or deferred honestly; back to the next step.")
    body = (f"Samajh gayi, {sal}. {_topic(state, hi)} par main draft taiyaar rakhti hoon — bas YES likh dein to bhej dun." if hi
            else f"Noted, {sal}. I'll keep a draft ready on {_topic(state, hi)} — reply YES and I'll send it over.")
    return _send(state, body, "binary_yes_stop", "Acknowledged and kept the thread moving with a single low-friction ask.")
