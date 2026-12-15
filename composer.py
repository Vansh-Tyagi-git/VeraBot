"""compose(category, merchant, trigger, customer) -> message dict.

Pipeline:
  1. resolve   – join trigger payload references (e.g. top_item_id) against the category
                 digest, derive language mode, salutation, active offer, peer gaps.
  2. generate  – LLM (temperature 0) with a trigger-kind playbook; JSON out.
  3. validate  – grounding check (numbers/URLs must exist in the contexts), taboo words,
                 language match, CTA shape, no fluff openers. One repair retry.
  4. fallback  – deterministic, trigger-aware templates. Never fails, never fabricates.
"""
import json
import re
import time
from datetime import datetime, timezone

import llm

COMPOSER_VERSION = "composer_v1"

# --------------------------------------------------------------------------- helpers


def g(d, *path, default=None):
    cur = d
    for p in path:
        if isinstance(cur, dict):
            cur = cur.get(p)
        elif isinstance(cur, list) and isinstance(p, int) and -len(cur) <= p < len(cur):
            cur = cur[p]
        else:
            return default
        if cur is None:
            return default
    return cur


def parse_ts(s):
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def norm_kind(kind: str) -> str:
    k = (kind or "").lower().strip()
    aliases = {
        "research_digest_release": "research_digest",
        "category_research_digest_release": "research_digest",
        "digest_release": "research_digest",
        "curious_ask_due": "scheduled_recurring",
        "weekly_curious_ask": "scheduled_recurring",
        "customer_lapsed_hard": "customer_lapsed",
        "customer_lapsed_soft": "customer_lapsed",
        "recall": "recall_due",
        "weather": "weather_heatwave",
        "festival": "festival_upcoming",
        "appointment_reminder": "appointment_tomorrow",
    }
    return aliases.get(k, k)


def pct(x):
    """0.021 -> '2.1' ; 18 -> '18'; accepts ratios or already-percent numbers."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return str(x)
    if abs(v) <= 1.5:
        v *= 100
    return f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{v:.1f}"


def clean(s):
    return re.sub(r"\s+", " ", str(s)).strip() if s is not None else ""


def humanize(s):
    return clean(str(s).replace("_", " "))


def is_hinglish(merchant, customer=None):
    if customer:
        pref = str(g(customer, "identity", "language_pref", default="")).lower()
        if "hi" in pref:
            return True
        if pref:
            return False
    langs = [str(x).lower() for x in (g(merchant, "identity", "languages", default=[]) or [])]
    return any(l.startswith("hi") for l in langs)


def salutation(category, merchant):
    ident = merchant.get("identity", {}) or {}
    owner = clean(ident.get("owner_first_name") or "")
    name = clean(ident.get("name") or "")
    slug = (category.get("slug") or merchant.get("category_slug") or "").lower()
    if owner:
        if slug in ("dentists", "doctors", "clinics") and not owner.lower().startswith("dr"):
            return f"Dr. {owner}"
        return owner
    return name or "there"


def active_offers(merchant):
    return [o.get("title") for o in (merchant.get("offers") or []) if o.get("status") == "active" and o.get("title")]


def taboo_words(category):
    v = category.get("voice", {}) or {}
    words = list(v.get("vocab_taboo") or []) + list(v.get("taboos") or [])
    return [clean(w).lower() for w in words if w]


# --------------------------------------------------------------------------- resolve


def resolve(category, merchant, trigger, customer, now=None):
    """Enrich trigger payload with referenced digest items and derive helper facts."""
    payload = dict(trigger.get("payload") or {})
    digest = category.get("digest") or []
    by_id = {d.get("id"): d for d in digest if isinstance(d, dict)}
    for key in ("top_item_id", "digest_item_id", "item_id"):
        if payload.get(key) in by_id:
            payload["top_item"] = by_id[payload[key]]
    if "top_item" not in payload and norm_kind(trigger.get("kind")) == "research_digest" and digest:
        payload["top_item"] = digest[0]

    m_ctr = g(merchant, "performance", "ctr")
    p_ctr = g(category, "peer_stats", "avg_ctr")
    ctr_gap = None
    if isinstance(m_ctr, (int, float)) and isinstance(p_ctr, (int, float)) and p_ctr:
        ctr_gap = {"merchant_ctr_pct": f"{m_ctr*100:.1f}", "peer_ctr_pct": f"{p_ctr*100:.1f}", "below_peer": m_ctr < p_ctr}

    hi = is_hinglish(merchant, customer)
    langs = [str(x).lower() for x in (g(merchant, "identity", "languages", default=[]) or [])]
    explicit_pref = str(g(customer or {}, "identity", "language_pref", default="")).lower()
    # strict = preference is explicit (customer says hi-en mix) or merchant has no English
    strict = bool(hi and ("hi" in explicit_pref or (customer is None and langs and not any(l.startswith("en") for l in langs))))
    slug = (category.get("slug") or merchant.get("category_slug") or "").lower()
    if hi and not strict and customer is None and slug in ("dentists", "pharmacies") \
            and norm_kind(trigger.get("kind")) in ("research_digest", "regulation_change"):
        hi = False  # clinical peer-to-peer content stays in precise English for bilingual clinicians
    return {
        "payload": payload,
        "salutation": salutation(category, merchant),
        "language_mode": ("hinglish: natural Roman-script Hindi-English code-mix; keep numbers, prices, product and "
                          "technical terms in English" if hi else "English (plain; a couple of Hindi words are fine only if natural)"),
        "hinglish": hi,
        "hinglish_strict": strict,
        "active_offers": active_offers(merchant),
        "ctr_vs_peer": ctr_gap,
    }


# --------------------------------------------------------------------------- LLM prompt

SYSTEM_PROMPT = """You write single WhatsApp messages for magicpin's merchant assistant "Vera" (merchant-facing) or on behalf of a merchant to their own customer. A strict judge scores: specificity, category fit, merchant fit, trigger relevance (why NOW), engagement compulsion.

