"""The opt-in 'free' payload shape (--llm-shape free). The default 'strict' shape must stay exactly the Sprint 3
pre-registered harness; 'free' lets the model omit fields and send raw JSON values, like the baseline mutator."""
import argparse

from fuzzer.llm_cli import add_llm_args, configs_from_args
from fuzzer.llm_providers import LLMConfig
from fuzzer.llm_strategy import LLMStrategy, build_schema

SEED = {"email": "a@b.co", "quantity": "2", "note": "hi"}


def _strategy(items, shape):
    calls = []

    def llm(system, user, schema):
        calls.append((user, schema))
        return items, {"input_tokens": 1, "output_tokens": 1}
    s = LLMStrategy(SEED, [], 1, llm=llm, batch_size=len(items) or 1, config=LLMConfig(shape=shape, batch_size=len(items) or 1))
    s.next_payload()                                       # calibration request
    s.observe({"payload": dict(SEED), "status": 200, "body": "ok"})
    return s, calls


def test_strict_schema_is_unchanged_and_free_adds_omit_and_raw_json():
    strict = build_schema(sorted(SEED), 5)
    item = strict["properties"]["payloads"]["items"]
    assert item["required"] == ["fields", "intent"] and set(item["properties"]) == {"fields", "intent"}
    free = build_schema(sorted(SEED), 5, free=True)["properties"]["payloads"]["items"]
    assert free["required"] == ["fields", "intent", "omit", "raw_json"]        # strict-mode compatible: all required
    assert free["properties"]["omit"]["items"]["enum"] == sorted(SEED)


def test_free_shape_omits_fields_and_decodes_raw_json():
    items = [{"fields": {"email": "x@y.co", "quantity": "10", "note": "{}"}, "intent": "i",
              "omit": ["email"], "raw_json": ["quantity", "note"]},
             {"fields": {"email": "x@y.co", "quantity": "not json", "note": "n"}, "intent": "i",
              "omit": [], "raw_json": ["quantity", "bogus_field"]}]
    s, calls = _strategy(items, "free")
    assert s.next_payload() == {"quantity": 10, "note": {}}
    assert s.next_payload() == {"email": "x@y.co", "quantity": "not json", "note": "n"}   # bad JSON stays a string
    assert (s.usage["omitted_fields"], s.usage["raw_json_values"], s.usage["bad_raw_json"]) == (1, 2, 1)
    user, schema = calls[0]
    assert "'omit'" in user and "under 300 characters" in user
    assert s.params["shape"] == "free"


def test_strict_shape_ignores_omit_and_raw_json():
    items = [{"fields": {"email": "x@y.co", "quantity": "10", "note": "{}"}, "intent": "i", "omit": ["email"],
              "raw_json": ["quantity"]}]
    s, calls = _strategy(items, "strict")
    assert s.next_payload() == {"email": "x@y.co", "quantity": "10", "note": "{}"}
    assert "every field" in calls[0][0] and "under 200 characters" in calls[0][0]


def test_shape_is_in_the_run_name_and_cli():
    assert LLMConfig(model="m").run_name() == "llm_anthropic_m"                 # v1 result files keep their names
    assert LLMConfig(model="m", shape="free").run_name() == "llm_anthropic_m_free"
    ap = argparse.ArgumentParser()
    add_llm_args(ap, multi=True)
    a = ap.parse_args(["--llm-provider", "anthropic", "--llm-model", "m", "--llm-shape", "free"])
    assert [c.shape for c in configs_from_args(a)] == ["free"]
