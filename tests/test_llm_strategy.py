import json

import httpx
import pytest

from fuzzer import llm_strategy
from fuzzer.core import run
from fuzzer.llm_strategy import SYSTEM_PROMPT, TOOL_NAME, AnthropicClient, LLMStrategy, build_schema

SEED_REQ = {"username": "alice@example.com", "query": "hello world"}
WORDS = ["SECRETWORDLISTENTRY", "admin"]


def item(username, query, intent="probe"):
    return {"fields": {"username": username, "query": query}, "intent": intent}


class FakeLLM:
    """Stands in for the API: returns scripted batches and records every prompt it was shown."""
    model = "fake-model"

    def __init__(self, batches=None, tokens=(100, 50)):
        self.batches, self.tokens, self.prompts, self.calls = list(batches or []), tokens, [], 0

    def __call__(self, system, user, schema):
        self.calls += 1
        self.prompts.append(user)
        items = self.batches.pop(0) if self.batches else [item(f"u{self.calls}_{i}@x.com", f"q{self.calls}_{i}") for i in range(50)]
        return items, {"input_tokens": self.tokens[0], "output_tokens": self.tokens[1]}


def _rec(payload, status=400, body='{"error":"bad"}', **extra):
    r = dict(status=status, body=body, payload=payload, client_interesting=False)
    r.update(extra)
    return r


# ------------------------------------------------------------------ schema
def test_schema_forces_structure():
    s = build_schema(["username", "query"], 25)
    items = s["properties"]["payloads"]
    assert items["maxItems"] == 25 and s["additionalProperties"] is False
    fields = items["items"]["properties"]["fields"]
    assert set(fields["required"]) == {"username", "query"} and fields["additionalProperties"] is False


# ------------------------------------------------------------------ strategy behaviour
def test_first_payload_is_seed_then_llm_batch():
    llm = FakeLLM([[item("a@b.com", "SEARCH:x"), item("c@d.com", "SEARCH:y")]])
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=2)
    assert s.next_payload() == SEED_REQ
    assert llm.calls == 0                               # calibration request costs no LLM call
    assert s.next_payload() == {"username": "a@b.com", "query": "SEARCH:x"}
    assert llm.calls == 1
    assert s.next_payload() == {"username": "c@d.com", "query": "SEARCH:y"}
    assert llm.calls == 1                               # batch is consumed before another call


def test_invalid_items_are_dropped_and_counted():
    bad = [{"fields": {"username": "only"}, "intent": "x"},            # missing field
           {"fields": {"username": "a", "query": "b", "extra": "c"}, "intent": "x"},   # extra field
           "not a dict", {"intent": "no fields"}, item("ok@x.com", "fine")]
    llm = FakeLLM([bad])
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=5)
    s.next_payload()
    assert s.next_payload() == {"username": "ok@x.com", "query": "fine"}
    assert s.usage["invalid_payloads"] == 4
    assert s.usage["valid_payloads"] == 5 and s.usage["topup_calls"] == 1 and s.usage["fallback_payloads"] == 0


def test_duplicates_including_the_seed_are_dropped():
    dup = [item("alice@example.com", "hello world"), item("n@x.com", "one"), item("n@x.com", "one")]
    llm = FakeLLM([dup])
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=3)
    s.next_payload()
    s.next_payload()
    assert s.usage["duplicate_payloads"] == 2 and s.usage["fallback_payloads"] == 0
    assert s.usage["topup_calls"] == 1 and s.usage["valid_payloads"] == 3
    assert '"hello world"' in llm.prompts[1].split("including these repeats:")[1]   # repeats are named


def test_values_are_strings_and_clipped():
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=FakeLLM([[item("a" * 5000, 123)]]), batch_size=1)
    s.next_payload()
    p = s.next_payload()
    assert all(isinstance(v, str) for v in p.values()) and len(p["username"]) == llm_strategy.MAX_VALUE_LEN


def test_api_failure_falls_back_to_baseline_mutations_and_spends_budget():
    def boom(system, user, schema):
        raise RuntimeError("rate limited")
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=boom, batch_size=5)
    s.next_payload()
    payloads = [s.next_payload() for _ in range(5)]
    assert len(payloads) == 5 and all(isinstance(p, dict) for p in payloads)
    assert s.usage["failed_calls"] == 1 and s.usage["fallback_payloads"] == 5
    assert "error" in s.transcript[0]


def test_short_batches_are_topped_up():
    llm = FakeLLM([[item("a@b.com", "x")]])
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=4)
    s.next_payload()
    got = [s.next_payload() for _ in range(4)]
    assert got[0] == {"username": "a@b.com", "query": "x"}
    assert s.usage["fallback_payloads"] == 0 and llm.calls == 2           # re-asked the LLM, not the mutator


