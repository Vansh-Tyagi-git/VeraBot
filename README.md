# Vera bot — magicpin AI Challenge submission

## Run
```bash
pip install -r requirements.txt
export LLM_PROVIDER=anthropic LLM_API_KEY=sk-...   # or openai | gemini | deepseek | groq | openrouter | ollama; optional LLM_MODEL
uvicorn bot:app --host 0.0.0.0 --port 8080
python selftest.py            # offline end-to-end check (no key needed)
python generate_submission.py dataset [test_pairs.json]   # -> submission.jsonl
```
No LLM key? The bot still answers every endpoint using a deterministic, trigger-aware template composer.

## Approach
`compose(category, merchant, trigger, customer)` = **resolve → generate → validate → fallback**.
1. **Resolve** – joins trigger payload ids to category digest items, derives salutation ("Dr. Meera"), language mode, active offers, CTR-vs-peer gap.
2. **Generate** – one temperature-0 LLM call with a per-trigger-kind playbook (research digest, perf dip/spike, recall, festival, competitor, …) and the 8 compulsion levers baked into the system prompt. Service+price offers only, one CTA last, no preamble.
3. **Validate** – every number/URL in the draft must exist in the supplied contexts (anti-hallucination, judge's −2 penalty), no taboo words, language match, no fluff openers, no duplicate of a prior message. One repair retry with the exact reasons.
4. **Fallback** – deterministic templates (EN + Hinglish) so a timeout/outage never yields a missed tick or malformed action.

**/v1/tick restraint**: skips expired / already-sent / suppressed triggers, opted-out merchants, customers lacking consent scope or not yet pushed; max one merchant-scope send per merchant per tick (highest urgency wins), 30-min cooldown on unanswered threads; composes in parallel with a 24 s budget and swaps in the fallback for any straggler.

**/v1/reply router** (`conversation_handlers.py`): opt-out → `end`; canned/repeated auto-reply (tracked per merchant across conversation ids) → one owner-directed nudge, then `wait 24h`, then `end`; abuse → calm de-escalation then end; "not interested" → graceful `end`; "later/kal" → `wait`; off-topic (GST etc.) → polite decline + back to topic; **commitment ("let's do it", "haan kar do", "judna hai") → action mode immediately, no qualifying questions**; customer slot picks → confirmation; questions → grounded LLM answer. Language is mirrored per turn.

## Trade-offs
- Prefers silence to a weak send; fabrication guard may occasionally force the (plainer) fallback.
- State is in-memory (as allowed); `/v1/teardown` wipes it.

## What would have helped most
Real slot availability and per-customer service history; the digest item's abstract text (to draft better patient-ed content); merchant reply-latency/engagement tags to time nudges.
