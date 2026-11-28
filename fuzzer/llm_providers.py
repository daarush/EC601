"""LLM provider layer: Anthropic, OpenAI and a local llama.cpp server behind ONE callable interface.

Every client is a callable ``client(system, user, schema) -> (items, usage)`` where ``items`` is the list of
proposed payload objects and ``usage`` is ``{"input_tokens": int, "output_tokens": int}`` (plus ``retries`` /
``refusal`` only when they happened). ``LLMStrategy`` only ever sees that interface, so the three providers are
interchangeable and the fuzzer core, targets and metric code are identical across them.

Security model (all enforced in code and covered by tests/test_llm_providers.py)
-------------------------------------------------------------------------------
* The LLM can only produce DATA. Its output is parsed as JSON and used as request field values; it is never
  executed, never used as a URL, never written to disk by this module. The modules in this layer import no
  subprocess / socket / shutil / pickle and call no eval / exec / open (an AST test enforces it).
* The model gets NO tools. Anthropic is forced to call one schema-only function, OpenAI/local use a JSON schema;
  nothing the model says is ever run.
* Each provider can talk to exactly one host family: anthropic -> api.anthropic.com, openai -> api.openai.com,
  local -> 127.0.0.1 / localhost / ::1 only. Cloud endpoints must be https. Anything else is refused BEFORE a
  request is made, so a mistyped URL or env var cannot send a key (or target data) somewhere else.
* Redirects are never followed (a redirect could carry the Authorization header elsewhere).
* Keys come from the environment only (.env is loaded by the CLI entry points, never by the clients, and .env is
  git-ignored). Keys are never put in meta.params, transcripts or error strings (``redact``).
* 4xx answers (bad key, bad parameter, unknown model) are FATAL: the run aborts instead of silently falling back
  to baseline mutations and producing a run that looks like an LLM run but is not.

Honest limits
-------------
* Prompts leave the machine for the two cloud providers: they contain payloads and response excerpts from the
  (local, synthetic) target. Do not point this at a real system.
* ``seed`` is forwarded to OpenAI and llama.cpp (best effort for OpenAI, close to exact for llama.cpp on the same
  build and hardware). Anthropic has no seed parameter, so those runs are not reproducible; replay is by transcript.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlparse

import httpx

TOOL_NAME = "submit_payloads"
API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-haiku-5-5"          # anthropic default; openai has NO default (set one explicitly)
DEFAULT_BATCH_SIZE = 25

PROVIDERS = ("anthropic", "openai", "local")
ENDPOINTS = {
    "anthropic": API_URL,
    "openai": "https://api.openai.com/v1/chat/completions",
    "local": "http://127.0.0.1:8080/v1/chat/completions",
}
ALLOWED_HOSTS = {
    "anthropic": {"api.anthropic.com"},
    "openai": {"api.openai.com"},
    "local": {"127.0.0.1", "localhost", "::1"},
}
KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "local": "LLAMACPP_API_KEY"}
MODEL_ENV = {"anthropic": "ANTHROPIC_MODEL", "openai": "OPENAI_MODEL", "local": "LLAMACPP_MODEL"}
# USD per 1M tokens, read from .env so prices are set once (cloud only; local runs report tokens, not dollars)
PRICE_ENV = {"anthropic": ("ANTHROPIC_PRICE_IN", "ANTHROPIC_PRICE_OUT"), "openai": ("OPENAI_PRICE_IN", "OPENAI_PRICE_OUT")}
USAGE_KEYS = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens",
              "server_prompt_ms", "server_gen_ms")
DEFAULT_MODELS = {"anthropic": DEFAULT_MODEL, "openai": None, "local": "local"}

SAMPLING = ("temperature", "top_p", "top_k", "min_p")
SUPPORTED = {                                # which knobs each provider's API actually accepts
    "anthropic": {"temperature", "top_p", "top_k"},
    "openai": {"temperature", "top_p"},
    "local": {"temperature", "top_p", "top_k", "min_p"},
}
TEMP_MAX = {"anthropic": 1.0, "openai": 2.0, "local": 2.0}
TIMEOUT_S = {"anthropic": 90.0, "openai": 90.0, "local": 900.0}      # a 27B model on a home GPU is slow
MIN_MAX_TOKENS = {"anthropic": 4096, "openai": 4096, "local": 8192}  # local default leaves room for thinking
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
MAX_RESPONSE_BYTES = 5_000_000
SYSTEM_SUFFIX = " Respond ONLY with one JSON object matching the provided schema (a 'payloads' array)."


class LLMFatalError(RuntimeError):
    """Configuration / authentication / policy problem. Never retried and never papered over by a fallback."""


# ------------------------------------------------------------------------------------------ helpers
def load_env(path=None) -> None:
    """Load KEY=VALUE pairs from the repo-root .env into os.environ (existing variables win). CLI entry points only."""
    p = Path(path) if path else Path(__file__).resolve().parent.parent / ".env"
    if not p.exists():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(p, override=False)


def redact(text: str, secrets=()) -> str:
    for s in secrets:
        if s and len(s) >= 6:
            text = text.replace(s, "***")
    return re.sub(r"(sk-|key-)[A-Za-z0-9_\-]{10,}", r"\1***", text)


def _slug(s, n=40) -> str:
    return re.sub(r"[^a-z0-9.\-]+", "-", str(s).lower()).strip("-")[:n] or "x"


def check_url(provider: str, url: str) -> None:
    """Refuse any endpoint outside the provider's allowlist, before any request (or key) leaves the process."""
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https"):
        raise LLMFatalError(f"{provider}: refusing URL scheme {u.scheme!r}")
    if provider != "local" and u.scheme != "https":
        raise LLMFatalError(f"{provider}: cloud endpoints must use https")
    if u.username or u.password:
        raise LLMFatalError(f"{provider}: credentials inside a URL are not allowed")
    if host not in ALLOWED_HOSTS[provider]:
        raise LLMFatalError(
            f"{provider}: refusing host {host!r}; allowed: {sorted(ALLOWED_HOSTS[provider])}. "
            "(The local provider is restricted to this machine on purpose.)")