def test_fallback_only_after_topups_are_exhausted():
    stuck = [item("alice@example.com", "hello world")] * 3              # a model that only repeats itself
    llm = FakeLLM([stuck] * (1 + llm_strategy.MAX_TOPUPS))
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=3)
    s.next_payload()
    s.next_payload()
    assert llm.calls == 1 + llm_strategy.MAX_TOPUPS and s.usage["fallback_payloads"] == 3


def test_lone_surrogates_are_made_sendable_and_counted():
    lone, pair = json.loads('"a\\ud800b"'), json.loads('"\\ud83d\\ude00"')     # as the JSON decoder yields them
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=FakeLLM([[item(lone, "ok"), item("x@y.z", pair)]]), batch_size=2)
    s.next_payload()
    p1, p2 = s.next_payload(), s.next_payload()
    assert p1["username"] == "a�b" and p2["query"] == "\U0001F600"
    for p in (p1, p2):
        str(httpx.QueryParams(p))                            # the exact call that crashed on Site B
        json.dumps(p, ensure_ascii=False).encode("utf-8")
    assert s.usage["sanitized_values"] == 1


def test_partial_rounds_never_mix_in_baseline_payloads():
    one_new_then_repeats = [[item("a@b.com", "x")]] + [[item("a@b.com", "x")]] * llm_strategy.MAX_TOPUPS
    llm = FakeLLM(one_new_then_repeats)                     # afterwards FakeLLM returns fresh payloads
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=4)
    s.next_payload()
    got = [s.next_payload() for _ in range(5)]
    assert got[0] == {"username": "a@b.com", "query": "x"}
    assert s.usage["fallback_payloads"] == 0 and s.usage["short_rounds"] == 1
    assert llm.calls == 1 + llm_strategy.MAX_TOPUPS + 1        # the short round was followed by a new LLM round


def test_budget_is_exactly_spent_with_short_rounds():
    class Trickle(FakeLLM):                                   # a model that only ever produces 1 new payload
        def __call__(self, system, user, schema):
            self.calls += 1
            return [item(f"t{self.calls}@x.com", "q")], {"input_tokens": 1, "output_tokens": 1}
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(400, json={"error": "no"}, headers={"X-Correlation-ID": "c"})))
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=Trickle(), batch_size=5)
    records = run(dict(url="http://127.0.0.1:1/x", kind="json", seed_request=SEED_REQ), s, 12, client=client)
    assert len(records) == 12 and s.usage["fallback_payloads"] == 0


def test_no_topup_after_a_refusal():
    class Refuser(FakeLLM):
        def __call__(self, system, user, schema):
            self.calls += 1
            return [], {"input_tokens": 1, "output_tokens": 1, "refusal": True}
    llm = Refuser()
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=3)
    s.next_payload()
    s.next_payload()
    assert llm.calls == 1 and s.usage["refusals"] == 1 and s.usage["fallback_payloads"] == 3


def test_surplus_payloads_are_not_marked_as_sent():
    first = [item(f"u{i}@x.com", "q") for i in range(4)]               # batch 3 asks for 4: one surplus
    second = [item("u3@x.com", "q")] + [item(f"v{i}@x.com", "q") for i in range(3)]
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=FakeLLM([first, second]), batch_size=3)
    sent = [s.next_payload() for _ in range(5)]
    assert {"username": "u3@x.com", "query": "q"} in sent                # surplus later accepted, not a duplicate
    assert s.usage["surplus_payloads"] == 2 and s.usage["duplicate_payloads"] == 0


def test_each_call_asks_for_overask_extra():
    llm = FakeLLM()
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=25)
    s.next_payload()
    s.next_payload()
    assert "Propose 30 NEW payloads" in llm.prompts[0] and s.transcript[0]["asked"] == 30


def test_token_and_latency_usage_accumulates():
    llm = FakeLLM(tokens=(1000, 200))
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=3)
    s.next_payload()
    for i in range(7):                                   # 7 payloads => 3 LLM calls
        s.observe(_rec(s.next_payload()))
    assert s.usage["calls"] == 3
    assert s.usage["input_tokens"] == 3000 and s.usage["output_tokens"] == 600 and s.usage["latency_ms"] >= 0


