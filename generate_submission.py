"""Build submission.jsonl (30 lines) from the dataset.

Usage:
    python generate_submission.py [dataset_dir] [test_pairs.json]
test_pairs.json (if provided by magicpin): [{"test_id":"T01","merchant_id":"...","trigger_id":"...","customer_id":null}, ...]
Without it, the first 30 triggers in the dataset are used.
Works with both dataset layouts (per-file folders OR *_seed.json bundles).
"""
import glob, json, pathlib, sys
from bot import compose

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "dataset")

def load_dir(sub, key):
    out = {}
    for f in glob.glob(str(root / sub / "*.json")):
        d = json.load(open(f)); out[d.get(key) or pathlib.Path(f).stem] = d
    return out

def load_bundle(name, container, key):
    f = root / name
    if not f.exists(): return {}
    d = json.load(open(f)); return {x[key]: x for x in d.get(container, [])}

cats = load_dir("categories", "slug")
merchants = load_dir("merchants", "merchant_id") or load_bundle("merchants_seed.json", "merchants", "merchant_id")
customers = load_dir("customers", "customer_id") or load_bundle("customers_seed.json", "customers", "customer_id")
triggers = load_dir("triggers", "id") or load_bundle("triggers_seed.json", "triggers", "id")

if len(sys.argv) > 2:
    pairs = json.load(open(sys.argv[2]))
else:
    pairs = [{"test_id": f"T{i+1:02d}", "trigger_id": t, "merchant_id": None, "customer_id": None}
             for i, t in enumerate(list(triggers)[:30])]

with open("submission.jsonl", "w") as out:
    for p in pairs:
        trg = triggers[p["trigger_id"]]
        mid = p.get("merchant_id") or trg.get("merchant_id") or trg.get("payload", {}).get("merchant_id")
        cid = p.get("customer_id") or trg.get("customer_id") or trg.get("payload", {}).get("customer_id")
        m = merchants[mid]; res = compose(cats[m["category_slug"]], m, trg, customers.get(cid) if cid else None)
        out.write(json.dumps({"test_id": p["test_id"], **res}, ensure_ascii=False) + "\n")
print(f"wrote submission.jsonl ({len(pairs)} lines)")
