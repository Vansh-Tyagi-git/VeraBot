"""Exercise the LLM path with a scripted fake model: validator rejects fabrication/taboo, retries, then falls back."""
import json, pathlib
import llm, composer as C
D = pathlib.Path(__file__).parent / "dataset"
cat = json.load(open(D/"categories/dentists.json")); m = json.load(open(D/"merchants_seed.json"))["merchants"][0]
trg = json.load(open(D/"triggers_seed.json"))["triggers"][0]
llm.available = lambda: True
def run(replies):
    it = iter(replies); calls = []
    llm.complete = lambda s, u, **k: (calls.append(u), next(it))[1]
    out = C.compose(cat, m, trg, None); return out, calls
good = {"body": "Dr. Meera, JIDA Oct 2026 (p.14) reports a 2,100-patient trial: 3-month fluoride recall cut caries recurrence 38% vs 6-month. Relevant to your high-risk adults — want me to draft a patient-ed WhatsApp?", "cta": "open_ended", "rationale": "digest anchor"}
bad_num = dict(good, body="Dr. Meera, a 9,400-patient JIDA trial shows 55% fewer caries. Want me to draft a note?")
bad_taboo = dict(good, body="Dr. Meera, fluoride recall can cure caries per JIDA Oct 2026 p.14. Want me to draft a note?")
out, calls = run([json.dumps(good)]); print("1 good ->", out["rationale"][-22:]); assert out["rationale"].endswith("[composer_v1/llm]")
out, calls = run([json.dumps(bad_num), json.dumps(good)]); print("2 fabricated then good -> retries:", len(calls)); assert len(calls)==2 and "llm]" in out["rationale"] and "not found in provided context" in calls[1]
out, calls = run([json.dumps(bad_taboo), json.dumps(bad_taboo)]); print("3 taboo twice -> fallback:", out["rationale"][-26:]); assert "fallback" in out["rationale"] and "cure" not in out["body"]
out, calls = run(["not json at all", "```json\n"+json.dumps(good)+"\n```"]); print("4 garbage then fenced json ok"); assert "llm]" in out["rationale"]
print("fallback research body:\n ", C.compose(cat, m, trg, None, use_llm=False)["body"])
print("LLM-path tests OK")
