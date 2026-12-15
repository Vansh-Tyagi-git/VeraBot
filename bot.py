"""magicpin AI Challenge — Vera bot (HTTP server).

Run:  uvicorn bot:app --host 0.0.0.0 --port 8080
Env:  LLM_PROVIDER / LLM_API_KEY / LLM_MODEL  (see llm.py). Works without an LLM via deterministic fallback.

Endpoints: POST /v1/context · POST /v1/tick · POST /v1/reply · GET /v1/healthz · GET /v1/metadata · POST /v1/teardown
Also exports `compose(category, merchant, trigger, customer)` for the offline submission.jsonl path.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import composer as C
import conversation_handlers as H
import llm

START = time.time()
app = FastAPI(title="Vera bot")
LOCK = threading.RLock()
POOL = ThreadPoolExecutor(max_workers=8)

SCOPES = ("category", "merchant", "customer", "trigger")
CONTEXTS: dict = {}          # (scope, id) -> {"version": int, "payload": dict}
CONVERSATIONS: dict = {}     # conversation_id -> state dict
MERCHANT_STATS: dict = {}    # merchant_id -> shared counters across conversations
SENT_SUPPRESSION: set = set()
SENT_TRIGGERS: set = set()
LAST_SENT: dict = {}         # merchant_id -> (sim_time, conversation_id) for cooldown
TICK_BUDGET_S = 24.0

CUSTOMER_CONSENT_FOR = {
    "recall_due": "recall_reminders", "customer_lapsed": "recall_reminders",
    "appointment_tomorrow": "appointment_reminders", "unplanned_slot_open": "recall_reminders",
}


def ctx(scope, cid):
    with LOCK:
        e = CONTEXTS.get((scope, cid))
        return e["payload"] if e else None


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ public compose()


def compose(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None) -> dict:
    """Challenge-brief entry point (§7.1): returns body, cta, send_as, suppression_key, rationale."""
    out = C.compose(category, merchant, trigger, customer)
    return {k: out[k] for k in ("body", "cta", "send_as", "suppression_key", "rationale")}


# ------------------------------------------------------------------ /v1/context


class CtxBody(BaseModel):
    scope: str
    context_id: str
    version: int
    payload: dict[str, Any]
    delivered_at: Optional[str] = None


@app.post("/v1/context")
def push_context(body: CtxBody):
    if body.scope not in SCOPES:
        return JSONResponse(status_code=400, content={"accepted": False, "reason": "invalid_scope",
                                                       "details": f"scope must be one of {SCOPES}"})
    key = (body.scope, body.context_id)
    with LOCK:
        cur = CONTEXTS.get(key)
        if cur and cur["version"] > body.version:
            return JSONResponse(status_code=409, content={"accepted": False, "reason": "stale_version",
                                                           "current_version": cur["version"]})
        if not (cur and cur["version"] == body.version):  # same version = idempotent no-op
            CONTEXTS[key] = {"version": body.version, "payload": body.payload}
    return {"accepted": True, "ack_id": f"ack_{body.context_id}_v{body.version}", "stored_at": now_iso()}


# ------------------------------------------------------------------ /v1/tick


class TickBody(BaseModel):
    now: Optional[str] = None
    available_triggers: list[str] = []


def _trigger_parts(trg):
    p = trg.get("payload") or {}
    mid = trg.get("merchant_id") or p.get("merchant_id")
    cid = trg.get("customer_id") or p.get("customer_id")
    return mid, cid


def _candidate(trg_id, now_dt):
    """Return a dict describing a sendable trigger, or None (restraint)."""
    trg = ctx("trigger", trg_id)
    if not trg:
        return None
    if trg_id in SENT_TRIGGERS:
        return None
    sk = trg.get("suppression_key")
    if sk and sk in SENT_SUPPRESSION:
        return None
    exp = C.parse_ts(trg.get("expires_at"))
    if exp and now_dt and exp < now_dt:
        return None
    mid, cid = _trigger_parts(trg)
    merchant = ctx("merchant", mid) if mid else None
    if not merchant:
        return None
    category = ctx("category", merchant.get("category_slug"))
    if not category:
        return None
    ms = MERCHANT_STATS.get(mid, {})
    if ms.get("blocked") or ms.get("blocked_until", 0) > time.time():
        return None
    customer = None
    kind = C.norm_kind(trg.get("kind"))
    if trg.get("scope") == "customer" or cid:
        customer = ctx("customer", cid) if cid else None
        if not customer:
            return None  # customer context not delivered yet; stay quiet, trigger may come again
        scopes = (customer.get("consent") or {}).get("scope")
        need = CUSTOMER_CONSENT_FOR.get(kind)
        if scopes is not None and need and need not in scopes:
            return None  # no consent for this kind of outreach
    return {"trg": trg, "id": trg_id, "mid": mid, "cid": cid, "merchant": merchant, "category": category,
            "customer": customer, "urgency": int(trg.get("urgency") or 1), "kind": kind}


@app.post("/v1/tick")
def tick(body: TickBody):
    t0 = time.monotonic()
    deadline = t0 + TICK_BUDGET_S
    now_dt = C.parse_ts(body.now) or datetime.now(timezone.utc)
    cands = []
    for tid in body.available_triggers or []:
        c = _candidate(tid, now_dt)
        if c:
            cands.append(c)
    cands.sort(key=lambda c: (-c["urgency"], c["id"]))

    # one merchant-scope action per merchant per tick; one customer-scope per customer; cooldown for unanswered
    chosen, seen_m, seen_c = [], set(), set()
    for c in cands:
        if c["cid"]:
            if c["cid"] in seen_c:
                continue
            seen_c.add(c["cid"])
        else:
            if c["mid"] in seen_m:
                continue
            last = LAST_SENT.get(c["mid"])
            if last and not last["replied"] and c["urgency"] < 4 and (now_dt - last["at"]).total_seconds() < 1800:
                continue
            seen_m.add(c["mid"])
        chosen.append(c)
        if len(chosen) >= 20:
            break

    def work(c):
        prev = [t["body"] for cv in CONVERSATIONS.values() if cv["merchant_id"] == c["mid"] for t in cv["turns"] if t["from"] == "vera"]
        return C.compose(c["category"], c["merchant"], c["trg"], c["customer"], now=body.now, previous=prev, deadline=deadline)

    futures = {POOL.submit(work, c): c for c in chosen}
    wait(list(futures), timeout=max(1, deadline - time.monotonic() - 2))
    actions = []
    for fut, c in futures.items():
        try:
            out = fut.result(timeout=0) if fut.done() else None
        except Exception as exc:
            print(f"[tick] compose error {c['id']}: {exc}")
            out = None
        if out is None:  # slow/failed -> instant deterministic message, never miss the tick
            rs = C.resolve(c["category"], c["merchant"], c["trg"], c["customer"], body.now)
            out = C._finalize(C.fallback_compose(c["category"], c["merchant"], c["trg"], c["customer"], rs, body.now),
                              c["trg"], c["merchant"], c["customer"], rs, "fallback-deadline")
        conv_id = f"conv_{c['mid']}_{c['id']}" + (f"_{c['cid']}" if c["cid"] else "")
        with LOCK:
            if conv_id in CONVERSATIONS:
                continue
            CONVERSATIONS[conv_id] = {
                "conversation_id": conv_id, "merchant_id": c["mid"], "customer_id": c["cid"], "trigger_id": c["id"],
                "kind": c["kind"], "category": c["category"], "merchant": c["merchant"], "trigger": c["trg"],
                "customer": c["customer"], "turns": [{"from": "vera", "body": out["body"]}],
                "bot_bodies": [out["body"]], "mstats": MERCHANT_STATS.setdefault(c["mid"], {"auto_count": 0, "history": []}),
            }
            SENT_TRIGGERS.add(c["id"])
            if out["suppression_key"]:
                SENT_SUPPRESSION.add(out["suppression_key"])
            if not c["cid"]:
                LAST_SENT[c["mid"]] = {"at": now_dt, "replied": False, "conv": conv_id}
        actions.append({
            "conversation_id": conv_id, "merchant_id": c["mid"], "customer_id": c["cid"], "send_as": out["send_as"],
            "trigger_id": c["id"], "template_name": out["template_name"], "template_params": out["template_params"],
            "body": out["body"], "cta": out["cta"], "suppression_key": out["suppression_key"], "rationale": out["rationale"],
        })
    return {"actions": actions}


# ------------------------------------------------------------------ /v1/reply


class ReplyBody(BaseModel):
    conversation_id: str
    merchant_id: Optional[str] = None
    customer_id: Optional[str] = None
    from_role: str = "merchant"
    message: str = ""
    received_at: Optional[str] = None
    turn_number: int = 2


def _state_for(b: ReplyBody):
    """Find (or reconstruct) conversation state. Judge may use ids we never created."""
    with LOCK:
        st = CONVERSATIONS.get(b.conversation_id)
        if st:  # refresh with any context pushed since the conversation began (Phase-3 injections)
            m = ctx("merchant", st["merchant_id"]) if st.get("merchant_id") else None
            if m:
                st["merchant"] = m
                st["category"] = ctx("category", m.get("category_slug")) or st["category"]
            if st.get("customer_id") and ctx("customer", st["customer_id"]):
                st["customer"] = ctx("customer", st["customer_id"])
            return st
        mid = b.merchant_id
        # reuse the merchant's most recent conversation context if the id is unknown
        sib = [s for s in CONVERSATIONS.values() if s["merchant_id"] == mid and s.get("customer_id") == b.customer_id]
        merchant = ctx("merchant", mid) if mid else None
        category = ctx("category", (merchant or {}).get("category_slug")) if merchant else None
        st = {
            "conversation_id": b.conversation_id, "merchant_id": mid, "customer_id": b.customer_id,
            "kind": sib[-1]["kind"] if sib else None, "category": category, "merchant": merchant,
            "trigger": sib[-1]["trigger"] if sib else {}, "customer": ctx("customer", b.customer_id) if b.customer_id else None,
            "turns": [], "bot_bodies": [], "mstats": MERCHANT_STATS.setdefault(mid or "?", {"auto_count": 0, "history": []}),
        }
        CONVERSATIONS[b.conversation_id] = st
        return st


@app.post("/v1/reply")
def reply(b: ReplyBody):
    t0 = time.monotonic()
    st = _state_for(b)
    with LOCK:
        if b.merchant_id in LAST_SENT:
            LAST_SENT[b.merchant_id]["replied"] = True
    try:  # no global lock here: the LLM call can take seconds
        res = H.respond(st, b.message, from_role=b.from_role, turn_number=b.turn_number, deadline=t0 + 26)
    except Exception as exc:  # never 500 on the judge
        print(f"[reply] error: {exc}")
        res = {"action": "send", "body": "Got it — give me a moment and I'll come back with the details.",
               "cta": "open_ended", "rationale": "Handler error; safe holding reply."}
    if res.get("action") == "send":
        st["turns"].append({"from": "vera", "body": res["body"]})
    if res.get("action") == "end":
        st["ended"] = True
    res.setdefault("rationale", "")
    return res


# ------------------------------------------------------------------ meta endpoints


@app.get("/v1/healthz")
def healthz():
    counts = {s: 0 for s in SCOPES}
    with LOCK:
        for (scope, _), _v in CONTEXTS.items():
            counts[scope] = counts.get(scope, 0) + 1
    return {"status": "ok", "uptime_seconds": int(time.time() - START), "contexts_loaded": counts}


@app.get("/v1/metadata")
def metadata():
    return {
        "team_name": "Team Vera-Plus",
        "team_members": ["Your Name"],
        "model": llm.model_name() or "deterministic-fallback",
        "approach": "trigger-routed 4-context composer: resolve -> LLM(temp 0) -> grounding validator -> template fallback; "
                    "stateful reply router with auto-reply/intent/opt-out handling",
        "contact_email": "you@example.com",
        "version": C.COMPOSER_VERSION,
        "submitted_at": now_iso(),
    }


@app.post("/v1/teardown")
def teardown():
    with LOCK:
        for d in (CONTEXTS, CONVERSATIONS, MERCHANT_STATS, LAST_SENT):
            d.clear()
        SENT_SUPPRESSION.clear()
        SENT_TRIGGERS.clear()
    return {"status": "wiped"}
