"""LLM-assisted strategy: schema-constrained payload generation with a black-box feedback loop.

What it does
------------
Every ``batch_size`` requests the strategy asks an LLM for a batch of new payloads. The model sees
only what a human black-box tester would see:

* the field names and one known-good example request (with the response it produced),
* a table of the *kinds* of responses seen so far (status + start of the body), how often each
  occurred, and an example payload for each -- this is where validation rejection messages
  ("must be user@domain.tld", ...) reach the model,
* the results of the most recent batch.

It never sees server-side ground truth (depth, outcome, sink flags), the target URL, the source code,
or the wordlist. The wordlist is the baseline's/ML's prior knowledge; the LLM's prior is its training.

Providers (fuzzer/llm_providers.py): anthropic, openai, local (llama.cpp). They all expose the same callable, so
this class does not know or care which one it talks to. The run's strategy name encodes provider, model and
sampling settings (``LLMConfig.run_name()``) so different configurations never overwrite each other's results.

Controls
--------
* ``feedback=False`` (CLI ``--llm-feedback off``): the no-feedback control. The model keeps the endpoint context
  and the response to the known-good example, but never sees any later response. It only sees which payloads it
  already sent (without results) so it does not repeat itself.

Fairness / honesty notes
------------------------
* Same request budget as the other variants: the LLM proposes, each proposal costs one request.
* Cost is reported, not hidden: calls, input/output tokens, retries, refusals, latency (and USD when prices are
  given) are saved in ``meta.params.usage``.
* ``seed`` drives the fallback mutator and, where the provider supports it (openai, local), the sampling seed.
  Anthropic has no seed, so those runs are not bit-reproducible; the per-call transcript and the first prompt are
  saved in ``meta.params`` instead.
* If one API call fails after retries, the batch is filled with baseline mutations so the budget is still
  spent; ``usage.fallback_payloads`` counts them. Treat runs with many fallbacks as invalid. After
  ``MAX_CONSECUTIVE_FAILURES`` failed calls in a row the run aborts (LLMFatalError) instead of quietly turning
  into a baseline run. Config/auth errors (HTTP 4xx) abort immediately.
"""
from __future__ import annotations

import json
import math
import random
import time
from dataclasses import asdict, replace

from .llm_providers import (API_URL, API_VERSION, DEFAULT_MODEL, TOOL_NAME, AnthropicClient,  # noqa: F401 (re-exported)
                            LLMConfig, LLMFatalError, make_client, redact, resolve_auto)
from .ml_strategy import signature
from .mutators import mutate_request

BATCH_SIZE = 25
MAX_GROUPS_IN_PROMPT = 12
LAST_RESULTS_IN_PROMPT = 15
VALUE_CLIP = 80                 # chars of each payload value shown back to the model
BODY_CLIP = 140                 # chars of each response body shown back to the model
MAX_VALUE_LEN = 300             # longer generated values are clipped (keeps requests sane)
MAX_CONSECUTIVE_FAILURES = 3
# The model repeats earlier payloads (it only sees recent history), so each call asks for ~20% extra and, if the
# batch is still short, re-asks up to MAX_TOPUPS times naming the repeats. Only what is still missing after that
# comes from the baseline mutator (fallback_payloads). Found in the Sprint 3 pilot: without this, 5-15% of an
# LLM run's requests were baseline mutations.
OVERASK = 0.2
MAX_TOPUPS = 2
DUPS_IN_TOPUP_PROMPT = 15

SYSTEM_PROMPT = (
    "You assist an AUTHORIZED, black-box security test of a local test web application that the tester "
    "owns. You cannot see its source code. Your job is to propose HTTP request payloads that (1) get "
    "past the application's input validation so they reach deeper logic, and (2) are likely to expose "
    "vulnerabilities such as injection or unhandled errors. Learn from the responses: rejection "
    "messages usually say what the application expects. Always answer by calling the submit_payloads tool."
)