def _strip_keys(node, keys):
    if isinstance(node, dict):
        return {k: _strip_keys(v, keys) for k, v in node.items() if k not in keys}
    if isinstance(node, list):
        return [_strip_keys(v, keys) for v in node]
    return node


def parse_payload_json(text: str) -> list:
    """Model text -> list of payload objects. Tolerates <think> blocks and prose around one JSON object."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    try:
        obj = json.loads(text, strict=False)              # strict=False: raw newlines/tabs inside strings are OK
    except ValueError:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if not m:
            raise ValueError("no JSON object in model output")
        obj = json.loads(m.group(0), strict=False)
    items = obj.get("payloads") if isinstance(obj, dict) else obj
    if not isinstance(items, list):
        raise ValueError("model output has no 'payloads' list")
    return items


def salvage_items(text: str) -> list | None:
    """Payload list from a model that returned it as a (possibly malformed) JSON STRING.

    Tries a normal parse first; if the string as a whole is broken (typically a badly escaped quote inside an
    injection payload), recovers every individual {"fields": ...} object that still parses and drops the rest.
    Returns None when nothing usable is found. Data only: json decoding, never eval."""
    try:
        return parse_payload_json(text)
    except ValueError:
        pass
    dec = json.JSONDecoder(strict=False)
    out, i = [], 0
    while (j := text.find("{", i)) >= 0:
        try:
            obj, end = dec.raw_decode(text, j)
        except ValueError:
            i = j + 1
            continue
        if isinstance(obj, dict) and "fields" in obj:
            out.append(obj)
            i = end
        else:
            i = j + 1
    return out or None


# ------------------------------------------------------------------------------------------ config
SHAPES = ("strict", "free")


@dataclass(frozen=True)
class LLMConfig:
    """Everything that defines one LLM variant. Contains no secrets, so it is safe to save in run metadata."""
    provider: str = "anthropic"
    model: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    max_tokens: int | None = None
    llm_seed: int | None = None          # None => the strategy uses the run seed (providers that accept one)
    batch_size: int = DEFAULT_BATCH_SIZE
    feedback: bool = True                # False = the "no-feedback" control: model never sees responses
    thinking: bool | None = None         # local (Qwen3-style chat templates) only
    base_url: str | None = None          # local only
    timeout: float | None = None
    retries: int = 3
    tag: str = ""
    shape: str = "strict"                # "strict" (Sprint 3 pre-registered) | "free": may omit fields / send raw JSON
    price_in: float | None = None        # USD per 1M input tokens (optional, for cost reporting)
    price_out: float | None = None

    def resolved_model(self):
        return (self.model or os.environ.get(MODEL_ENV[self.provider])
                or (os.environ.get("FUZZ_LLM_MODEL") if self.provider == "anthropic" else None)
                or DEFAULT_MODELS[self.provider])

    def resolved_prices(self) -> tuple[float | None, float | None]:
        """(input, output) USD per 1M tokens: CLI flag first, then .env. Local is never priced from .env."""
        envs = PRICE_ENV.get(self.provider, (None, None))
        out = []
        for flag, env in zip((self.price_in, self.price_out), envs):
            if flag is not None:
                out.append(float(flag))
            elif env and os.environ.get(env):
                try:
                    out.append(float(os.environ[env]))
                except ValueError:
                    raise LLMFatalError(f"{env} must be a number (USD per 1M tokens)")
            else:
                out.append(None)
        return out[0], out[1]

    def resolved_timeout(self) -> float:
        return self.timeout or TIMEOUT_S[self.provider]

    def resolved_max_tokens(self) -> int:
        return self.max_tokens or max(MIN_MAX_TOKENS[self.provider], 200 * self.batch_size)

    def endpoint(self) -> str:
        if self.provider != "local":
            return ENDPOINTS[self.provider]
        base = self.base_url or os.environ.get("LLAMACPP_URL") or "http://127.0.0.1:8080"
        return base if base.rstrip("/").endswith("/chat/completions") else base.rstrip("/") + "/v1/chat/completions"

    def normalised(self):
        """(config without knobs the provider's API does not accept, [names of the dropped knobs])."""
        dropped = [k for k in SAMPLING if getattr(self, k) is not None and k not in SUPPORTED[self.provider]]
        kw = {k: None for k in dropped}
        if self.provider != "local" and self.thinking is not None:
            kw["thinking"] = None
            dropped.append("thinking")
        return (replace(self, **kw) if kw else self), dropped

    def validate(self) -> "LLMConfig":
        if self.provider not in PROVIDERS:
            raise LLMFatalError(f"unknown provider {self.provider!r}; choose from {PROVIDERS}")
        if not self.resolved_model():
            raise LLMFatalError(
                f"no model set for {self.provider}: pass --llm-model or set {MODEL_ENV[self.provider]} in .env")
        if self.temperature is not None and not 0 <= self.temperature <= TEMP_MAX[self.provider]:
            raise LLMFatalError(f"{self.provider}: temperature must be in [0, {TEMP_MAX[self.provider]:g}]")
        if self.top_p is not None and not 0 < self.top_p <= 1:
            raise LLMFatalError("top_p must be in (0, 1]")
        if self.top_k is not None and self.top_k < 1:
            raise LLMFatalError("top_k must be >= 1")
        if self.min_p is not None and not 0 <= self.min_p <= 1:
            raise LLMFatalError("min_p must be in [0, 1]")
        if self.shape not in SHAPES:
            raise LLMFatalError(f"shape must be one of {SHAPES}")
        if not 1 <= self.batch_size <= 200:
            raise LLMFatalError("batch_size must be in [1, 200]")
        if self.base_url and self.provider != "local":
            raise LLMFatalError("--llm-url is only for the local provider")
        return self

    def run_name(self) -> str:
        """Unique, filesystem-safe strategy name: results of different configs can never overwrite each other."""
        c, _ = self.normalised()
        parts = ["llm", c.provider, _slug(c.resolved_model() or "unset")]
        for k, ab in (("temperature", "t"), ("top_p", "p"), ("top_k", "k"), ("min_p", "m")):
            v = getattr(c, k)
            if v is not None:
                parts.append(f"{ab}{v:g}")
        if not c.feedback:
            parts.append("nofb")
        if c.thinking is not None:
            parts.append("think" if c.thinking else "nothink")
        if c.batch_size != DEFAULT_BATCH_SIZE:
            parts.append(f"b{c.batch_size}")
        if c.shape != "strict":
            parts.append(c.shape)                                  # 'strict' adds nothing: old run names unchanged
        if c.tag:
            parts.append(_slug(c.tag))
        return "_".join(parts)


# ------------------------------------------------------------------------------------------ clients
class _Client:
    provider = ""
    system_suffix = ""

    def __init__(self, config: LLMConfig, api_key: str | None = None):
        cfg, self.dropped = config.normalised()
        cfg.validate()
        self.cfg, self.api_key = cfg, api_key
        self.model = cfg.resolved_model()
        self.url = cfg.endpoint()
        check_url(self.provider, self.url)
        self.max_tokens = cfg.resolved_max_tokens()
        self.retries = cfg.retries
        # no redirects (could leak the auth header); no env proxies for localhost traffic
        self.http = httpx.Client(timeout=cfg.resolved_timeout(), follow_redirects=False,
                                 trust_env=(self.provider != "local"))

    # -- provider specifics (overridden) --
    def _headers(self) -> dict: raise NotImplementedError
    def _body(self, system, user, schema) -> dict: raise NotImplementedError
    def _usage(self, data) -> dict: raise NotImplementedError
    def _extract(self, data) -> tuple[list, bool]: raise NotImplementedError
    def _sampling(self) -> dict: raise NotImplementedError

    def describe(self) -> dict:
        """What was actually sent to the provider (no secrets). Saved in meta.params."""
        return dict(provider=self.provider, model=self.model, endpoint_host=urlparse(self.url).netloc,
                    max_tokens=self.max_tokens, timeout_s=self.cfg.resolved_timeout(), retries=self.retries,
                    sampling_sent=self._sampling(), dropped_params=self.dropped,
                    thinking=self.cfg.thinking, system_suffix=self.system_suffix)

    def __call__(self, system: str, user: str, schema: dict):
        body, headers = self._body(system, user, schema), self._headers()
        tot = dict.fromkeys(USAGE_KEYS, 0)
        last_err = None
        for attempt in range(self.retries):
            try:
                r = self.http.post(self.url, headers=headers, json=body)
                if r.is_redirect:
                    raise LLMFatalError(f"{self.provider}: refusing to follow a redirect (HTTP {r.status_code})")
                if r.status_code in RETRY_STATUS:
                    raise httpx.HTTPError(f"retryable status {r.status_code}")
                if 400 <= r.status_code < 500:
                    raise LLMFatalError(f"{self.provider} rejected the request (HTTP {r.status_code}): "
                                        f"{redact(r.text[:300], [self.api_key])}")
                r.raise_for_status()
                if len(r.content) > MAX_RESPONSE_BYTES:
                    raise LLMFatalError(f"{self.provider}: response larger than {MAX_RESPONSE_BYTES} bytes")
                data = r.json()
                if not isinstance(data, dict):
                    raise ValueError("response is not a JSON object")
                for k, v in self._usage(data).items():           # failed parses still cost tokens: count them
                    tot[k] += v or 0
                items, refused = self._extract(data)
                out = {k: v for k, v in tot.items() if v or k in ("input_tokens", "output_tokens")}
                if attempt:
                    out["retries"] = attempt
                if refused:
                    out["refusal"] = True
                return items, out
            except LLMFatalError:
                raise
            except (httpx.HTTPError, ValueError) as e:
                last_err = e
                if attempt < self.retries - 1:
                    time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"LLM call failed after {self.retries} attempts: "
                           f"{redact(repr(last_err), [self.api_key])}")


