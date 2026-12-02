"""Where `modelfit translate` sends its text: a local OpenAI-compatible server (the
default: llama-server or Ollama, nothing leaves the PC) or an online service with a
free key (Google Gemini, OpenRouter).

The key is read from an environment variable and only ever sent to its own service.
Model names change often online, so unless --model is given the model is chosen
from the service's current list each run.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

PROVIDERS = {
    "gemini": {
        "name": "Google Gemini",
        "base": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "env": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "signup": "https://aistudio.google.com/apikey",
        "fallback_model": "gemini-flash-latest",
    },
    "openrouter": {
        "name": "OpenRouter",
        "base": "https://openrouter.ai/api/v1/",
        "env": ("OPENROUTER_API_KEY",),
        "signup": "https://openrouter.ai/keys",
        "fallback_model": "openrouter/free",
    },
}
# free OpenRouter models, best for translation first (by family; the list changes)
OPENROUTER_FAMILIES = ("deepseek", "qwen", "gemini", "gemma", "llama", "mistral", "gpt-oss")
RETRIES = 6                 # rate limits (HTTP 429) and busy servers are common on free tiers
USER_AGENT = "modelfit"


class ProviderError(Exception):
    pass


class Backend:
    """One chat endpoint: base URL, key, model, and whether it is the local server."""

    def __init__(self, base, key=None, model=None, provider="local"):
        self.base = base if base.endswith("/") else base + "/"
        self.key = key
        self.model = model
        self.provider = provider

    @property
    def local(self):
        return self.provider == "local"

    @property
    def label(self):
        if self.local:
            return f"local server {self.base}"
        return f"{PROVIDERS[self.provider]['name']} ({self.model})"

    def headers(self):
        h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if self.key:
            h["Authorization"] = f"Bearer {self.key}"
        return h

    def request(self, path, body=None, timeout=1800, retries=RETRIES, sleep=time.sleep):
        """GET (body None) or POST JSON; waits and retries on 429 / 5xx."""
        data = None if body is None else json.dumps(body).encode()
        for attempt in range(retries + 1):
            req = urllib.request.Request(self.base + path, data=data, headers=self.headers())
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                detail = _error_text(e)
                if e.code in (401, 403):
                    raise ProviderError(f"{self.label} refused the key (HTTP {e.code}): {detail}")
                if (e.code == 429 or e.code >= 500) and attempt < retries:
                    wait = _retry_after(e) or min(60, 5 * 2 ** attempt)
                    print(f"  {self.label}: {'rate limit' if e.code == 429 else 'busy'} "
                          f"(HTTP {e.code}), waiting {wait:.0f} s ...", file=sys.stderr, flush=True)
                    sleep(wait)
                    continue
                if e.code == 429:
                    raise ProviderError(f"{self.label}: rate limit still reached after "
                                        f"{retries} retries (daily free quota used up?): {detail}")
                raise ProviderError(f"{self.label}: HTTP {e.code}: {detail}")
        raise ProviderError(f"{self.label}: no answer")   # not reached

    def chat(self, messages, max_tokens=8192, think=False):
        body = {"messages": messages, "temperature": 0.2, "max_tokens": max_tokens}
        if self.local:
            # hybrid local models (Qwen3.x, ...) think by default: translation does not
            # need it. Online services reject parameters they do not know.
            body["chat_template_kwargs"] = {"enable_thinking": think}
        if self.model:
            body["model"] = self.model
        out = self.request("chat/completions", body)
        try:
            msg = out["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise ProviderError(f"{self.label}: unexpected answer: {str(out)[:300]}")
        text = msg.get("content") or ""
        return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def _error_text(e):
    try:
        body = e.read().decode(errors="replace")
    except Exception:
        return str(e)
    finally:
        e.close()
    try:
        err = json.loads(body)
        err = err[0] if isinstance(err, list) else err
        return str(err.get("error", {}).get("message") or err)[:300]
    except (ValueError, AttributeError):
        return body[:300]


def _retry_after(e):
    try:
        return min(120.0, float(e.headers.get("Retry-After")))
    except (TypeError, ValueError):
        return None


def api_key(provider, environ=os.environ):
    for var in PROVIDERS[provider]["env"]:
        if environ.get(var):
            return environ[var]
    return None


def pick_gemini_model(ids):
    """Newest stable Flash model (fast, generous free tier); not lite/image/audio/tts."""
    good = []
    for i in ids:
        name = i.split("/")[-1]
        if "flash" not in name or re.search(r"lite|image|audio|tts|live|embed|thinking|exp", name):
            continue
        version = tuple(int(x) for x in re.findall(r"\d+", name)[:2]) or (0,)
        good.append(("preview" not in name, version, "latest" in name, name))
    return max(good)[-1] if good else None


def pick_openrouter_model(models):
    """A free (':free') text model with a large context, from the best family."""
    free = [m for m in models if str(m.get("id", "")).endswith(":free")
            and "text" in (m.get("architecture", {}).get("output_modalities") or ["text"])
            and (m.get("context_length") or 0) >= 16000]

    def rank(m):
        mid = m["id"].lower()
        fam = next((i for i, f in enumerate(OPENROUTER_FAMILIES) if f in mid),
                   len(OPENROUTER_FAMILIES))
        size = max([float(x) for x in re.findall(r"(\d+(?:\.\d+)?)b(?![a-z])", mid)] or [0])
        return (fam, -size, -(m.get("context_length") or 0))
    return min(free, key=rank)["id"] if free else None


def make_backend(provider, server=None, model=None, environ=os.environ):
    """Backend for --provider; online ones need their key in the environment."""
    if provider == "local":
        return Backend(server.rstrip("/") + "/v1/", model=model)
    info = PROVIDERS[provider]
    key = api_key(provider, environ)
    if not key:
        raise ProviderError(
            f"{info['name']} needs a free API key. Get one at {info['signup']}, then:\n"
            f"  export {info['env'][0]}=<your key>      (add it to ~/.bashrc to keep it)")
    b = Backend(info["base"], key=key, model=model, provider=provider)
    if not model:
        try:
            listing = b.request("models", timeout=30, retries=2)
            data = listing.get("data", []) if isinstance(listing, dict) else []
            if provider == "gemini":
                b.model = pick_gemini_model([m.get("id", "") for m in data])
            else:
                b.model = pick_openrouter_model(data)
        except (ProviderError, urllib.error.URLError, OSError, ValueError):
            pass
        b.model = b.model or info["fallback_model"]
    return b


def local_ok(server):
    try:
        urllib.request.urlopen(server.rstrip("/") + "/v1/models", timeout=5).read()
        return True
    except (urllib.error.URLError, OSError):
        return False