# ------------------------------------------------------------------ what the model is (and is not) shown
def test_prompt_contains_client_visible_feedback_only():
    llm = FakeLLM()
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=3)
    s.observe(_rec(s.next_payload(), status=400, body='{"error":"Query must look like <OPERATION>:<argument>"}',
                   depth=9, outcome="SECRET_OUTCOME", sink_reached=True, new_depth=True))
    s.next_payload()
    prompt = llm.prompts[0]
    assert "Query must look like" in prompt                      # rejection reason reaches the model
    assert "username" in prompt and "alice@example.com" in prompt
    for forbidden in ("SECRET_OUTCOME", "sink_reached", "new_depth", "depth", "SECRETWORDLISTENTRY"):
        assert forbidden not in prompt, forbidden


def test_prompt_lists_rarest_response_kinds_first():
    llm = FakeLLM()
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=2)
    s.next_payload()
    for i in range(6):
        s.observe(_rec({"username": f"x{i}", "query": "q"}, body='{"error":"COMMON rejection"}'))
    s.observe(_rec({"username": "y", "query": "z"}, status=200, body='{"result":"RAREKIND"}'))
    s.next_payload()
    table = llm.prompts[0].split("KINDS OF RESPONSE")[1].split("MOST RECENT RESULTS")[0]
    assert table.index("RAREKIND") < table.index("COMMON rejection")


def test_params_are_json_serialisable_and_declare_blindness():
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=FakeLLM(), batch_size=2)
    s.next_payload(); s.next_payload()
    p = s.params
    json.dumps(p)
    assert p["sees_wordlist"] is False and p["sees_server_ground_truth"] is False
    assert p["system_prompt"] == SYSTEM_PROMPT and p["example_prompt"] and p["transcript"][0]["accepted"] == 2


def test_end_to_end_with_core_run_spends_exactly_the_budget():
    def handler(request):
        return httpx.Response(400, json={"error": "nope"}, headers={"X-Correlation-ID": "c"})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    target = dict(url="http://127.0.0.1:1/x", kind="json", seed_request=SEED_REQ)
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=FakeLLM(), batch_size=10)
    records = run(target, s, 37, client=client)
    assert len(records) == 37 and records[0]["payload"] == SEED_REQ
    assert s.usage["calls"] == 4                         # ceil(36 / 10)


# ------------------------------------------------------------------ API client (no network)
def _client_with(handler, monkeypatch):
    monkeypatch.setattr(llm_strategy.time, "sleep", lambda s: None)
    c = AnthropicClient(api_key="test-key", model="m")
    c.http = httpx.Client(transport=httpx.MockTransport(handler))
    return c


def test_client_requires_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        AnthropicClient()


def test_client_forces_tool_call_and_parses_result(monkeypatch):
    seen = {}

    def handler(request):
        seen["headers"], seen["body"] = request.headers, json.loads(request.content)
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": "ignored"},
                        {"type": "tool_use", "name": TOOL_NAME, "id": "t", "input": {"payloads": [item("a@b.com", "x")]}}],
            "usage": {"input_tokens": 11, "output_tokens": 7}})
    c = _client_with(handler, monkeypatch)
    items, tok = c("sys", "user", build_schema(["username", "query"], 5))
    assert items == [item("a@b.com", "x")] and tok == {"input_tokens": 11, "output_tokens": 7}
    assert seen["headers"]["x-api-key"] == "test-key" and "anthropic-version" in seen["headers"]
    assert seen["body"]["tool_choice"] == {"type": "tool", "name": TOOL_NAME}
    assert seen["body"]["tools"][0]["input_schema"]["required"] == ["payloads"]
    assert "temperature" not in seen["body"]            # omitted unless explicitly configured


def test_client_retries_then_succeeds(monkeypatch):
    attempts = []

    def handler(request):
        attempts.append(1)
        if len(attempts) < 3:
            return httpx.Response(429, json={"error": "slow down"})
        return httpx.Response(200, json={"content": [{"type": "tool_use", "name": TOOL_NAME, "id": "t",
                                                     "input": {"payloads": []}}], "usage": {}})
    c = _client_with(handler, monkeypatch)
    assert c("s", "u", {})[0] == [] and len(attempts) == 3


def test_client_gives_up_after_retries(monkeypatch):
    c = _client_with(lambda r: httpx.Response(500, json={}), monkeypatch)
    with pytest.raises(RuntimeError, match="failed after"):
        c("s", "u", {})


def test_overlong_batches_are_truncated_before_validation():
    llm = FakeLLM([[item(f"u{i}@x.com", f"q{i}") for i in range(10)]])
    s = LLMStrategy(SEED_REQ, WORDS, 1, llm=llm, batch_size=3)
    s.next_payload(); s.next_payload()
    assert s.usage["proposed_payloads"] == 4                         # trimmed to what was asked (3 + 20% -> 4)
    assert s.usage["valid_payloads"] == 3 and s.usage["surplus_payloads"] == 1