class AnthropicClient(_Client):
    """Messages API (httpx only). Forces one schema-only tool call, so output is structured JSON."""
    provider = "anthropic"

    def __init__(self, model=None, api_key=None, timeout=None, max_tokens=None, retries=3, *, config=None):
        key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise LLMFatalError("ANTHROPIC_API_KEY is not set (needed for the anthropic provider).")
        if config is None:
            legacy_t = os.environ.get("FUZZ_LLM_TEMPERATURE")          # legacy env knob, still honoured
            config = LLMConfig(provider="anthropic", model=model, timeout=timeout, max_tokens=max_tokens,
                               retries=retries, temperature=float(legacy_t) if legacy_t else None)
        super().__init__(config, key)

    def _headers(self):
        return {"x-api-key": self.api_key, "anthropic-version": API_VERSION, "content-type": "application/json"}

    def _sampling(self):
        c = self.cfg
        return {k: getattr(c, k) for k in ("temperature", "top_p", "top_k") if getattr(c, k) is not None}

    def _body(self, system, user, schema):
        body = {"model": self.model, "max_tokens": self.max_tokens, "system": system,
                "messages": [{"role": "user", "content": user}],
                "tools": [{"name": TOOL_NAME, "description": "Submit the next batch of request payloads.",
                           "input_schema": schema}],
                "tool_choice": {"type": "tool", "name": TOOL_NAME}}
        body.update(self._sampling())
        return body

    def _usage(self, data):
        u = data.get("usage") or {}
        return {"input_tokens": u.get("input_tokens", 0), "output_tokens": u.get("output_tokens", 0),
                "cached_input_tokens": u.get("cache_read_input_tokens", 0)}

    def _extract(self, data):
        stop = data.get("stop_reason")
        if stop == "refusal":
            return [], True
        if stop == "max_tokens":            # tool input may be cut off: retry, never accept a silently short batch
            raise ValueError("output truncated at max_tokens (raise --llm-max-tokens or lower the batch size)")
        for block in data.get("content", []):
            if block.get("type") == "tool_use" and block.get("name") == TOOL_NAME:
                inp = block.get("input")
                items = inp.get("payloads") if isinstance(inp, dict) else inp
                raw = items
                if isinstance(items, str):           # models sometimes return the array as a JSON string
                    items = salvage_items(items)
                if not isinstance(items, list):
                    shape = sorted(inp)[:5] if isinstance(inp, dict) else type(inp).__name__
                    head = repr(raw[:80]) if isinstance(raw, str) else ""
                    raise ValueError(f"tool call has no 'payloads' list (input keys/type: {shape}; "
                                     f"payloads type: {type(raw).__name__}) {head}")
                return items, False
        raise ValueError("no submit_payloads tool call in the response")


