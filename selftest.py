"""End-to-end self-test (in-process, no network, no LLM key needed).
Mirrors the judge's lifecycle + the three Phase-4 replay scenarios."""
import json, pathlib, sys
from fastapi.testclient import TestClient
import bot

D = pathlib.Path(__file__).parent / "dataset"
if not D.exists():
    import make_sample_dataset  # writes a tiny synthetic dataset
cl = TestClient(bot.app)
ok = True
def check(name, cond, extra=""):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name, extra)

cats = [json.load(open(f)) for f in (D / "categories").glob("*.json")]
ms = json.load(open(D / "merchants_seed.json"))["merchants"]
cs = json.load(open(D / "customers_seed.json"))["customers"]
ts = json.load(open(D / "triggers_seed.json"))["triggers"]

# --- context idempotency / versioning
for c in cats: cl.post("/v1/context", json={"scope": "category", "context_id": c["slug"], "version": 1, "payload": c})
for m in ms: cl.post("/v1/context", json={"scope": "merchant", "context_id": m["merchant_id"], "version": 1, "payload": m})
for c in cs: cl.post("/v1/context", json={"scope": "customer", "context_id": c["customer_id"], "version": 1, "payload": c})
for t in ts: cl.post("/v1/context", json={"scope": "trigger", "context_id": t["id"], "version": 1, "payload": t})
r = cl.post("/v1/context", json={"scope": "merchant", "context_id": "m_001_drmeera", "version": 1, "payload": ms[0]})
check("same version is idempotent", r.status_code == 200)
r = cl.post("/v1/context", json={"scope": "merchant", "context_id": "m_001_drmeera", "version": 0, "payload": ms[0]})
check("stale version -> 409", r.status_code == 409 and r.json()["current_version"] == 1)
r = cl.post("/v1/context", json={"scope": "bogus", "context_id": "x", "version": 1, "payload": {}})
check("bad scope -> 400", r.status_code == 400)
h = cl.get("/v1/healthz").json(); check("healthz counts", h["contexts_loaded"] == {"category": 2, "merchant": 2, "customer": 1, "trigger": 6}, str(h["contexts_loaded"]))
check("metadata", "team_name" in cl.get("/v1/metadata").json())

# --- tick
r = cl.post("/v1/tick", json={"now": "2026-11-02T10:30:00Z", "available_triggers": [t["id"] for t in ts]}).json()
acts = r["actions"]
print("\n--- tick actions ---")
for a in acts: print(f"[{a['trigger_id']}] ({a['send_as']}, {a['cta']})\n   {a['body']}\n   why: {a['rationale']}\n")
ids = {a["trigger_id"] for a in acts}
check("expired trigger skipped", "trg_old" not in ids)
check("one merchant-scope action per merchant per tick", len([a for a in acts if a["merchant_id"] == "m_001_drmeera" and not a["customer_id"]]) == 1)
check("higher-urgency perf_dip chosen over research for Dr. Meera", "trg_dip" in ids and "trg_research" not in ids)
check("customer recall sent on behalf", any(a["send_as"] == "merchant_on_behalf" and a["customer_id"] == "c_001_priya" for a in acts))
r2 = cl.post("/v1/tick", json={"now": "2026-11-02T10:35:00Z", "available_triggers": [t["id"] for t in ts]}).json()
check("no re-send of already-sent triggers", not any(a["trigger_id"] in ids for a in r2["actions"]), f"{[a['trigger_id'] for a in r2['actions']]}")
for a in acts:
    check(f"required keys {a['trigger_id']}", all(k in a and a[k] not in (None, "") for k in ("conversation_id", "body", "cta", "send_as", "suppression_key", "rationale", "template_name")))

