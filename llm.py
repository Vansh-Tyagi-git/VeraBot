"""Thin, dependency-free LLM client (stdlib only).

Configure with env vars:
    LLM_PROVIDER   anthropic | openai | gemini | deepseek | groq | openrouter | ollama
    LLM_API_KEY    key for that provider (or the provider-specific var, e.g. ANTHROPIC_API_KEY)
    LLM_MODEL      optional model override

If nothing is configured, `available()` is False and the bot runs entirely on its
deterministic fallback composer — so the service never breaks because of an LLM outage.
Temperature is 0 everywhere (the brief asks for determinism).
"""
import json
import os
import threading
import time
from urllib import request as urlrequest

KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "groq": "GROQ_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}
DEFAULT_MODEL = {
    "anthropic": "claude-sonnet-4-6",
    "openai": "gpt-4o",
    "gemini": "gemini-2.0-flash",
    "deepseek": "deepseek-chat",
    "groq": "llama-3.3-70b-versatile",
    "openrouter": "anthropic/claude-sonnet-4.5",
    "ollama": "llama3.1",
}
OPENAI_COMPAT = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "deepseek": "https://api.deepseek.com/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
}

_breaker = {"fails": 0, "open_until": 0.0}
_lock = threading.Lock()


def _resolve():
    """Return (provider, api_key) or (None, None)."""
    provider = os.getenv("LLM_PROVIDER", "").strip().lower()
    generic = os.getenv("LLM_API_KEY", "").strip()
    if provider == "ollama":
        return "ollama", ""
    if provider:
        return provider, generic or os.getenv(KEY_ENV.get(provider, ""), "").strip()
    if generic:  # key but no provider: guess from key shape
        return ("anthropic" if generic.startswith("sk-ant") else "openai"), generic
    for name, env in KEY_ENV.items():
        if os.getenv(env, "").strip():
            return name, os.getenv(env).strip()
    return None, None


def provider_name():
    p, k = _resolve()
    if not p or (p != "ollama" and not k):
        return None
    return p


def model_name():
    p = provider_name()
    return (os.getenv("LLM_MODEL") or DEFAULT_MODEL.get(p, "")) if p else None


def available() -> bool:
    if provider_name() is None:
        return False
    with _lock:
        return time.time() >= _breaker["open_until"]


def _post(url, headers, body, timeout):
    req = urlrequest.Request(url, data=json.dumps(body).encode("utf-8"),
                             headers={"Content-Type": "application/json", **headers})
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def complete(system: str, user: str, max_tokens: int = 700, timeout: float = 18.0):
    """Return model text, or None on any failure (callers must have a fallback)."""
    if not available():
        return None
    provider, key = _resolve()
    model = model_name()
    try:
        if provider == "anthropic":
            data = _post("https://api.anthropic.com/v1/messages",
                         {"x-api-key": key, "anthropic-version": "2023-06-01"},
                         {"model": model, "max_tokens": max_tokens, "temperature": 0,
                          "system": system, "messages": [{"role": "user", "content": user}]}, timeout)
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        elif provider in OPENAI_COMPAT:
            data = _post(OPENAI_COMPAT[provider], {"Authorization": f"Bearer {key}"},
                         {"model": model, "temperature": 0, "max_tokens": max_tokens,
                          "messages": [{"role": "system", "content": system},
                                       {"role": "user", "content": user}]}, timeout)
            text = data["choices"][0]["message"]["content"]
        elif provider == "gemini":
            data = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
                         {}, {"systemInstruction": {"parts": [{"text": system}]},
                              "contents": [{"parts": [{"text": user}]}],
                              "generationConfig": {"temperature": 0, "maxOutputTokens": max_tokens}}, timeout)
            text = data["candidates"][0]["content"]["parts"][0]["text"]
        elif provider == "ollama":
            base = os.getenv("OLLAMA_URL", "http://localhost:11434")
            data = _post(f"{base}/api/generate", {},
                         {"model": model, "prompt": f"{system}\n\n{user}", "stream": False,
                          "options": {"temperature": 0}}, timeout)
            text = data["response"]
        else:
            return None
        with _lock:
            _breaker["fails"] = 0
        return text
    except Exception as exc:  # network, HTTP, parse — all handled by fallback
        with _lock:
            _breaker["fails"] += 1
            if _breaker["fails"] >= 3:  # stop hammering a dead provider for 45s
                _breaker["open_until"] = time.time() + 45
                _breaker["fails"] = 0
        print(f"[llm] {provider} call failed: {exc}")
        return None