class _OpenAIStyle(_Client):
    """Shared by OpenAI and llama.cpp: both speak /v1/chat/completions with JSON-schema constrained output."""
    system_suffix = SYSTEM_SUFFIX

    def _usage(self, data):
        u = data.get("usage") or {}
        t = data.get("timings") or {}                       # llama.cpp only: server-side timing
        return {"input_tokens": u.get("prompt_tokens", 0), "output_tokens": u.get("completion_tokens", 0),
                "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0),
                "cached_input_tokens": (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                "server_prompt_ms": t.get("prompt_ms", 0), "server_gen_ms": t.get("predicted_ms", 0)}

    def _extract(self, data):
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("no choices in response")
        msg = choices[0].get("message") or {}
        if msg.get("refusal"):
            return [], True
        if choices[0].get("finish_reason") == "length":
            raise ValueError("output truncated at max_tokens (raise --llm-max-tokens or lower the batch size)")
        return parse_payload_json(msg.get("content") or ""), False

    def _messages(self, system, user):
        return [{"role": "system", "content": system + self.system_suffix}, {"role": "user", "content": user}]


class OpenAIClient(_OpenAIStyle):
    provider = "openai"

    def __init__(self, config: LLMConfig, api_key: str | None = None):
        key = api_key or os.environ.get("OPENAI_API_KEY")
        if not key:
            raise LLMFatalError("OPENAI_API_KEY is not set (needed for the openai provider).")
        super().__init__(config, key)

    def _headers(self):
        return {"Authorization": f"Bearer {self.api_key}", "content-type": "application/json"}

    def _sampling(self):
        c = self.cfg
        d = {k: getattr(c, k) for k in ("temperature", "top_p") if getattr(c, k) is not None}
        if c.llm_seed is not None:
            d["seed"] = c.llm_seed
        return d

    def _body(self, system, user, schema):
        strict = _strip_keys(schema, {"maxItems"})          # strict structured outputs reject array-size keywords
        body = {"model": self.model, "messages": self._messages(system, user),
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": TOOL_NAME, "strict": True, "schema": strict}},
                "max_completion_tokens": self.max_tokens}
        body.update(self._sampling())
        return body


class LocalClient(_OpenAIStyle):
    """llama.cpp `llama-server` on THIS machine (OpenAI-compatible route). No key needed; localhost only."""
    provider = "local"

    def __init__(self, config: LLMConfig, api_key: str | None = None):
        super().__init__(config, api_key or os.environ.get("LLAMACPP_API_KEY"))

    def _headers(self):
        h = {"content-type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _sampling(self):
        c = self.cfg
        d = {k: getattr(c, k) for k in ("temperature", "top_p", "top_k", "min_p") if getattr(c, k) is not None}
        if c.llm_seed is not None:
            d["seed"] = c.llm_seed
        return d

    def _body(self, system, user, schema):
        body = {"model": self.model, "messages": self._messages(system, user), "stream": False,
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": TOOL_NAME, "strict": True, "schema": schema}},
                "max_tokens": self.max_tokens}
        if self.cfg.thinking is not None:
            body["chat_template_kwargs"] = {"enable_thinking": bool(self.cfg.thinking)}
        body.update(self._sampling())
        return body


_CLIENTS = {"anthropic": AnthropicClient, "openai": OpenAIClient, "local": LocalClient}


def make_client(config: LLMConfig):
    """Build the client for ``config.provider``. Keys are read from the environment here, nowhere else."""
    cfg, _ = config.normalised()
    cfg.validate()
    if cfg.provider == "anthropic":
        return AnthropicClient(config=config)
    return _CLIENTS[cfg.provider](config)          # clients normalise themselves, so ignored knobs stay on record


# ------------------------------------------------------------------------------------------ model discovery
MODELS_URL = {"anthropic": "https://api.anthropic.com/v1/models", "openai": "https://api.openai.com/v1/models"}
_OPENAI_NON_CHAT = ("audio", "realtime", "tts", "transcribe", "whisper", "embedding", "image", "dall-e",
                    "moderation", "search", "computer-use", "instruct", "babbage", "davinci", "codex")
_DATED = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})$")         # snapshot ids; prefer the undated alias
# 'auto' prefers the cheapest tier of the newest generation: fine for payload generation, kind to a fixed budget
PREFER = {"anthropic": ("haiku", "sonnet", "opus"), "openai": ("mini", "nano", "")}