# --- replay 1: auto-reply hell (fresh conv id each turn, like judge_simulator)
mid = "m_002_studio11"; auto = "Thank you for contacting us! Our team will respond shortly."
seq = [cl.post("/v1/reply", json={"conversation_id": f"conv_auto_{i}", "merchant_id": mid, "from_role": "merchant", "message": auto, "turn_number": i + 1}).json()["action"] for i in range(1, 5)]
print("\nauto-reply actions:", seq); check("auto-reply: send once, then wait, then end", seq[0] == "send" and seq[1] == "wait" and "end" in seq[2:])

# --- replay 2: intent transition
r = cl.post("/v1/reply", json={"conversation_id": "conv_intent_1", "merchant_id": "m_001_drmeera", "from_role": "merchant", "message": "Ok lets do it. Whats next?", "turn_number": 2}).json()
print("\nintent:", r); b = r.get("body", "").lower()
check("intent -> action mode", r["action"] == "send" and not any(w in b for w in ["would you", "do you", "can you tell", "what if", "how about"]) and any(w in b for w in ["done", "sending", "draft", "confirm"]))
r = cl.post("/v1/reply", json={"conversation_id": "conv_join", "merchant_id": "m_002_studio11", "from_role": "merchant", "message": "Mujhe magicpin judrna hai.", "turn_number": 2}).json()
print("join:", r); check("join intent -> action, no qualifying", r["action"] == "send" and "?" not in r["body"])

# --- replay 3: hostile then off-topic
r = cl.post("/v1/reply", json={"conversation_id": "conv_hostile", "merchant_id": "m_001_drmeera", "from_role": "merchant", "message": "Stop messaging me. This is useless spam.", "turn_number": 2}).json()
check("opt-out -> end", r["action"] == "end", str(r))
r = cl.post("/v1/reply", json={"conversation_id": "conv_h2", "merchant_id": "m_002_studio11", "from_role": "merchant", "message": "you people are idiots", "turn_number": 2}).json()
print("abuse:", r); check("abuse -> calm send", r["action"] == "send")
r = cl.post("/v1/reply", json={"conversation_id": "conv_h2", "merchant_id": "m_002_studio11", "from_role": "merchant", "message": "can you also help me file my GST?", "turn_number": 3}).json()
print("offtopic:", r); check("off-topic -> polite decline + redirect", r["action"] == "send" and "GST" not in r["body"].upper().replace("GST", "") or "outside" in r.get("body", "").lower() or "scope" in r.get("body", "").lower())
# merchant blocked after opt-out => tick stays quiet for them
cl.post("/v1/context", json={"scope": "trigger", "context_id": "trg_new", "version": 1, "payload": {"id": "trg_new", "scope": "merchant", "kind": "perf_spike", "merchant_id": "m_001_drmeera", "payload": {"metric": "views", "delta_pct": 0.3}, "urgency": 5, "suppression_key": "new", "expires_at": "2026-12-31T00:00:00Z"}})
r = cl.post("/v1/tick", json={"now": "2026-11-02T11:00:00Z", "available_triggers": ["trg_new"]}).json()
check("opted-out merchant never re-contacted", r["actions"] == [])

# --- other replies
for msg, want in [("not interested", "end"), ("abhi busy hoon, kal baat karte hain", "wait"), ("What does it cost?", "send")]:
    r = cl.post("/v1/reply", json={"conversation_id": "conv_x_" + want, "merchant_id": "m_002_studio11", "from_role": "merchant", "message": msg, "turn_number": 2}).json()
    check(f"'{msg}' -> {want}", r["action"] == want, str(r.get("body") or r)[:90])
r = cl.post("/v1/reply", json={"conversation_id": "conv_m1_trg_recall_c_001_priya", "merchant_id": "m_001_drmeera", "customer_id": "c_001_priya", "from_role": "customer", "message": "1", "turn_number": 2}).json()
print("customer slot pick:", r); check("customer slot pick confirmed", r["action"] == "send" and "Wed 6 Nov" in r["body"])
print("\nALL PASS" if ok else "\nSOME FAILED"); sys.exit(0 if ok else 1)
