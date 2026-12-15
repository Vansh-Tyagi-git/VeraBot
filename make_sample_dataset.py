"""Writes a tiny synthetic dataset (same layout the judge_simulator expects) for local testing.
Replace with the real dataset/ you receive from magicpin."""
import json, pathlib
D = pathlib.Path(__file__).parent / "dataset"
(D / "categories").mkdir(parents=True, exist_ok=True)

dentists = {"slug": "dentists",
  "voice": {"tone": "peer_clinical", "vocab_allowed": ["fluoride varnish", "caries"], "vocab_taboo": ["cure", "guaranteed", "100% safe"]},
  "offer_catalog": [{"title": "Dental Cleaning @ ₹299", "value": "299"}, {"title": "Teeth Whitening @ ₹1,499", "value": "1499"}],
  "peer_stats": {"avg_rating": 4.4, "avg_reviews": 62, "avg_ctr": 0.030, "scope": "delhi_solo_practices"},
  "digest": [{"id": "d_2026W17_jida_fluoride", "kind": "research", "title": "3-mo fluoride recall cuts caries recurrence 38% better than 6-mo",
              "source": "JIDA Oct 2026, p.14", "trial_n": 2100, "patient_segment": "high_risk_adults", "summary": "..."}],
  "seasonal_beats": [{"month_range": "Nov-Feb", "note": "exam-stress bruxism spike"}],
  "trend_signals": [{"query": "clear aligners delhi", "delta_yoy": 0.62, "segment_age": "28-45"}],
  "patient_content_library": [{"id": "pc_001", "title": "3 things your teeth tell you about your heart"}]}
salons = {"slug": "salons", "voice": {"tone": "warm_practical", "vocab_taboo": ["guaranteed results"]},
  "offer_catalog": [{"title": "Haircut @ ₹99"}], "peer_stats": {"avg_rating": 4.5, "avg_reviews": 120, "avg_ctr": 0.035},
  "digest": [], "seasonal_beats": [{"month_range": "Oct-Nov", "note": "wedding season"}], "trend_signals": []}
json.dump(dentists, open(D / "categories/dentists.json", "w"), ensure_ascii=False, indent=1)
json.dump(salons, open(D / "categories/salons.json", "w"), ensure_ascii=False, indent=1)

merchants = [
 {"merchant_id": "m_001_drmeera", "category_slug": "dentists",
  "identity": {"name": "Dr. Meera's Dental Clinic", "owner_first_name": "Meera", "city": "Delhi", "locality": "Lajpat Nagar", "verified": True, "languages": ["en", "hi"]},
  "subscription": {"status": "active", "plan": "Pro", "days_remaining": 82},
  "performance": {"window_days": 30, "views": 2410, "calls": 18, "directions": 45, "ctr": 0.021, "delta_7d": {"views_pct": 0.18, "calls_pct": -0.05}},
  "offers": [{"id": "o1", "title": "Dental Cleaning @ ₹299", "status": "active"}, {"id": "o2", "title": "Deep Cleaning @ ₹499", "status": "expired"}],
  "conversation_history": [], "customer_aggregate": {"total_unique_ytd": 540, "lapsed_180d_plus": 78, "retention_6mo_pct": 0.38},
  "signals": ["stale_posts:22d", "ctr_below_peer_median", "high_risk_adult_cohort"]},
 {"merchant_id": "m_002_studio11", "category_slug": "salons",
  "identity": {"name": "Studio11 Family Salon", "owner_first_name": "Priya", "city": "Hyderabad", "locality": "Banjara Hills", "verified": True, "languages": ["en", "hi"]},
  "subscription": {"status": "active", "plan": "Basic", "days_remaining": 9},
  "performance": {"window_days": 30, "views": 5120, "calls": 61, "directions": 88, "ctr": 0.041, "delta_7d": {"views_pct": 0.28, "calls_pct": 0.10}},
  "offers": [{"id": "o3", "title": "Haircut @ ₹99", "status": "active"}], "conversation_history": [],
  "customer_aggregate": {"total_unique_ytd": 900, "lapsed_180d_plus": 140, "retention_6mo_pct": 0.44}, "signals": ["dormant:16d"]},
]
customers = [{"customer_id": "c_001_priya", "merchant_id": "m_001_drmeera",
  "identity": {"name": "Priya", "language_pref": "hi-en mix"},
  "relationship": {"first_visit": "2025-11-04", "last_visit": "2026-05-12", "visits_total": 4, "services_received": ["cleaning", "cleaning", "whitening", "cleaning"]},
  "state": "lapsed_soft", "preferences": {"preferred_slots": "weekday_evening"},
  "consent": {"opted_in_at": "2025-11-04", "scope": ["recall_reminders", "appointment_reminders"]}}]
triggers = [
 {"id": "trg_research", "scope": "merchant", "kind": "research_digest", "source": "external", "merchant_id": "m_001_drmeera",
  "payload": {"category": "dentists", "top_item_id": "d_2026W17_jida_fluoride"}, "urgency": 2, "suppression_key": "research:dentists:2026-W17", "expires_at": "2026-12-31T00:00:00Z"},
 {"id": "trg_recall", "scope": "customer", "kind": "recall_due", "source": "internal", "merchant_id": "m_001_drmeera", "customer_id": "c_001_priya",
  "payload": {"service_due": "cleaning", "last_visit": "2026-05-12", "slots": ["Wed 6 Nov, 6pm", "Thu 7 Nov, 5pm"]}, "urgency": 3, "suppression_key": "recall:c_001_priya:2026-11", "expires_at": "2026-12-31T00:00:00Z"},
 {"id": "trg_spike", "scope": "merchant", "kind": "perf_spike", "source": "internal", "merchant_id": "m_002_studio11",
  "payload": {"metric": "views", "delta_pct": 0.28, "window": "yesterday vs avg"}, "urgency": 3, "suppression_key": "spike:m2", "expires_at": "2026-12-31T00:00:00Z"},
 {"id": "trg_dip", "scope": "merchant", "kind": "perf_dip", "source": "internal", "merchant_id": "m_001_drmeera",
  "payload": {"metric": "calls", "delta_pct": -0.40, "window": "week-over-week"}, "urgency": 4, "suppression_key": "dip:m1", "expires_at": "2026-12-31T00:00:00Z"},
 {"id": "trg_diwali", "scope": "merchant", "kind": "festival_upcoming", "source": "external", "merchant_id": "m_002_studio11",
  "payload": {"festival": "Diwali", "days_until": 4}, "urgency": 3, "suppression_key": "fest:diwali", "expires_at": "2026-12-31T00:00:00Z"},
 {"id": "trg_old", "scope": "merchant", "kind": "weather_heatwave", "source": "external", "merchant_id": "m_002_studio11",
  "payload": {"temp_c": 42, "city": "Hyderabad"}, "urgency": 2, "suppression_key": "heat:1", "expires_at": "2020-01-01T00:00:00Z"},
]
json.dump({"merchants": merchants}, open(D / "merchants_seed.json", "w"), ensure_ascii=False, indent=1)
json.dump({"customers": customers}, open(D / "customers_seed.json", "w"), ensure_ascii=False, indent=1)
json.dump({"triggers": triggers}, open(D / "triggers_seed.json", "w"), ensure_ascii=False, indent=1)
print("sample dataset written to", D)