HARD RULES
1. Ground EVERYTHING in the JSON given. Every number, date, price, source, name, slot, study must appear there. Never invent offers, citations, competitors, discounts, stats, or availability. If a fact is absent, leave it out.
2. Specificity: use 1-3 concrete, verifiable anchors (exact figure, date, headline + source, peer comparison such as "CTR 2.1% vs peer median 3.0%"). Never generic ("boost your sales", "X% off").
3. Why-now: the first sentence must make the trigger explicit using its payload data.
4. Offers: express as service + price exactly as in merchant.offers (status active) or category.offer_catalog ("Dental Cleaning @ ₹299"). Do not invent discount percentages.
5. Voice: follow category.voice. Peer/colleague tone, never promotional hype, no ALL CAPS, no "amazing/best deal". Words in voice taboos/vocab_taboo must NEVER appear. Clinical categories (dentists, pharmacies): precise, source-cited, no medical claims or promises.
6. Language: if language_mode says hinglish, write natural Roman-script Hindi-English code-mix (e.g. "Aapke liye 2 slots ready hain"); otherwise plain English. Keep names, prices, and technical terms as given.
7. Exactly ONE call-to-action, and it is the LAST sentence. Action triggers: a binary "Reply YES" (STOP only when opting out is natural). Pure information triggers: an open curiosity question or no CTA. Customer booking flows may offer numbered slots ("Reply 1 for Wed, 2 for Thu").
8. Compulsion: pick the 1-2 levers that fit: curiosity ("want to see who?"), loss aversion (what they're missing, with a number), social proof (ONLY real peer numbers from the data), effort externalization ("I've drafted X — just say go"), asking the merchant one specific question, reciprocity ("noticed this in your account").
9. Length: ~25-80 words. No preamble ("I hope you're well"), no self-introduction, no repeating the merchant's own name/clinic back at them beyond the greeting, at most one emoji (customer messages only).
10. Address the merchant with salutation_hint. Never expose internal jargon (trigger ids, "suppression", "payload", "signals", "CTR" is OK if the category audience knows it, otherwise say "click-through").
11. Customer-facing (customer context present): write AS the merchant ("<Clinic name> here"), greet the customer by first name, honor language_pref, preferred slots, and consent.scope (don't pitch beyond consented scope). send_as = merchant_on_behalf.
12. Never repeat a message listed in previous_messages_to_avoid.

OUTPUT: ONLY a JSON object, no markdown:
{"body": "...", "cta": "open_ended" | "binary_yes_stop" | "multi_choice_slot" | "none", "rationale": "1-2 sentences: why this message, which levers, which trigger fact it anchors on"}"""

PLAYBOOKS = {
    "research_digest": "Lead with payload.top_item: exact finding, trial_n, source (journal + page/issue). Tie it to a cohort the merchant actually has (signals / customer_aggregate / patient_segment). Curiosity + reciprocity: offer to pull the abstract and draft a patient-education WhatsApp. Pure information: open-ended CTA.",
    "recall_due": "Customer-facing. State months since last visit and the service due. Offer ONLY real slots from the payload/merchant, honor preferred time, name the real offer price. Numbered slot choice is allowed.",
    "customer_lapsed": "Customer-facing, warm, zero guilt. Mention time since last visit, one real offer or reason to return, low-friction reply.",
    "appointment_tomorrow": "Customer-facing reminder: exact service/date/time from payload, one-tap confirm/reschedule reply.",
    "unplanned_slot_open": "Customer-facing: a real open slot from payload, why it's worth taking, reply to claim.",
    "perf_spike": "Name the metric, the % change and the window from payload. Explain what to do with the momentum (e.g. post/offer) and offer to draft it. Effort externalization.",
    "perf_dip": "Name metric + drop and window. Compare with peer stats if available. Give one likely cause visible in the data (stale posts, expired offer, signals) and offer a concrete fix. Loss aversion, no blame.",
    "milestone_reached": "Congratulate with the exact milestone number, then convert it into an action (social-proof post / review ask). Brief.",
    "dormant_with_vera": "Re-open without guilt. Lead with one fresh, specific thing from their account (a number that changed, an expiring offer) not 'we miss you'. Ask one easy question.",
    "festival_upcoming": "Name the festival and days left, connect to the category's seasonal demand and a real offer; offer to draft the campaign/post.",
    "weather_heatwave": "Name the temperature/city from payload and the category-specific demand shift; propose a matching offer/post.",
    "local_news_event": "State the event and its local impact on footfall/demand for this category; propose one concrete adaptation.",
    "regulation_change": "Cite the regulation/circular and effective date from payload; say exactly what it changes for this category; offer a checklist/draft. Precise, calm.",
    "competitor_opened": "Mention the new competitor facts from payload only (distance, type); curiosity ('want to see how their listing compares?'). No fear-mongering.",
    "category_trend_movement": "Cite the query + % change + segment from trend payload/category.trend_signals; link to a service the merchant offers; offer to draft a post.",
    "review_theme_emerged": "Quote the theme and count from payload (e.g. 3 reviews mention wait time); offer a reply template or fix. Reciprocity.",
    "scheduled_recurring": "Curious ask: ONE specific question about the merchant's week (e.g. most-asked treatment/dish), promise to turn the answer into something useful (post/offer). Asking-the-merchant lever.",
    "renewal_due": "Use subscription.days_remaining and what they got (performance numbers). Loss aversion, no pressure.",
    "profile_incomplete": "State exactly which profile items are missing and the effect; offer to fix it for them.",
}
DEFAULT_PLAYBOOK = "Anchor on the single most concrete fact in trigger.payload, explain why it matters to this specific merchant now, and end with one low-friction CTA."


def _compact_category(category, payload):
    c = {k: category.get(k) for k in ("slug", "voice", "peer_stats", "offer_catalog", "seasonal_beats") if category.get(k)}
    c["offer_catalog"] = (category.get("offer_catalog") or [])[:8]
    c["trend_signals"] = (category.get("trend_signals") or [])[:5]
    top_id = (payload.get("top_item") or {}).get("id")
    digest = [d for d in (category.get("digest") or []) if d.get("id") != top_id][:4]
    c["other_digest_items"] = digest
    c["patient_content_library"] = [
        {"id": x.get("id"), "title": x.get("title")} for x in (category.get("patient_content_library") or [])[:5]
    ]
    return c


def build_user_prompt(category, merchant, trigger, customer, rs, previous, now):
    kind = norm_kind(trigger.get("kind"))
    m = dict(merchant)
    m["conversation_history"] = (merchant.get("conversation_history") or [])[-4:]
    t = {k: v for k, v in trigger.items() if k != "payload"}
    t["payload"] = rs["payload"]
    blob = {
        "now": now,
        "salutation_hint": rs["salutation"],
        "language_mode": rs["language_mode"],
        "trigger_playbook": PLAYBOOKS.get(kind, DEFAULT_PLAYBOOK),
        "ctr_vs_peer": rs["ctr_vs_peer"],
        "active_offers": rs["active_offers"],
        "category": _compact_category(category, rs["payload"]),
        "merchant": m,
        "trigger": t,
        "customer": customer,
        "previous_messages_to_avoid": previous[-3:],
    }
    return "Compose the message.\n" + json.dumps(blob, ensure_ascii=False, default=str)


# --------------------------------------------------------------------------- validation

_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text):
    out = []
    for tok in _NUM.findall(text):
        t = tok.replace(",", "").rstrip(".")
        if t:
            out.append(t)
    return out


def _haystack(*objs):
    raw = json.dumps(objs, ensure_ascii=False, default=str)
    hay = set(_numbers(raw))
    # derived: ratios as percents, abs of negatives, rounded variants
    for tok in re.findall(r"-?\d+\.\d+|-?\d+", raw.replace(",", "")):
        try:
            v = float(tok)
        except ValueError:
            continue
        for x in {abs(v), abs(v) * 100}:
            hay.add(f"{x:.0f}")
            hay.add(f"{x:.1f}")
            hay.add(f"{x:.2f}".rstrip("0").rstrip("."))
            if x == int(x):
                hay.add(str(int(x)))
    return hay


JUNK_OPENERS = ("i hope", "hope you", "i'm reaching out", "i am reaching out", "hi, i'm vera", "hello, i am vera",
                "this is vera", "i am vera", "i'm vera")


def validate(out, category, merchant, trigger, customer, rs, previous):
    probs = []
    body = out.get("body") if isinstance(out, dict) else None
    if not isinstance(body, str) or len(body.strip()) < 20:
        return ["body missing or too short"]
    low = body.lower()
    if len(body) > 1100:
        probs.append("too long; keep under ~90 words")
    for w in taboo_words(category):
        if w and re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", low):
            probs.append(f"contains taboo word '{w}'")
    if low.lstrip().startswith(JUNK_OPENERS):
        probs.append("starts with fluff/self-introduction")
    if body.count("?") > 2:
        probs.append("more than one question/CTA")
    if re.search(r"\b(reply|say)\s+yes\b.*\b(reply|say)\s+(no|maybe)\b", low, re.S):
        probs.append("multiple competing CTAs")
    # language
    if rs["hinglish"] is False and re.search(r"[\u0900-\u097F]", body):
        probs.append("Devanagari used but merchant language is English")
    if rs.get("hinglish_strict"):
        markers = r"\b(aap|aapke|aapka|aapki|hai|hain|ke liye|kya|kar|karo|doon|dun|chahiye|mein|se|ko|ya|ek|abhi|apke|apka|ready|nahi|bhi)\b"
        if len(re.findall(markers, low)) < 2:
            probs.append("merchant prefers Hindi-English mix but message is plain English")
    # grounding: urls & numbers
    ctx_blob = json.dumps([category, merchant, trigger, customer, rs["payload"]], ensure_ascii=False, default=str)
    for url in re.findall(r"https?://\S+", body):
        if url.rstrip(".,)") not in ctx_blob:
            probs.append(f"url not in context: {url}")
    hay = _haystack(category, merchant, trigger, customer, rs["payload"])
    unknown = []
    for n in _numbers(body):
        try:
            if float(n) <= 31 and "." not in n:  # day-of-month / small counts / "2-min"
                continue
        except ValueError:
            continue
        if n not in hay and n.rstrip("0").rstrip(".") not in hay:
            unknown.append(n)
    if unknown:
        probs.append(f"numbers not found in provided context (do not invent): {sorted(set(unknown))[:5]}")
    if body.strip() in previous:
        probs.append("identical to a previous message")
    return probs


def parse_json(text):
    if not text:
        return None
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group())
    except json.JSONDecodeError:
        return None


# --------------------------------------------------------------------------- fallback templates


class Ctx:
    """Bundle handed to fallback templates."""

    def __init__(self, category, merchant, trigger, customer, rs, now):
        self.cat, self.m, self.t, self.cu = category, merchant, trigger, customer
        self.p = rs["payload"]
        self.sal = rs["salutation"]
        self.hi = rs["hinglish"]
        self.offers = rs["active_offers"]
        self.gap = rs["ctr_vs_peer"]
        self.now = parse_ts(now) or datetime.now(timezone.utc)
        self.biz = g(merchant, "identity", "name", default="")
        self.locality = g(merchant, "identity", "locality", default="")
        self.slug = (category.get("slug") or "").lower()

    def T(self, en, hi):
        return hi if self.hi else en

    def offer(self):
        if self.offers:
            return self.offers[0]
        cat = self.cat.get("offer_catalog") or []
        return cat[0].get("title") if cat and isinstance(cat[0], dict) else None

    def pick(self, *keys, default=None):
        for k in keys:
            if self.p.get(k) not in (None, "", []):
                return self.p[k]
        return default


def _headline(c):
    v = c.pick("headline", "title", "event", "name", "festival", "query", "theme", "metric", "regulation", "summary")
    return clean(v) if v else None


def fb_research_digest(c):
    it = c.p.get("top_item") or {}
    title = it.get("title") or _headline(c) or "a new item in this week's digest"
    src = it.get("source") or ""
    short = src.split(",")[0] if src else ""
    n = it.get("trial_n")
    seg = humanize(it.get("patient_segment") or "").replace("high risk", "high-risk")
    n_txt = f" ({n:,}-patient study)" if isinstance(n, int) else ""
    seg_en = f" Relevant to your {seg}." if seg else ""
    seg_hi = f" Aapke {seg} ke liye relevant hai." if seg else ""
    tail = f" — {src}" if src else ""
    body = c.T(
        f"{c.sal}, {short or 'this week'} has one worth your time: {title}{n_txt}.{seg_en} "
        f"Want me to pull the 2-min abstract and draft a patient-education WhatsApp you can share?{tail}",
        f"{c.sal}, {short or 'is hafte'} mein ek item aapke kaam ka hai: {title}{n_txt}.{seg_hi} "
        f"Main 2 min ka abstract nikaal ke patient-ed WhatsApp draft kar doon? Reply YES.{tail}")
    return body, "open_ended", "External digest item with a verifiable source, framed for the merchant's cohort; curiosity + effort externalization."


def fb_perf(c, up):
    metric = humanize(c.pick("metric", "kpi", default="views"))
    delta = c.pick("delta_pct", "change_pct", "delta", "pct_change")
    window = humanize(c.pick("window", "period", default="vs last week"))
    val = c.pick("value", "current", "current_value")
    d = pct(delta) if delta is not None else None
    d = d.lstrip("-") if d else d
    offer = c.offer()
    if up:
        lead = c.T(f"{c.sal}, your {metric} are up {d}% {window}" if d else f"{c.sal}, your {metric} jumped {window}",
                   f"{c.sal}, aapke {metric} {window} {d}% upar gaye hain" if d else f"{c.sal}, aapke {metric} {window} badhe hain")
        if val:
            lead += f" ({val})"
        ask = c.T(f" Good moment to push '{offer}' — want me to draft a post around it? Reply YES." if offer
                  else " Want me to draft a post to ride this momentum? Reply YES.",
                  f" Is momentum mein '{offer}' ka post chala dein? Draft main bana deti hoon — Reply YES." if offer
                  else " Is momentum ka post draft kar doon? Reply YES.")
        return lead + "." + ask, "binary_yes_stop", "Internal perf spike: concrete % and window, converted to a ready-to-go action."
    gap = c.gap
    peer = c.T(f" Peer median CTR is {gap['peer_ctr_pct']}% vs your {gap['merchant_ctr_pct']}%." if gap else "",
               f" Peer median CTR {gap['peer_ctr_pct']}% hai, aapka {gap['merchant_ctr_pct']}%." if gap else "")
    lead = c.T(f"{c.sal}, your {metric} dropped {d}% {window}." if d else f"{c.sal}, your {metric} dipped {window}.",
               f"{c.sal}, aapke {metric} {window} {d}% neeche aaye hain." if d else f"{c.sal}, aapke {metric} {window} neeche aaye hain.")
    ask = c.T(" I can check what changed (offers, posts, hours) and send a 3-step fix — Reply YES.",
              " Main check kar leti hoon kya badla (offer, post, hours) aur 3-step fix bhejti hoon — Reply YES.")
    return lead + peer + ask, "binary_yes_stop", "Internal perf dip: names the drop, anchors on peer benchmark, offers a concrete diagnosis."


def fb_milestone(c):
    val = c.pick("value", "milestone", "count", default="")
    metric = humanize(c.pick("metric", "kind", default="reviews"))
    body = c.T(f"{c.sal}, you just crossed {val} {metric} — congratulations. That's real social proof; want me to draft a thank-you post that uses it? Reply YES.",
               f"{c.sal}, aap {val} {metric} cross kar gaye — badhai! Is par ek thank-you post draft kar doon? Reply YES.")
    return body, "binary_yes_stop", "Milestone converted into a social-proof post."


def fb_dormant(c):
    views, calls = g(c.m, "performance", "views"), g(c.m, "performance", "calls")
    days = c.pick("days_since_last_message", "days_dormant", "days")
    fact = ""
    if views and calls is not None:
        fact = c.T(f" Your listing had {views:,} views and {calls} calls in the last 30 days.",
                   f" Pichle 30 din mein aapki listing par {views:,} views aur {calls} calls aaye.")
    sig = next((humanize(s) for s in (c.m.get("signals") or []) if "stale" in str(s) or "below" in str(s)), None)
    body = c.T(f"{c.sal},{' it has been ' + str(days) + ' days.' if days else ''}{fact} "
               f"{'Noticed: ' + sig + '. ' if sig else ''}Want a 2-minute look at what to fix first? Reply YES.",
               f"{c.sal},{' ' + str(days) + ' din ho gaye.' if days else ''}{fact} "
               f"{'Dikha: ' + sig + '. ' if sig else ''}Sabse pehle kya fix karein, 2 min mein dikha doon? Reply YES.")
    return body, "binary_yes_stop", "Dormancy re-open anchored on the merchant's own 30-day numbers, no guilt."


def fb_event(c, label):
    head = _headline(c) or label
    days = c.pick("days_until", "days_left", "in_days")
    when = c.T(f" in {days} days" if days is not None else "", f" {days} din mein" if days is not None else "")
    offer = c.offer()
    act = c.T(f"Want me to draft a post{' featuring ' + offer if offer else ''} for it? Reply YES.",
              f"{'Ek ' + offer + ' wala' if offer else 'Ek'} post draft kar doon? Reply YES.")
    return c.T(f"{c.sal}, {head}{when} — demand for {humanize(c.slug) or 'your category'} usually shifts around this. {act}",
               f"{c.sal}, {head}{when} — is waqt demand badalti hai. {act}"), "binary_yes_stop", f"{label}: external event tied to a ready action."


def fb_competitor(c):
    dist = c.pick("distance_km", "distance")
    name = c.pick("name", "competitor_name")
    desc = (f"{name} " if name else "a new listing ") + (f"opened {dist} km away" if dist else "opened nearby")
    return c.T(f"{c.sal}, {desc} on Google. Want to see how their listing compares with yours (rating, reviews, offers)? Reply YES.",
               f"{c.sal}, {desc} Google par. Unki listing aapse kaise compare hoti hai (rating, reviews, offers) dekhna chahenge? Reply YES."), \
        "binary_yes_stop", "Competitor trigger framed as curiosity, using only payload facts."


def fb_trend(c):
    q = c.pick("query")
    d = c.pick("delta_yoy", "delta_pct", "change")
    seg = c.pick("segment_age")
    t0 = (c.cat.get("trend_signals") or [{}])[0]
    q, d, seg = q or t0.get("query"), d if d is not None else t0.get("delta_yoy"), seg or t0.get("segment_age")
    fact = f"searches for '{q}' are {'+' if d and float(d) > 0 else ''}{pct(d)}% YoY" if q and d is not None else (_headline(c) or "a search trend is moving")
    return c.T(f"{c.sal}, {fact}{' (age ' + str(seg) + ')' if seg else ''}. Want me to draft a post/offer so your listing catches that demand? Reply YES.",
               f"{c.sal}, {fact}{' (age ' + str(seg) + ')' if seg else ''}. Is demand ke liye post/offer draft kar doon? Reply YES."), \
        "binary_yes_stop", "Category trend with YoY number, converted into an action."


def fb_regulation(c):
    head = _headline(c) or "a regulatory update"
    eff = c.pick("effective_date", "effective", "deadline")
    return c.T(f"{c.sal}, heads-up: {head}{' (effective ' + str(eff) + ')' if eff else ''}. Want a one-page checklist of what changes for your practice? Reply YES.",
               f"{c.sal}, zaroori update: {head}{' (effective ' + str(eff) + ')' if eff else ''}. Aapke liye kya badlega, uska 1-page checklist bhej doon? Reply YES."), \
        "binary_yes_stop", "Regulation change with date, offered as a checklist."


def fb_review_theme(c):
    th = humanize(c.pick("theme", "topic", default="a recurring point"))
    n = c.pick("count", "mentions", "n")
    return c.T(f"{c.sal}, {n if n else 'several'} recent reviews mention {th}. Want me to draft a reply template and a quick fix list? Reply YES.",
               f"{c.sal}, {n if n else 'kai'} recent reviews mein {th} ka zikr hai. Reply template aur quick fix list draft kar doon? Reply YES."), \
        "binary_yes_stop", "Review theme with count; offers a reply template."


def fb_curious(c):
    cat_q = {"dentists": "which treatment did patients ask about most this week?",
             "salons": "which service was booked most this week?",
             "restaurants": "which dish sold the most this week?",
             "gyms": "which class or plan got the most enquiries this week?",
             "pharmacies": "which category of products moved most this week?"}.get(c.slug, "what customers asked about most this week?")
    hq = cat_q.replace("this week", "is hafte")
    return c.T(f"{c.sal}, quick one — {cat_q} I'll turn your answer into a ready post/offer for your listing.",
               f"{c.sal}, ek quick sawaal — {hq} Aapke jawab se main ready post/offer bana dungi."), "open_ended", "Asking-the-merchant lever to start a two-way exchange."


def fb_renewal(c):
    days = g(c.m, "subscription", "days_remaining")
    plan = g(c.m, "subscription", "plan", default="")
    v, calls = g(c.m, "performance", "views"), g(c.m, "performance", "calls")
    res = c.T(f" In the last 30 days: {v:,} views, {calls} calls." if v and calls is not None else "",
              f" Pichle 30 din: {v:,} views, {calls} calls." if v and calls is not None else "")
    return c.T(f"{c.sal}, your {plan} plan has {days} days left.{res} Want me to send what renewing keeps running for you? Reply YES.",
               f"{c.sal}, aapke {plan} plan mein {days} din bache hain.{res} Renew karne par kya chalta rahega, bhej doon? Reply YES."), \
        "binary_yes_stop", "Subscription window with the merchant's own results."


def _slots(c):
    raw = c.p.get("slots") or c.p.get("available_slots") or c.m.get("available_slots") or []
    out = []
    for s in raw[:2]:
        out.append(clean(s.get("label") if isinstance(s, dict) else s))
    return [s for s in out if s]


def _months_since(c):
    last = parse_ts(g(c.cu, "relationship", "last_visit") or c.p.get("last_visit"))
    if not last:
        return None
    return max(0, round((c.now - last).days / 30))


def fb_customer(c, kind):
    name = clean(g(c.cu, "identity", "name", default="")) or "there"
    biz = c.biz or "our clinic"
    months = _months_since(c)
    svc = humanize(c.pick("service", "service_due", default=(g(c.cu, "relationship", "services_received", default=[""]) or [""])[-1] or "check-up"))
    offer = c.offer()
    slots = _slots(c)
    since = c.T(f"It's been {months} months since your last visit" if months else "It's time for your next visit",
                f"Aapki last visit ko {months} mahine ho gaye hain" if months else "Aapki next visit ka time ho gaya hai")
    if kind == "appointment_tomorrow":
        when = c.pick("datetime", "time", "slot", default="tomorrow")
        body = c.T(f"Hi {name}, {biz} here — a reminder for your {svc} appointment ({when}). Reply 1 to confirm or 2 to reschedule.",
                   f"Hi {name}, {biz} se — aapka {svc} appointment ({when}) hai. Confirm ke liye 1, reschedule ke liye 2 reply karein.")
        return body, "multi_choice_slot", "Appointment reminder with one-tap reply."
    if kind == "unplanned_slot_open":
        body = c.T(f"Hi {name}, {biz} here — a slot just opened{': ' + slots[0] if slots else ''}. Reply YES and we'll hold it for you.",
                   f"Hi {name}, {biz} se — ek slot khali hua hai{': ' + slots[0] if slots else ''}. YES reply karein, hum aapke liye rok lenge.")
        return body, "binary_yes_stop", "Open slot offered to a likely-to-book customer."
    price = c.T(f" {offer} is available." if offer else "", f" {offer} available hai." if offer else "")
    if len(slots) == 2:
        ask = c.T(f" We have 2 slots ready: {slots[0]} or {slots[1]}. Reply 1 for the first, 2 for the second, or tell us a time that works.",
                  f" Apke liye 2 slots ready hain: {slots[0]} ya {slots[1]}. 1 ya 2 reply karein, ya apna time bata dein.")
    else:
        ask = c.T(" Which day/time works for you? Just reply with a time.", " Kaunsa din/time suit karega? Bas time reply kar dein.")
    body = c.T(f"Hi {name}, {biz} here. {since} — your {svc} is due.{price}{ask}",
               f"Hi {name}, {biz} se. {since} — {svc} ka recall due hai.{price}{ask}")
    return body, "multi_choice_slot", "Customer recall: real months-since, real offer, honest slot request."


FALLBACKS = {
    "research_digest": fb_research_digest,
    "perf_spike": lambda c: fb_perf(c, True),
    "perf_dip": lambda c: fb_perf(c, False),
    "milestone_reached": fb_milestone,
    "dormant_with_vera": fb_dormant,
    "festival_upcoming": lambda c: fb_event(c, "A festival is coming up"),
    "weather_heatwave": lambda c: fb_event(c, "A heatwave is on"),
    "local_news_event": lambda c: fb_event(c, "A local event is affecting footfall"),
    "regulation_change": fb_regulation,
    "competitor_opened": fb_competitor,
    "category_trend_movement": fb_trend,
    "review_theme_emerged": fb_review_theme,
    "scheduled_recurring": fb_curious,
    "renewal_due": fb_renewal,
}
CUSTOMER_KINDS = {"recall_due", "customer_lapsed", "appointment_tomorrow", "unplanned_slot_open", "new_customer", "customer_new"}


def fallback_compose(category, merchant, trigger, customer, rs, now):
    kind = norm_kind(trigger.get("kind"))
    c = Ctx(category, merchant, trigger, customer, rs, now)
    if customer is not None or kind in CUSTOMER_KINDS or trigger.get("scope") == "customer":
        body, cta, why = fb_customer(c, kind)
        return {"body": body, "cta": cta, "rationale": why, "send_as": "merchant_on_behalf"}
    fn = FALLBACKS.get(kind)
    if fn:
        body, cta, why = fn(c)
    else:
        head = _headline(c)
        facts = [f"{humanize(k)}: {v}" for k, v in c.p.items() if isinstance(v, (str, int, float)) and k not in ("merchant_id", "customer_id")][:2]
        fact = head or "; ".join(facts) or "something new on your listing"
        body = c.T(f"{c.sal}, {fact}. Want me to draft a quick action for it? Reply YES.",
                   f"{c.sal}, {fact}. Iske liye ek quick action draft kar doon? Reply YES.")
        cta, why = "binary_yes_stop", f"Generic fallback on trigger '{kind}', anchored on payload."
    return {"body": clean(body), "cta": cta, "rationale": why, "send_as": "vera"}


# --------------------------------------------------------------------------- public API


def _finalize(out, trigger, merchant, customer, rs, source):
    kind = norm_kind(trigger.get("kind"))
    cust = customer is not None or trigger.get("scope") == "customer"
    cta = out.get("cta") or "open_ended"
    if cta not in ("open_ended", "binary_yes_stop", "multi_choice_slot", "none"):
        cta = "binary_yes_stop" if "yes" in str(cta).lower() else "open_ended"
    body = clean(out["body"]) if "\n" not in out["body"] else out["body"].strip()
    mid = merchant.get("merchant_id", "")
    name = rs["salutation"] if not cust else g(customer or {}, "identity", "name", default="")
    last = re.split(r"(?<=[.?!])\s+", clean(body))[-1][:80]
    first_fact = clean(body)[:80]
    return {
        "body": body,
        "cta": cta,
        "send_as": "merchant_on_behalf" if cust else "vera",
        "suppression_key": trigger.get("suppression_key") or f"{kind}:{mid}:{trigger.get('id', '')}",
        "rationale": clean(out.get("rationale") or f"{kind} message") + f" [{COMPOSER_VERSION}/{source}]",
        "template_name": f"{'merchant' if cust else 'vera'}_{kind}_v1",
        "template_params": [name, first_fact, last],
    }


def compose(category: dict, merchant: dict, trigger: dict, customer: dict = None,
            now: str = None, previous: list = None, deadline: float = None, use_llm: bool = True) -> dict:
    """Return {body, cta, send_as, suppression_key, rationale, template_name, template_params}."""
    category, merchant, trigger = category or {}, merchant or {}, trigger or {}
    previous = previous or []
    now = now or datetime.now(timezone.utc).isoformat()
    rs = resolve(category, merchant, trigger, customer, now)

    if use_llm and llm.available():
        prompt = build_user_prompt(category, merchant, trigger, customer, rs, previous, now)
        feedback = ""
        for attempt in range(2):
            if deadline and time.monotonic() > deadline - 4:
                break
            raw = llm.complete(SYSTEM_PROMPT, prompt + feedback, max_tokens=700,
                               timeout=min(18, max(4, (deadline - time.monotonic() - 1) if deadline else 18)))
            out = parse_json(raw)
            if not out:
                feedback = "\n\nYour last output was not valid JSON. Return ONLY the JSON object."
                continue
            probs = validate(out, category, merchant, trigger, customer, rs, previous)
            if not probs:
                return _finalize(out, trigger, merchant, customer, rs, "llm")
            feedback = "\n\nYour previous draft was rejected: " + "; ".join(probs) + ". Fix these and return ONLY the JSON."
    fb = fallback_compose(category, merchant, trigger, customer, rs, now)
    if fb["body"] in previous:
        fb["body"] += " (following up on my earlier note)"
    return _finalize(fb, trigger, merchant, customer, rs, "fallback")