def list_models(provider: str, http: httpx.Client | None = None) -> list[dict]:
    """Models this API key can use, as [{id, name, created}]. One free GET to the provider; no tokens spent."""
    if provider not in MODELS_URL:
        raise LLMFatalError("local: the model is whatever llama-server loaded; there is nothing to list")
    url = MODELS_URL[provider]
    check_url(provider, url)
    key = os.environ.get(KEY_ENV[provider])
    if not key:
        raise LLMFatalError(f"{KEY_ENV[provider]} is not set (put it in .env; see .env.example).")
    headers = ({"x-api-key": key, "anthropic-version": API_VERSION} if provider == "anthropic"
               else {"Authorization": f"Bearer {key}"})
    client = http or httpx.Client(timeout=30.0, follow_redirects=False)
    params = {"limit": 100} if provider == "anthropic" else {}
    out = []
    for _ in range(50):                                  # pagination guard
        r = client.get(url, headers=headers, params=params)
        if r.is_redirect:
            raise LLMFatalError(f"{provider}: refusing to follow a redirect (HTTP {r.status_code})")
        if r.status_code >= 400:
            raise LLMFatalError(f"{provider} refused the model list (HTTP {r.status_code}): {redact(r.text[:300], [key])}")
        data = r.json()
        for m in data.get("data", []):
            if provider == "anthropic":
                out.append(dict(id=m["id"], name=m.get("display_name", ""), created=str(m.get("created_at", ""))))
            else:
                out.append(dict(id=m["id"], name=m.get("owned_by", ""), created=int(m.get("created") or 0)))
        if provider == "anthropic" and data.get("has_more") and data.get("last_id"):
            params = {"limit": 100, "after_id": data["last_id"]}
            continue
        break
    return out