def build_schema(field_names: list[str], batch_size: int, free: bool = False) -> dict:
    """JSON schema for one batch. Strict-mode compatible (OpenAI) in both shapes: every key is required.

    free=True adds two per-payload lists of field names. Values stay strings in the schema, so it works with every
    provider's structured output; the strategy then applies them:
      omit     -> those fields are left out of the request,
      raw_json -> that field's string is parsed as JSON and sent as the value (123, true, null, [], {} ...)."""
    fields = {k: {"type": "string"} for k in field_names}
    item_props = {
        "fields": {"type": "object", "properties": fields,
                   "required": list(field_names), "additionalProperties": False},
        "intent": {"type": "string", "description": "<= 12 words: what this probes"},
    }
    if free:
        names = {"type": "array", "items": {"type": "string", "enum": list(field_names)}}
        item_props["omit"] = dict(names, description="fields to leave OUT of the request entirely (usually [])")
        item_props["raw_json"] = dict(names, description="fields whose value is a JSON literal to send as-is, "
                                                         "e.g. 123, true, null, [], {} (usually [])")
    return {
        "type": "object",
        "properties": {
            "payloads": {
                "type": "array",
                "maxItems": batch_size,
                "items": {
                    "type": "object",
                    "properties": item_props,
                    "required": list(item_props),
                    "additionalProperties": False,
                },
            }
        },
        "required": ["payloads"],
        "additionalProperties": False,
    }


def _sendable(v) -> tuple[str, bool]:
    """Value as a string HTTP can carry. Lone UTF-16 surrogates (e.g. a model's '\\ud800' fuzz string) cannot be
    encoded as UTF-8 and crash the request, so they become U+FFFD. Valid surrogate pairs become the real character.
    Returns (value, changed)."""
    s = str(v)
    try:
        s.encode("utf-8")
        return s, False
    except UnicodeEncodeError:
        return s.encode("utf-16", "surrogatepass").decode("utf-16", "replace"), True


def _clip(s, n):
    s = str(s)
    return s if len(s) <= n else s[:n] + "..."