def is_chat_model(provider: str, model_id: str) -> bool:
    mid = model_id.lower()
    if provider == "anthropic":
        return mid.startswith("claude")
    return bool(re.match(r"(gpt-|o\d|chatgpt-)", mid)) and not any(x in mid for x in _OPENAI_NON_CHAT)


def pick_model(provider: str, models: list[dict]) -> str:
    """Deterministic 'auto' choice: newest undated chat model of the preferred tier (see PREFER)."""
    chat = [m for m in models if is_chat_model(provider, m["id"])]
    if not chat:
        raise LLMFatalError(f"{provider}: this key can see no chat models; set {MODEL_ENV[provider]} by hand")
    pool = sorted([m for m in chat if not _DATED.search(m["id"])] or chat, key=lambda m: m["created"], reverse=True)
    for word in PREFER[provider]:
        for m in pool:
            if word in m["id"].lower():
                return m["id"]
    return pool[0]["id"]


def resolve_auto(config: LLMConfig, cache: dict | None = None) -> LLMConfig:
    """Replace model 'auto' (flag or .env) with a concrete id, so the run name and metadata record the real model."""
    if config.provider == "local" or (config.resolved_model() or "").lower() != "auto":
        return config
    cache = {} if cache is None else cache
    if config.provider not in cache:
        cache[config.provider] = pick_model(config.provider, list_models(config.provider))
    return replace(config, model=cache[config.provider])


def preflight(config: LLMConfig) -> None:
    """Free checks before any run: allowlist, key present (cloud), server answering (local). No tokens spent."""
    cfg, _ = config.normalised()
    cfg.validate()
    url = cfg.endpoint()
    check_url(cfg.provider, url)
    if cfg.provider != "local":
        if not os.environ.get(KEY_ENV[cfg.provider]):
            raise LLMFatalError(f"{KEY_ENV[cfg.provider]} is not set (put it in .env; see .env.example).")
        return
    u = urlparse(url)
    base = f"{u.scheme}://{u.netloc}"
    try:
        r = httpx.get(base + "/health", timeout=5.0, follow_redirects=False, trust_env=False)
    except httpx.HTTPError:
        raise LLMFatalError(f"No llama.cpp server answering at {base}. Start llama-server first.")
    if r.status_code != 200:
        raise LLMFatalError(f"llama.cpp server at {base} is not ready (HTTP {r.status_code}); "
                            "the model may still be loading.")