class LLMStrategy:
    name = "llm"

    def __init__(self, seed_request, words, seed, *, llm=None, batch_size=None, config: LLMConfig | None = None):
        cfg = config or LLMConfig()
        if batch_size is not None:
            cfg = replace(cfg, batch_size=batch_size)
        if llm is None:
            cfg = resolve_auto(cfg)                  # never send the literal 'auto' to an API
        orig = cfg
        cfg, self.dropped_params = cfg.normalised()
        self.config = cfg
        self.seed_request, self.words, self.seed = seed_request, words, seed
        self.batch_size = cfg.batch_size
        self.feedback = cfg.feedback
        self.free = cfg.shape == "free"
        if llm is None:
            # the sampling seed defaults to the run seed (only openai/local actually accept one)
            llm = make_client(replace(orig, llm_seed=cfg.llm_seed if cfg.llm_seed is not None else seed))
            self.name = cfg.run_name()
        elif config is not None:
            self.name = cfg.run_name()
        self.llm = llm
        self.model = getattr(llm, "model", "injected")
        self.provider = getattr(llm, "provider", "injected")
        self.rng = random.Random(seed)             # drives ONLY the fallback mutator
        self.first = True
        self._queue: list[dict] = []
        self._intents: dict[str, str] = {}
        self._sent: set[str] = set()
        self._history: list[dict] = []             # client-visible (payload, status, body)
        self._groups: dict[tuple, dict] = {}       # signature -> {count, example_payload, example_body, status}
        self._fields = sorted(seed_request)
        self._consecutive_failures = 0
        self.price_in, self.price_out = cfg.resolved_prices()
        self.priced = self.price_in is not None or self.price_out is not None
        self._t_start: float | None = None
        self._t_last: float | None = None
        self.usage = dict(calls=0, topup_calls=0, input_tokens=0, output_tokens=0, reasoning_tokens=0,
                          cached_input_tokens=0, latency_ms=0.0, server_prompt_ms=0.0, server_gen_ms=0.0,
                          proposed_payloads=0, valid_payloads=0, surplus_payloads=0, invalid_payloads=0,
                          duplicate_payloads=0,
                          fallback_payloads=0, failed_calls=0, refusals=0, retries=0, short_rounds=0,
                          empty_rounds=0, sanitized_values=0, omitted_fields=0, raw_json_values=0,
                          bad_raw_json=0,
                          cost_usd=0.0 if self.priced else None)
        self.transcript: list[dict] = []
        self.example_prompt: str | None = None

    # ---- reproducibility metadata ----------------------------------------------------------
    @property
    def params(self) -> dict:
        describe = getattr(self.llm, "describe", None)
        return dict(model=self.model, provider=self.provider, batch_size=self.batch_size, feedback=self.feedback,
                    shape="free" if self.free else "strict",
                    overask=OVERASK, max_topups=MAX_TOPUPS,
                    sees_wordlist=False, sees_server_ground_truth=False,
                    config=asdict(self.config), dropped_params=self.dropped_params,
                    client=describe() if callable(describe) else None,
                    prices_usd_per_mtok=dict(input=self.price_in, output=self.price_out),
                    usage=self.usage, metrics=self.metrics(), transcript=self.transcript,
                    example_prompt=self.example_prompt, system_prompt=SYSTEM_PROMPT)

    def metrics(self) -> dict:
        """Derived cost/efficiency numbers for this run (client-side only; no ground truth involved).

        Cost fields are None when no price is configured (always the case for the local model, which is
        reported in tokens and time instead of dollars)."""
        u = self.usage
        requests = len(self._history)
        llm_requests = max(requests - 1, 0)                 # the first request is the shared calibration seed
        calls = u["calls"]
        total = u["input_tokens"] + u["output_tokens"]
        lat = sorted(c["latency_ms"] for c in self.transcript if "latency_ms" in c)
        llm_s = u["latency_ms"] / 1000
        wall = (self._t_last - self._t_start) if self._t_start is not None and self._t_last is not None else None
        cost = u["cost_usd"]

        def div(a, b, nd=4):
            return None if a is None or not b else round(a / b, nd)

        def pct(p):
            return round(lat[min(len(lat) - 1, math.ceil(p * len(lat)) - 1)], 1) if lat else None
        return dict(
            requests=requests, total_tokens=total,
            input_tokens_per_call=div(u["input_tokens"], calls, 1),
            output_tokens_per_call=div(u["output_tokens"], calls, 1),
            tokens_per_request=div(total, llm_requests, 2),
            tokens_per_valid_payload=div(total, u["valid_payloads"], 2),
            reasoning_token_share=div(u["reasoning_tokens"], u["output_tokens"]),
            cost_usd=None if cost is None else round(cost, 6),
            cost_per_call_usd=div(cost, calls, 6),
            cost_per_1k_requests_usd=None if cost is None or not llm_requests else round(cost / llm_requests * 1000, 4),
            latency_ms_mean=div(u["latency_ms"], calls, 1), latency_ms_p50=pct(0.5), latency_ms_p95=pct(0.95),
            llm_time_s=round(llm_s, 2), run_wall_s=None if wall is None else round(wall, 2),
            llm_time_share=div(llm_s, wall, 3),
            output_tokens_per_s=div(u["output_tokens"], llm_s, 1),
            server_gen_tokens_per_s=div(u["output_tokens"], u["server_gen_ms"] / 1000, 1),
            acceptance_rate=div(u["valid_payloads"] + u["surplus_payloads"], u["proposed_payloads"]),
            topup_calls=u["topup_calls"],
            duplicate_rate=div(u["duplicate_payloads"], u["proposed_payloads"]),
            invalid_rate=div(u["invalid_payloads"], u["proposed_payloads"]),
            fallback_rate=div(u["fallback_payloads"], llm_requests),
            refusal_rate=div(u["refusals"], calls),
        )

    # ---- strategy interface ----------------------------------------------------------------
    def next_payload(self) -> dict:
        if self._t_start is None:
            self._t_start = time.perf_counter()
        if self.first:
            self.first = False
            p = dict(self.seed_request)             # calibration request, same as the other variants
            self._sent.add(json.dumps(p, sort_keys=True))
            return p
        if not self._queue:
            self._refill()
        return self._queue.pop(0)

    def observe(self, rec: dict) -> None:
        payload = rec.get("payload", {})
        status, body = rec.get("status"), rec.get("body", "")
        self._t_last = time.perf_counter()
        self._history.append(dict(payload=payload, status=status, body=body))
        sig = signature(rec)
        g = self._groups.setdefault(sig, dict(count=0, status=status, example_payload=payload,
                                              example_body=body))
        g["count"] += 1

    # ---- generation ------------------------------------------------------------------------
    @staticmethod
    def _ask_n(n: int) -> int:
        return n + math.ceil(n * OVERASK)

    def _refill(self) -> None:
        want = self.batch_size
        ask = self._ask_n(want)
        prompt = self._build_prompt(ask)
        if self.example_prompt is None:
            self.example_prompt = prompt
        dups: list[dict] = []
        items, refused = self._call(prompt, ask, "batch")
        got = self._accept(items, want, dups) if items is not None else []
        self.transcript[-1].update(proposed=len(items or []), accepted=len(got))
        for _ in range(MAX_TOPUPS):
            if items is None or refused or len(got) >= want:   # never re-ask after a failure or a refusal
                break
            missing = want - len(got)
            ask = self._ask_n(missing)
            items, refused = self._call(self._topup_prompt(prompt, ask, dups), ask, "topup")
            new = self._accept(items, missing, dups) if items is not None else []
            self.transcript[-1].update(proposed=len(items or []), accepted=len(new))
            got += new
        self.transcript[-1]["intents"] = [self._intents.get(json.dumps(p, sort_keys=True), "") for p in got]
        self._queue.extend(got)
        if got:
            # A short batch just means the next LLM round comes sooner. No baseline payloads are mixed in.
            # (Sprint 3 main run v1 filled the gap with mutations: 11-31% of 'LLM' requests were baseline.)
            if len(got) < want:
                self.usage["short_rounds"] += 1
            return
        # Nothing usable this round (failed call, refusal, or only repeats even after re-asking): one batch from the
        # baseline mutator keeps the run moving. Counted, and reported as fallback_payloads / empty_rounds.
        self.usage["empty_rounds"] += 1
        while len(self._queue) < want:
            self._queue.append(mutate_request(self.seed_request, self.rng, self.words))
            self.usage["fallback_payloads"] += 1

    def _topup_prompt(self, prompt: str, n: int, dups: list[dict]) -> str:
        lines = [prompt, "", f"Some of your proposals repeated payloads that were already sent. Propose {n} MORE "
                 "payloads that differ from everything sent so far, including these repeats:"]
        for p in dups[-DUPS_IN_TOPUP_PROMPT:]:
            lines.append(f"- {json.dumps({k: _clip(v, VALUE_CLIP) for k, v in p.items()})}")
        return "\n".join(lines)

    def _call(self, prompt: str, ask: int, kind: str):
        """One LLM call with full accounting. Returns (items or None on failure, refused)."""
        t0 = time.perf_counter()
        call = dict(idx=self.usage["calls"] + self.usage["failed_calls"], kind=kind, asked=ask,
                    prompt_chars=len(prompt))
        refused = False
        try:
            items, tok = self.llm(SYSTEM_PROMPT, prompt, build_schema(self._fields, ask, free=self.free))
            latency = (time.perf_counter() - t0) * 1000
            self.usage["calls"] += 1
            if kind == "topup":
                self.usage["topup_calls"] += 1
            for k in ("input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens",
                      "server_prompt_ms", "server_gen_ms", "retries"):
                self.usage[k] += tok.get(k, 0) or 0
            self.usage["latency_ms"] += latency
            if tok.get("refusal"):
                self.usage["refusals"] += 1
                refused = True
            if self.priced:                          # list price; cached-input discounts are not applied (upper bound)
                call_cost = (tok.get("input_tokens", 0) * (self.price_in or 0.0)
                             + tok.get("output_tokens", 0) * (self.price_out or 0.0)) / 1e6
                self.usage["cost_usd"] += call_cost
                call["cost_usd"] = round(call_cost, 6)
            call.update(latency_ms=round(latency, 1), **tok)
            self._consecutive_failures = 0
        except LLMFatalError:                        # bad key / bad parameter / policy: never mask it with a fallback
            raise
        except Exception as e:                       # API down / rate limited / unparsable output
            self.usage["failed_calls"] += 1
            self._consecutive_failures += 1
            call.update(error=redact(repr(e))[:200])
            self.transcript.append(call)
            if self._consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                raise LLMFatalError(f"{self._consecutive_failures} LLM calls failed in a row (last: "
                                    f"{redact(repr(e))[:200]}); aborting so the run is not silently a baseline run.")
            return None, False
        self.transcript.append(call)
        if not isinstance(items, list):
            items = []
        return items[:ask], refused                  # schema maxItems is advisory; enforce it ourselves

    def _accept(self, items, limit: int, dups: list[dict]) -> list[dict]:
        """Valid, never-sent payloads, at most `limit`. Extra valid ones are counted as surplus and NOT marked
        as sent (they were never sent, so a later identical proposal is not a duplicate)."""
        out = []
        keys = set(self.seed_request)
        for it in items if isinstance(items, list) else []:
            self.usage["proposed_payloads"] += 1
            fields = it.get("fields") if isinstance(it, dict) else None
            if not isinstance(fields, dict) or set(fields) != keys:
                self.usage["invalid_payloads"] += 1
                continue
            payload = {}
            for k, v in fields.items():
                v, changed = _sendable(v)
                self.usage["sanitized_values"] += changed
                payload[k] = v[:MAX_VALUE_LEN]
            if self.free:
                payload = self._apply_shape(payload, it)
            key = json.dumps(payload, sort_keys=True)
            if key in self._sent:
                self.usage["duplicate_payloads"] += 1
                dups.append(payload)
                continue
            if len(out) >= limit:
                self.usage["surplus_payloads"] += 1
                continue
            self._sent.add(key)
            self._intents[key] = str(it.get("intent", ""))[:120]
            self.usage["valid_payloads"] += 1
            out.append(payload)
        return out

    def _apply_shape(self, payload: dict, it: dict) -> dict:
        """free shape: drop the fields named in `omit`, decode the ones named in `raw_json` (bad JSON stays a string)."""
        def names(key):
            v = it.get(key)
            return {n for n in v if n in payload} if isinstance(v, list) else set()
        omit, raw = names("omit"), names("raw_json")
        out = {}
        for k, v in payload.items():
            if k in omit:
                self.usage["omitted_fields"] += 1
                continue
            if k in raw:
                try:
                    v = json.loads(v)
                    self.usage["raw_json_values"] += 1
                except ValueError:
                    self.usage["bad_raw_json"] += 1
            out[k] = v
        return out

    def _shape_instructions(self) -> str:
        if not self.free:
            return (f"each must contain every field: {sorted(self.seed_request)}", "Keep values under 200 characters. ")
        return (f"list every field {sorted(self.seed_request)} under 'fields' as a string. You MAY also leave fields "
                "out of the request (name them in 'omit') or send a field's value as a raw JSON value instead of a "
                "string, e.g. 123, true, null, [] or {} (name it in 'raw_json'); both are usually empty",
                f"Keep values under {MAX_VALUE_LEN} characters. ")

    def _build_prompt(self, ask: int | None = None) -> str:
        ask = ask or self.batch_size
        n = len(self._history)
        lines = []
        lines.append("ENDPOINT CONTEXT")
        lines.append(f"Request fields: {sorted(self.seed_request)}")
        lines.append(f"Known-good example request: {json.dumps(self.seed_request)}")
        if self._history:
            first = self._history[0]
            lines.append(f"Response to the example (status {first['status']}): {_clip(first['body'], BODY_CLIP)}")
        lines.append("")
        lines.append(f"REQUESTS SENT SO FAR: {n}")
        if self.feedback:
            if self._groups:
                lines.append("KINDS OF RESPONSE SEEN (rarest first): count | status | response excerpt | example payload")
                ordered = sorted(self._groups.values(), key=lambda g: g["count"])[:MAX_GROUPS_IN_PROMPT]
                for g in ordered:
                    ex = {k: _clip(v, VALUE_CLIP) for k, v in g["example_payload"].items()}
                    lines.append(f"- {g['count']} | {g['status']} | {_clip(g['example_body'], BODY_CLIP)} | {json.dumps(ex)}")
            recent = self._history[-LAST_RESULTS_IN_PROMPT:]
            if len(recent) > 1:
                lines.append("")
                lines.append("MOST RECENT RESULTS: payload -> status, response excerpt")
                for h in recent:
                    ex = {k: _clip(v, VALUE_CLIP) for k, v in h["payload"].items()}
                    lines.append(f"- {json.dumps(ex)} -> {h['status']}, {_clip(h['body'], 100)}")
            lines.append("")
            shape, length = self._shape_instructions()
            lines.append(
                f"Propose {ask} NEW payloads ({shape}). "
                "Read the rejection messages above and fix whatever they complain about so payloads get further; "
                "once a payload gets past validation, vary it to probe for vulnerabilities (injection, "
                "special characters, boundary values, unexpected formats). Do not repeat earlier payloads. "
                f"{length}Give each a short intent.")
        else:
            sent = [h["payload"] for h in self._history[1:]][-LAST_RESULTS_IN_PROMPT:]
            if sent:
                lines.append("")
                lines.append("PAYLOADS ALREADY SENT (their results are NOT shown to you):")
                for p in sent:
                    ex = {k: _clip(v, VALUE_CLIP) for k, v in p.items()}
                    lines.append(f"- {json.dumps(ex)}")
            lines.append("")
            shape, length = self._shape_instructions()
            lines.append(
                f"Propose {ask} NEW payloads ({shape}). "
                "You will not be shown how the application responds, so rely on what you know about typical "
                "validation rules and common vulnerability classes: produce inputs that are well-formed enough to "
                "pass input checks yet probe for injection, special characters, boundary values and unexpected "
                f"formats. Do not repeat earlier payloads. {length}Give each a short intent.")
        return "\n".join(lines)
