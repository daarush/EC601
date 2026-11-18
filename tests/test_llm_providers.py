"""Tests for the multi-provider LLM layer (no network: every HTTP call goes through httpx.MockTransport)."""
import argparse
import ast
import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest

from fuzzer import llm_providers as lp
from fuzzer.core import save
from fuzzer.llm_cli import MAX_UNCONFIRMED_CLOUD_RUNS, add_llm_args, configs_from_args, needs_confirmation, plan_text
from fuzzer.llm_providers import (AnthropicClient, LLMConfig, LLMFatalError, LocalClient, OpenAIClient,
                                  check_url, parse_payload_json, preflight, redact)
from fuzzer.llm_strategy import LLMStrategy, build_schema

KEY = "sk-test-secret-123456"
SEED_REQ = {"username": "alice@example.com", "query": "hello world"}
SCHEMA = build_schema(["username", "query"], 5)


def item(u, q, intent="probe"):
    return {"fields": {"username": u, "query": q}, "intent": intent}


def wire(client, handler, monkeypatch):
    monkeypatch.setattr(lp.time, "sleep", lambda s: None)
    client.http = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def oa_ok(items, finish="stop", prompt=11, completion=7, content=None):
    content = json.dumps({"payloads": items}) if content is None else content
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": finish}],
                                     "usage": {"prompt_tokens": prompt, "completion_tokens": completion}})


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for v in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLAMACPP_API_KEY", "ANTHROPIC_MODEL", "OPENAI_MODEL",
              "LLAMACPP_MODEL", "LLAMACPP_URL", "FUZZ_LLM_MODEL", "FUZZ_LLM_TEMPERATURE", "FUZZ_LLM_PROVIDER",
              "ANTHROPIC_PRICE_IN", "ANTHROPIC_PRICE_OUT", "OPENAI_PRICE_IN", "OPENAI_PRICE_OUT"):
        monkeypatch.delenv(v, raising=False)


# ------------------------------------------------------------------ security: where requests may go
@pytest.mark.parametrize("provider,url", [
    ("openai", "https://evil.example.com/v1/chat/completions"),
    ("openai", "http://api.openai.com/v1/chat/completions"),          # cloud must be https
    ("anthropic", "https://api.openai.com/v1/messages"),               # right host family for ANOTHER provider
    ("local", "http://192.168.1.20:8080/v1/chat/completions"),         # LAN is not this machine
    ("local", "https://example.com/v1"),
    ("local", "file:///etc/passwd"),
    ("openai", "https://user:pw@api.openai.com/v1"),                   # credentials inside the URL
])
def test_urls_outside_the_allowlist_are_refused(provider, url):
    with pytest.raises(LLMFatalError):
        check_url(provider, url)


def test_allowed_urls_pass():
    check_url("openai", "https://api.openai.com/v1/chat/completions")
    check_url("anthropic", "https://api.anthropic.com/v1/messages")
    check_url("local", "http://127.0.0.1:8080/v1/chat/completions")
    check_url("local", "http://localhost:9000/v1/chat/completions")


def test_local_client_cannot_be_pointed_at_another_machine():
    with pytest.raises(LLMFatalError):
        LocalClient(LLMConfig(provider="local", base_url="http://192.168.0.5:8080"))


def test_local_url_comes_from_env_and_is_still_checked(monkeypatch):
    monkeypatch.setenv("LLAMACPP_URL", "http://10.0.0.9:8080")
    with pytest.raises(LLMFatalError):
        LocalClient(LLMConfig(provider="local"))


def test_clients_never_follow_redirects_and_local_ignores_env_proxies():
    assert LocalClient(LLMConfig(provider="local")).http.follow_redirects is False
    assert LocalClient(LLMConfig(provider="local")).http.trust_env is False
    assert OpenAIClient(LLMConfig(provider="openai", model="m"), KEY).http.follow_redirects is False


def test_a_redirect_response_is_refused(monkeypatch):
    c = wire(OpenAIClient(LLMConfig(provider="openai", model="m"), KEY),
             lambda r: httpx.Response(302, headers={"Location": "https://evil.example.com/"}), monkeypatch)
    with pytest.raises(LLMFatalError, match="redirect"):
        c("s", "u", SCHEMA)


def test_redact_hides_keys():
    assert KEY not in redact(f"boom {KEY} boom", [KEY])
    assert "sk-abcdefghijklmnop" not in redact("token sk-abcdefghijklmnop leaked")


def test_http_4xx_is_fatal_not_retried_and_never_echoes_the_key(monkeypatch):
    attempts = []

    def handler(request):
        attempts.append(1)
        return httpx.Response(401, text=f'{{"error":"bad key {KEY}"}}')
    c = wire(OpenAIClient(LLMConfig(provider="openai", model="m"), KEY), handler, monkeypatch)
    with pytest.raises(LLMFatalError) as e:
        c("s", "u", SCHEMA)
    assert len(attempts) == 1 and KEY not in str(e.value) and "401" in str(e.value)


def test_describe_and_saved_params_contain_no_secret(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    s = LLMStrategy(SEED_REQ, [], 5, config=LLMConfig(provider="openai", model="m", temperature=0.4))
    s.next_payload()
    assert KEY not in json.dumps(s.params)


FORBIDDEN_IMPORTS = {"subprocess", "socket", "shutil", "pickle", "ctypes", "multiprocessing", "tempfile"}
FORBIDDEN_CALLS = {"eval", "exec", "compile", "open", "__import__"}
FORBIDDEN_METHODS = {"write_text", "write_bytes", "unlink", "rmdir", "mkdir", "touch", "rename", "symlink_to", "chmod"}


@pytest.mark.parametrize("module", ["llm_providers", "llm_cli", "llm_strategy"])
def test_llm_layer_cannot_run_code_or_modify_the_machine(module):
    """The model only ever produces DATA: no code execution, no process spawning, no file writes in this layer."""
    src = Path(lp.__file__).with_name(f"{module}.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            assert not {a.name.split(".")[0] for a in node.names} & FORBIDDEN_IMPORTS
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in FORBIDDEN_IMPORTS
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                assert f.id not in FORBIDDEN_CALLS, f.id
            if isinstance(f, ast.Attribute):
                assert f.attr not in FORBIDDEN_METHODS, f.attr
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
            assert node.attr in {"environ", "getenv"}, f"os.{node.attr}"


# ------------------------------------------------------------------ keys and models
def test_cloud_providers_require_a_key():
    with pytest.raises(LLMFatalError, match="OPENAI_API_KEY"):
        OpenAIClient(LLMConfig(provider="openai", model="m"))
    with pytest.raises(LLMFatalError, match="ANTHROPIC_API_KEY"):
        AnthropicClient()


def test_openai_has_no_default_model(monkeypatch):
    with pytest.raises(LLMFatalError, match="no model"):
        OpenAIClient(LLMConfig(provider="openai"), KEY)
    monkeypatch.setenv("OPENAI_MODEL", "from-env")
    assert OpenAIClient(LLMConfig(provider="openai"), KEY).model == "from-env"


def test_local_needs_no_key_and_sends_none_unless_configured(monkeypatch):
    seen = []

    def handler(request):
        seen.append(dict(request.headers))
        return oa_ok([])
    wire(LocalClient(LLMConfig(provider="local")), handler, monkeypatch)("s", "u", SCHEMA)
    c = wire(LocalClient(LLMConfig(provider="local"), "local-key-123456"), handler, monkeypatch)
    c("s", "u", SCHEMA)
    assert "authorization" not in seen[0] and seen[1]["authorization"] == "Bearer local-key-123456"


# ------------------------------------------------------------------ request shapes per provider
def test_openai_request_shape_and_dropped_params(monkeypatch):
    seen = {}

    def handler(request):
        seen["h"], seen["b"] = request.headers, json.loads(request.content)
        return oa_ok([item("a@b.com", "x")])
    cfg = LLMConfig(provider="openai", model="m", temperature=0.3, top_p=0.9, top_k=40, llm_seed=7)
    c = wire(OpenAIClient(cfg, KEY), handler, monkeypatch)
    items, tok = c("sys", "user", SCHEMA)
    b = seen["b"]
    assert items == [item("a@b.com", "x")] and tok == {"input_tokens": 11, "output_tokens": 7}
    assert seen["h"]["authorization"] == f"Bearer {KEY}"
    assert b["temperature"] == 0.3 and b["top_p"] == 0.9 and b["seed"] == 7
    assert "top_k" not in b and c.describe()["dropped_params"] == ["top_k"]
    assert b["response_format"]["json_schema"]["strict"] is True
    assert "maxItems" not in json.dumps(b["response_format"])            # strict mode rejects it
    assert "max_completion_tokens" in b and "max_tokens" not in b
    assert KEY not in json.dumps(c.describe())


def test_anthropic_sampling_params_are_forwarded(monkeypatch):
    seen = {}

    def handler(request):
        seen["b"] = json.loads(request.content)
        return httpx.Response(200, json={"content": [{"type": "tool_use", "name": "submit_payloads", "id": "t",
                                                     "input": {"payloads": []}}], "usage": {}})
    cfg = LLMConfig(provider="anthropic", model="m", temperature=0.5, top_p=0.8, top_k=30, min_p=0.1)
    c = wire(AnthropicClient(config=cfg, api_key=KEY), handler, monkeypatch)
    c("s", "u", SCHEMA)
    assert seen["b"]["temperature"] == 0.5 and seen["b"]["top_p"] == 0.8 and seen["b"]["top_k"] == 30
    assert "min_p" not in seen["b"] and c.describe()["dropped_params"] == ["min_p"]


def test_local_request_shape_and_think_blocks(monkeypatch):
    seen = {}
    payloads = [item("a@b.com", "x")]

    def handler(request):
        seen["b"] = json.loads(request.content)
        return oa_ok(None, content="<think>let me reason</think>\n" + json.dumps({"payloads": payloads}))
    cfg = LLMConfig(provider="local", temperature=0.7, top_k=20, min_p=0.05, top_p=0.95, llm_seed=3, thinking=False)
    c = wire(LocalClient(cfg), handler, monkeypatch)
    items, _ = c("sys", "user", SCHEMA)
    b = seen["b"]
    assert items == payloads
    assert (b["top_k"], b["min_p"], b["seed"], b["temperature"], b["top_p"]) == (20, 0.05, 3, 0.7, 0.95)
    assert b["chat_template_kwargs"] == {"enable_thinking": False} and b["stream"] is False
    assert "maxItems" in json.dumps(b["response_format"])               # llama.cpp grammar supports it


def test_openai_refusal_is_reported(monkeypatch):
    c = wire(OpenAIClient(LLMConfig(provider="openai", model="m"), KEY),
             lambda r: httpx.Response(200, json={"choices": [{"message": {"refusal": "I can't help"}}],
                                                 "usage": {"prompt_tokens": 5, "completion_tokens": 2}}), monkeypatch)
    items, tok = c("s", "u", SCHEMA)
    assert items == [] and tok["refusal"] is True


def test_unparsable_output_is_retried_and_all_tokens_are_counted(monkeypatch):
    n = []

    def handler(request):
        n.append(1)
        return oa_ok([item("a@b.com", "x")]) if len(n) == 3 else oa_ok(None, content="not json at all")
    c = wire(OpenAIClient(LLMConfig(provider="openai", model="m"), KEY), handler, monkeypatch)
    items, tok = c("s", "u", SCHEMA)
    assert items and tok == {"input_tokens": 33, "output_tokens": 21, "retries": 2}


def test_truncated_output_is_not_accepted(monkeypatch):
    c = wire(OpenAIClient(LLMConfig(provider="openai", model="m"), KEY),
             lambda r: oa_ok([], finish="length"), monkeypatch)
    with pytest.raises(RuntimeError, match="failed after"):
        c("s", "u", SCHEMA)


def test_rate_limit_is_retried(monkeypatch):
    n = []

    def handler(request):
        n.append(1)
        return httpx.Response(429, json={}) if len(n) < 3 else oa_ok([])
    c = wire(LocalClient(LLMConfig(provider="local")), handler, monkeypatch)
    assert c("s", "u", SCHEMA)[0] == [] and len(n) == 3


def test_parse_payload_json_variants():
    assert parse_payload_json('{"payloads": [1]}') == [1]
    assert parse_payload_json("[1, 2]") == [1, 2]
    assert parse_payload_json('Sure! {"payloads": [3]} done') == [3]
    with pytest.raises(ValueError):
        parse_payload_json("no json")
    with pytest.raises(ValueError):
        parse_payload_json('{"other": 1}')


# ------------------------------------------------------------------ config, naming, validation
def test_unsupported_knobs_are_dropped_per_provider():
    cfg, dropped = LLMConfig(provider="openai", model="m", top_k=5, min_p=0.1, thinking=True).normalised()
    assert set(dropped) == {"top_k", "min_p", "thinking"} and cfg.top_k is None and cfg.thinking is None
    cfg, dropped = LLMConfig(provider="local", top_k=5, min_p=0.1, thinking=True).normalised()
    assert dropped == [] and cfg.top_k == 5


def test_run_names_separate_configs_and_are_filename_safe():
    base = LLMConfig(provider="openai", model="GPT Test/1")
    names = {c.run_name() for c in (
        base, LLMConfig(provider="openai", model="GPT Test/1", temperature=0.7),
        LLMConfig(provider="openai", model="GPT Test/1", feedback=False),
        LLMConfig(provider="openai", model="GPT Test/1", batch_size=50),
        LLMConfig(provider="local"), LLMConfig(provider="local", thinking=False, top_k=40, min_p=0.05))}
    assert len(names) == 6
    assert all(re.fullmatch(r"[A-Za-z0-9._\-]+", n) and n.startswith("llm_") for n in names)
    # a knob the provider ignores must not create a "different" config
    assert base.run_name() == LLMConfig(provider="openai", model="GPT Test/1", top_k=40).run_name()


def test_validation_errors():
    with pytest.raises(LLMFatalError):
        LLMConfig(provider="anthropic", temperature=1.5).validate()
    LLMConfig(provider="openai", model="m", temperature=1.5).validate()
    for bad in (dict(top_p=0.0), dict(top_k=0), dict(min_p=2.0), dict(batch_size=0), dict(provider="bogus")):
        with pytest.raises(LLMFatalError):
            LLMConfig(**{"provider": "local", **bad}).validate()
    with pytest.raises(LLMFatalError):
        LLMConfig(provider="openai", model="m", base_url="http://127.0.0.1:8080").validate()


def test_max_tokens_scales_with_batch_size():
    assert LLMConfig(provider="anthropic", batch_size=25).resolved_max_tokens() == 5000
    assert LLMConfig(provider="anthropic", batch_size=5).resolved_max_tokens() == 4096
    assert LLMConfig(provider="local", batch_size=5).resolved_max_tokens() == 8192
    assert LLMConfig(provider="local", max_tokens=1234).resolved_max_tokens() == 1234


# ------------------------------------------------------------------ CLI: grids, dedupe, cost guard
def _parse(argv, multi):
    p = argparse.ArgumentParser()
    add_llm_args(p, multi=multi)
    return p.parse_args(argv)


def test_grid_expands_and_collapses_identical_effective_configs(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test")
    a = _parse(["--llm-provider", "openai", "local", "--llm-temperature", "0", "0.7", "--llm-top-k", "20", "40"], True)
    names = [c.run_name() for c in configs_from_args(a)]
    assert len(names) == len(set(names)) == 2 + 4          # openai ignores top-k (2 temps); local keeps all 4


def test_single_run_parser_takes_one_value_and_defaults():
    cfgs = configs_from_args(_parse(["--llm-provider", "local", "--llm-temperature", "0.2"], False))
    assert len(cfgs) == 1 and cfgs[0].temperature == 0.2 and cfgs[0].feedback is True and cfgs[0].batch_size == 25
    assert configs_from_args(_parse([], False))[0].provider == "anthropic"


def test_flags_map_to_config(monkeypatch):
    a = _parse(["--llm-provider", "local", "--llm-feedback", "off", "--llm-thinking", "off", "--llm-seed", "9",
                "--llm-batch-size", "10", "--llm-tag", "pilot", "--llm-price-in", "3", "--llm-price-out", "15"], False)
    c = configs_from_args(a)[0]
    assert (c.feedback, c.thinking, c.llm_seed, c.batch_size, c.tag, c.price_in, c.price_out) == \
           (False, False, 9, 10, "pilot", 3.0, 15.0)
    assert c.run_name().endswith("nofb_nothink_b10_pilot")


def test_model_flag_with_several_providers_is_rejected():
    with pytest.raises(LLMFatalError):
        configs_from_args(_parse(["--llm-provider", "openai", "local", "--llm-model", "x"], True))


def test_plan_and_cost_guard():
    cfgs = [LLMConfig(provider="openai", model="m"), LLMConfig(provider="local")]
    text, runs = plan_text(cfgs, n_targets=3, n_seeds=5, budget=1000)
    assert runs == 30 and "40 LLM calls per run" in text.replace("~", "")
    assert needs_confirmation(cfgs, runs) is True
    assert needs_confirmation(cfgs, MAX_UNCONFIRMED_CLOUD_RUNS) is False         # small sweeps need no --yes
    assert needs_confirmation([LLMConfig(provider="local")], 500) is False        # local costs no money


def test_preflight(monkeypatch):
    with pytest.raises(LLMFatalError, match="OPENAI_API_KEY"):
        preflight(LLMConfig(provider="openai", model="m"))
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    preflight(LLMConfig(provider="openai", model="m"))                            # no network for cloud providers
    monkeypatch.setattr(lp.httpx, "get", lambda *a, **k: httpx.Response(200, json={"status": "ok"}))
    preflight(LLMConfig(provider="local"))
    monkeypatch.setattr(lp.httpx, "get", lambda *a, **k: httpx.Response(503))
    with pytest.raises(LLMFatalError, match="not ready"):
        preflight(LLMConfig(provider="local"))

    def down(*a, **k):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(lp.httpx, "get", down)
    with pytest.raises(LLMFatalError, match="llama-server"):
        preflight(LLMConfig(provider="local"))


# ------------------------------------------------------------------ strategy-level behaviour
class FakeLLM:
    model = "fake"

    def __init__(self, tok=None, items=None):
        self.prompts, self.tok, self.items = [], tok or {"input_tokens": 10, "output_tokens": 5}, items

    def __call__(self, system, user, schema):
        self.prompts.append(user)
        n = len(self.prompts)
        items = self.items if self.items is not None else [item(f"u{n}_{i}@x.com", f"q{n}_{i}") for i in range(50)]
        return items, dict(self.tok)


def _rec(payload, status=400, body="rejected"):
    return dict(status=status, body=body, payload=payload, client_interesting=False)


def test_strategy_name_and_sampling_seed_come_from_config_and_run_seed(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    cfg = LLMConfig(provider="openai", model="m", temperature=0.4)
    s = LLMStrategy(SEED_REQ, [], 5, config=cfg)
    assert s.name == "llm_openai_m_t0.4" == cfg.run_name()
    assert s.llm.cfg.llm_seed == 5 and s.params["client"]["sampling_sent"]["seed"] == 5
    fixed = LLMStrategy(SEED_REQ, [], 5, config=LLMConfig(provider="openai", model="m", llm_seed=99))
    assert fixed.llm.cfg.llm_seed == 99
    assert LLMStrategy(SEED_REQ, [], 1, llm=FakeLLM()).name == "llm"              # legacy / injected client


def test_no_feedback_control_hides_every_response_after_the_example():
    def prompt_for(feedback):
        llm = FakeLLM()
        s = LLMStrategy(SEED_REQ, [], 1, llm=llm, config=LLMConfig(batch_size=3, feedback=feedback))
        s.observe(_rec(s.next_payload(), status=200, body="EXAMPLE_OK"))
        s.observe(_rec({"username": "x", "query": "y"}, body="SECRET_REJECTION_TEXT"))
        s.next_payload()
        return llm.prompts[0]
    on, off = prompt_for(True), prompt_for(False)
    assert "SECRET_REJECTION_TEXT" in on and "KINDS OF RESPONSE" in on
    assert "SECRET_REJECTION_TEXT" not in off and "KINDS OF RESPONSE" not in off
    assert "EXAMPLE_OK" in off and "PAYLOADS ALREADY SENT" in off
    assert LLMConfig(feedback=False).run_name().endswith("nofb")


# ------------------------------------------------------------------ model discovery ('auto')
ANTHROPIC_LIST = [
    {"id": "claude-opus-5-5", "display_name": "Opus", "created_at": "2026-06-01T00:00:00Z"},
    {"id": "claude-haiku-5-5", "display_name": "Haiku", "created_at": "2026-06-01T00:00:00Z"},
    {"id": "claude-haiku-4-5-20251001", "display_name": "Old Haiku", "created_at": "2025-10-01T00:00:00Z"},
]
OPENAI_LIST = [
    {"id": "gpt-x-mini", "created": 300}, {"id": "gpt-x-mini-2026-01-01", "created": 400},
    {"id": "gpt-x", "created": 300}, {"id": "gpt-old-mini", "created": 100},
    {"id": "gpt-x-mini-tts", "created": 500}, {"id": "text-embedding-3-large", "created": 600},
    {"id": "gpt-x-realtime", "created": 700}, {"id": "dall-e-3", "created": 800},
]


def _list_client(provider, pages, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=pages.pop(0))
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_list_models_paginates_anthropic_and_sends_the_right_headers(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    seen = []
    pages = [{"data": ANTHROPIC_LIST[:2], "has_more": True, "last_id": "claude-haiku-5-5"},
             {"data": ANTHROPIC_LIST[2:], "has_more": False}]
    models = lp.list_models("anthropic", http=_list_client("anthropic", pages, seen))
    assert [m["id"] for m in models] == [m["id"] for m in ANTHROPIC_LIST]
    assert seen[0].headers["x-api-key"] == KEY and "after_id=claude-haiku-5-5" in str(seen[1].url)
    assert seen[0].url.host == "api.anthropic.com"


def test_list_models_errors_are_fatal_and_redacted(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401, text=f"bad key {KEY}")))
    with pytest.raises(LLMFatalError) as e:
        lp.list_models("openai", http=c)
    assert KEY not in str(e.value) and "401" in str(e.value)
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(LLMFatalError, match="OPENAI_API_KEY"):
        lp.list_models("openai")
    with pytest.raises(LLMFatalError):
        lp.list_models("local")


def test_pick_model_prefers_newest_cheap_undated_chat_model():
    a = [dict(id=m["id"], name="", created=m["created_at"]) for m in ANTHROPIC_LIST]
    o = [dict(id=m["id"], name="", created=m["created"]) for m in OPENAI_LIST]
    assert lp.pick_model("anthropic", a) == "claude-haiku-5-5"
    assert lp.pick_model("openai", o) == "gpt-x-mini"            # not the dated snapshot, not tts/realtime/embedding
    assert lp.pick_model("openai", [dict(id="gpt-x", created=1)]) == "gpt-x"   # no mini tier: newest chat model
    with pytest.raises(LLMFatalError):
        lp.pick_model("openai", [dict(id="dall-e-3", created=1)])


def test_auto_is_resolved_once_and_recorded_as_the_real_model(monkeypatch):
    calls = []

    def fake_list(provider, http=None):
        calls.append(provider)
        return [dict(id="gpt-x-mini", name="", created=1)]
    monkeypatch.setattr(lp, "list_models", fake_list)
    monkeypatch.setenv("OPENAI_MODEL", "auto")
    cfgs = configs_from_args(_parse(["--llm-provider", "openai", "--llm-temperature", "0", "0.5"], True))
    assert [c.model for c in cfgs] == ["gpt-x-mini", "gpt-x-mini"] and calls == ["openai"]
    assert all("auto" not in c.run_name() for c in cfgs)
    assert lp.resolve_auto(LLMConfig(provider="openai", model="pinned")).model == "pinned"   # explicit id untouched
    assert lp.resolve_auto(LLMConfig(provider="local", model="auto")).model == "auto"        # local: just a label


def test_strategy_never_sends_the_literal_auto(monkeypatch):
    monkeypatch.setattr(lp, "list_models", lambda p, http=None: [dict(id="claude-haiku-5-5", name="", created="1")])
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("ANTHROPIC_MODEL", "auto")
    s = LLMStrategy(SEED_REQ, [], 1, config=LLMConfig(provider="anthropic"))
    assert s.llm.model == "claude-haiku-5-5" and s.name == "llm_anthropic_claude-haiku-5-5"


def test_llm_models_command_lists_and_marks_the_pick(monkeypatch, capsys):
    from fuzzer.__main__ import main
    monkeypatch.setattr(lp, "load_env", lambda *a, **k: None)
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setattr(lp, "list_models", lambda p, http=None: [dict(id=m["id"], name="", created=m["created"])
                                                                  for m in OPENAI_LIST])
    main(["llm-models"])
    out = capsys.readouterr().out
    assert "* gpt-x-mini\n" in out and "dall-e" not in out and "embedding" not in out and KEY not in out
    assert "anthropic" not in out                                             # no Anthropic key -> not listed


# ------------------------------------------------------------------ cost / token metrics
def test_anthropic_truncated_or_missing_tool_call_is_a_failed_call_not_an_empty_batch(monkeypatch):
    for body in ({"stop_reason": "max_tokens", "content": [{"type": "tool_use", "name": "submit_payloads",
                                                            "input": {"payloads": [item("a", "b")]}}]},
                 {"stop_reason": "end_turn", "content": [{"type": "text", "text": "no tool"}]}):
        c = wire(AnthropicClient(config=LLMConfig(provider="anthropic", model="m"), api_key=KEY),
                 lambda r, b=body: httpx.Response(200, json={**b, "usage": {"input_tokens": 5, "output_tokens": 5}}),
                 monkeypatch)
        with pytest.raises(RuntimeError, match="failed after"):
            c("s", "u", SCHEMA)


@pytest.mark.parametrize("tool_input", [
    {"payloads": json.dumps([{"fields": {"username": "a", "query": "b"}, "intent": "i"}])},   # array as a string
    {"payloads": json.dumps({"payloads": [{"fields": {"username": "a", "query": "b"}, "intent": "i"}]})},
    [{"fields": {"username": "a", "query": "b"}, "intent": "i"}],                            # bare list
])
def test_anthropic_tolerates_stringified_or_bare_payload_lists(monkeypatch, tool_input):
    body = {"stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1},
            "content": [{"type": "tool_use", "name": "submit_payloads", "input": tool_input}]}
    c = wire(AnthropicClient(config=LLMConfig(provider="anthropic", model="m"), api_key=KEY),
             lambda r: httpx.Response(200, json=body), monkeypatch)
    items, _ = c("s", "u", SCHEMA)
    assert items == [{"fields": {"username": "a", "query": "b"}, "intent": "i"}]


def test_salvage_recovers_payloads_from_a_broken_string():
    good1 = '{"fields": {"q": "1\' OR \'1\'=\'1", "limit": "10"}, "intent": "sqli"}'
    broken = '{"fields": {"q": "a\\x" "bad", "limit": "1"}, "intent": "oops"}'        # invalid JSON object
    good2 = '{"fields": {"q": "line1\nline2", "limit": "5"}, "intent": "raw newline"}'   # raw newline in string
    text = "[" + ", ".join([good1, broken, good2]) + "]"
    with pytest.raises(ValueError):
        json.loads(text)                                                    # the whole string is not valid JSON
    items = lp.salvage_items(text)
    assert [it["intent"] for it in items] == ["sqli", "raw newline"]
    assert lp.salvage_items("not json at all") is None
    assert lp.salvage_items("[]") == []


def test_anthropic_uses_salvaged_items_from_a_malformed_string(monkeypatch):
    s = '[{"fields": {"username": "a", "query": "b"}, "intent": "i"}, {"fields": {"username": "x" "y"}}]'
    body = {"stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1},
            "content": [{"type": "tool_use", "name": "submit_payloads", "input": {"payloads": s}}]}
    c = wire(AnthropicClient(config=LLMConfig(provider="anthropic", model="m"), api_key=KEY),
             lambda r: httpx.Response(200, json=body), monkeypatch)
    items, _ = c("s", "u", SCHEMA)
    assert items == [{"fields": {"username": "a", "query": "b"}, "intent": "i"}]


def test_anthropic_bad_shape_error_names_the_shape(monkeypatch):
    body = {"stop_reason": "tool_use", "usage": {},
            "content": [{"type": "tool_use", "name": "submit_payloads", "input": {"items": []}}]}
    c = wire(AnthropicClient(config=LLMConfig(provider="anthropic", model="m", retries=1), api_key=KEY),
             lambda r: httpx.Response(200, json=body), monkeypatch)
    with pytest.raises(RuntimeError, match="items"):
        c("s", "u", SCHEMA)


def test_reasoning_cached_and_server_timing_tokens_are_reported(monkeypatch):
    resp = {"choices": [{"message": {"content": json.dumps({"payloads": []})}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 40,
                      "completion_tokens_details": {"reasoning_tokens": 30},
                      "prompt_tokens_details": {"cached_tokens": 64}},
            "timings": {"prompt_ms": 50.0, "predicted_ms": 2000.0}}
    c = wire(LocalClient(LLMConfig(provider="local")), lambda r: httpx.Response(200, json=resp), monkeypatch)
    _, tok = c("s", "u", SCHEMA)
    assert tok == {"input_tokens": 100, "output_tokens": 40, "reasoning_tokens": 30, "cached_input_tokens": 64,
                   "server_prompt_ms": 50.0, "server_gen_ms": 2000.0}


def test_prices_come_from_env_for_cloud_only_and_flags_win(monkeypatch):
    monkeypatch.setenv("OPENAI_PRICE_IN", "2.5")
    monkeypatch.setenv("OPENAI_PRICE_OUT", "10")
    assert LLMConfig(provider="openai", model="m").resolved_prices() == (2.5, 10.0)
    assert LLMConfig(provider="openai", model="m", price_in=1.0).resolved_prices() == (1.0, 10.0)
    assert LLMConfig(provider="anthropic").resolved_prices() == (None, None)
    assert LLMConfig(provider="local").resolved_prices() == (None, None)
    monkeypatch.setenv("OPENAI_PRICE_IN", "cheap")
    with pytest.raises(LLMFatalError):
        LLMConfig(provider="openai", model="m").resolved_prices()


def test_local_runs_report_tokens_and_time_but_no_dollars():
    llm = FakeLLM(tok={"input_tokens": 1000, "output_tokens": 200, "server_gen_ms": 4000.0})
    s = LLMStrategy(SEED_REQ, [], 1, llm=llm, config=LLMConfig(provider="local", batch_size=5))
    for _ in range(11):
        s.observe(_rec(s.next_payload()))
    m = s.metrics()
    assert s.usage["cost_usd"] is None and m["cost_usd"] is None and m["cost_per_1k_requests_usd"] is None
    assert m["total_tokens"] == 2400 and m["tokens_per_request"] == 240.0       # 2 calls, 10 LLM requests
    assert m["server_gen_tokens_per_s"] == 50.0 and m["acceptance_rate"] == 1.0  # overlong batches trimmed first
    assert m["latency_ms_p95"] is not None and m["run_wall_s"] is not None
    json.dumps(s.params)


def test_priced_runs_report_cost_per_unit():
    llm = FakeLLM(tok={"input_tokens": 1_000_000, "output_tokens": 100_000})
    s = LLMStrategy(SEED_REQ, [], 1, llm=llm, config=LLMConfig(batch_size=5, price_in=3.0, price_out=15.0))
    for _ in range(6):
        s.observe(_rec(s.next_payload()))
    m = s.metrics()
    assert m["cost_usd"] == pytest.approx(4.5) and m["cost_per_call_usd"] == pytest.approx(4.5)
    assert m["cost_per_1k_requests_usd"] == pytest.approx(900.0)                  # $4.50 over 5 LLM requests
    assert s.transcript[0]["cost_usd"] == pytest.approx(4.5)


def test_compare_reports_llm_costs_without_crashing_on_unpriced_runs(tmp_path, capsys):
    def write(strategy, wordlist, seed, outcomes, params=None):
        recs = [{"i": i, "outcome": o} for i, o in enumerate(outcomes)]
        summ = dict(distinct_outcomes=len(set(outcomes)), first_interesting=None, sink_hits=0, interesting_total=0,
                    status_counts={"400": len(outcomes)})
        meta = dict(target="shop", strategy=strategy, seed=seed, budget=len(outcomes), wordlist=wordlist)
        if params:
            meta["params"] = params
        (tmp_path / f"run_shop_{strategy}_{wordlist}_s{seed}.json").write_text(
            json.dumps({"meta": meta, "summary": summ, "records": recs}))
    for seed in (1, 2):
        write("baseline", "mini", seed, ["a", "b"])
        write("ml", "mini", seed, ["a", "b", "c"])
        write("llm_local_local", "none", seed, ["a", "sqli_error"],
              {"usage": {"calls": 2, "input_tokens": 900, "output_tokens": 100, "cost_usd": None},
               "metrics": {"total_tokens": 1000, "tokens_per_request": 1.0}})
        write("llm_openai_m", "none", seed, ["a", "b", "c", "d"],
              {"usage": {"calls": 2, "input_tokens": 900, "output_tokens": 100, "cost_usd": 0.02},
               "metrics": {"total_tokens": 1000, "cost_per_1k_requests_usd": 0.5}})
    cells, usage, rows = cs.load(tmp_path)
    cs.head_to_head(cells)
    cs.llm_cost_table(usage)
    out = capsys.readouterr().out
    h2h = out.split("HEAD-TO-HEAD")[1].split("LLM COST")[0]
    assert h2h.count("A12=") == 6                                               # 4 strategies -> 6 pairs
    assert "llm_openai_m" in h2h and "ml " in h2h
    assert "not priced" in out and "ALL RUNS=0.04" in out and "ALL RUNS total=2,000" in out
    assert "per planted-bug hit=no hits" in out
    assert len({tuple(r) for r in rows}) == 1                                     # identical CSV columns on every row
    local = [r for r in rows if r["strategy"] == "llm_local_local"][0]
    assert local["llm_cost_usd"] is None and local["tokens_per_outcome"] == 500.0


def test_refusals_retries_and_cost_are_accounted():
    llm = FakeLLM(tok={"input_tokens": 1000, "output_tokens": 500, "refusal": True, "retries": 1}, items=[])
    cfg = LLMConfig(batch_size=2, price_in=3.0, price_out=15.0)
    s = LLMStrategy(SEED_REQ, [], 1, llm=llm, config=cfg)
    s.next_payload()
    s.next_payload()
    u = s.usage
    assert u["refusals"] == 1 and u["retries"] == 1 and u["fallback_payloads"] == 2
    assert u["cost_usd"] == pytest.approx((1000 * 3 + 500 * 15) / 1e6)


def test_fatal_errors_are_not_masked_by_the_fallback():
    def fatal(system, user, schema):
        raise LLMFatalError("HTTP 401")
    s = LLMStrategy(SEED_REQ, [], 1, llm=fatal, batch_size=3)
    s.next_payload()
    with pytest.raises(LLMFatalError):
        s.next_payload()


def test_run_aborts_after_consecutive_failed_calls():
    def down(system, user, schema):
        raise RuntimeError("server down")
    s = LLMStrategy(SEED_REQ, [], 1, llm=down, batch_size=1)
    s.next_payload()
    s.next_payload()                                  # failed call 1 -> fallback payload
    s.next_payload()                                  # failed call 2 -> fallback payload
    with pytest.raises(LLMFatalError, match="in a row"):
        s.next_payload()                              # failed call 3 -> abort


def test_a_successful_call_resets_the_failure_counter():
    calls = []

    def flaky(system, user, schema):
        calls.append(1)
        if len(calls) % 2:
            raise RuntimeError("blip")
        return [item(f"u{len(calls)}@x.com", "q")], {"input_tokens": 1, "output_tokens": 1}
    s = LLMStrategy(SEED_REQ, [], 1, llm=flaky, batch_size=1)
    s.next_payload()
    for _ in range(10):
        s.next_payload()                              # never raises: failures are never 3 in a row
    assert s.usage["failed_calls"] >= 3


# ------------------------------------------------------------------ llm-check command
def test_llm_check_command_reports_latency_and_tokens(monkeypatch, capsys):
    from fuzzer.__main__ import main
    monkeypatch.setattr(lp, "load_env", lambda *a, **k: None)           # never read the real .env in tests
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    real = httpx.Client
    handler = lambda request: oa_ok([{"fields": {"q": "a"}, "intent": "i"}, {"fields": {"q": "b"}, "intent": "i"}])
    monkeypatch.setattr(lp.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    main(["llm-check", "--llm-provider", "openai", "--llm-model", "m", "--llm-temperature", "0.2", "--llm-top-k", "5"])
    out = capsys.readouterr().out
    assert "[OK] openai / m @ api.openai.com" in out and "payloads returned 2" in out
    assert "ignored (unsupported): ['top_k']" in out and KEY not in out


# ------------------------------------------------------------------ run_matrix + compare integration
_spec = importlib.util.spec_from_file_location(
    "run_matrix", Path(__file__).resolve().parent.parent / "scripts" / "run_matrix.py")
rm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rm)

_cspec = importlib.util.spec_from_file_location(
    "compare_strategies", Path(__file__).resolve().parent.parent / "scripts" / "compare_strategies.py")
cs = importlib.util.module_from_spec(_cspec)
_cspec.loader.exec_module(cs)


def test_matrix_jobs_give_each_llm_config_its_own_result_name(tmp_path):
    c1, c2 = LLMConfig(provider="local"), LLMConfig(provider="local", temperature=0.7)
    jobs = list(rm.jobs(["baseline", "llm"], ["shop"], [c1, c2]))
    llm_jobs = [j for j in jobs if j[1] == "llm"]
    assert [j[2] for j in llm_jobs] == [c1.run_name(), c2.run_name()]
    assert all(j[3] == "none" and j[4] == [] for j in llm_jobs) and llm_jobs[0][5] == {"config": c1}
    assert all(j[2] == "baseline" for j in jobs if j[1] == "baseline")
    rec = [dict(i=0, interesting=False, depth=1, sink_reached=False, outcome="x", status=400)]
    written = save(rec, "shop", c2.run_name(), 3, 1, wordlist="none", out_dir=tmp_path)
    assert written == rm.run_path(tmp_path, "shop", c2.run_name(), "none", 3, 1)        # --resume finds it


def test_run_with_retry_passes_the_llm_config(monkeypatch):
    got = {}

    class Strat:
        name = "llm"

    def fake_load(name):
        def make(seed_request, words, seed, **kw):
            got.update(kw)
            return Strat()
        return make
    monkeypatch.setattr(rm, "load_strategy", fake_load)
    monkeypatch.setattr(rm, "run", lambda t, s, b: ["r"])
    cfg = LLMConfig(provider="local")
    rm.run_with_retry("llm", {"seed_request": {}}, [], 1, 10, {"config": cfg})
    assert got == {"config": cfg}


def test_compare_treats_every_llm_run_name_as_its_own_variant(tmp_path):
    def write(strategy, wordlist, seed, outcomes, params=None):
        recs = [{"i": i, "outcome": o} for i, o in enumerate(outcomes)]
        summ = dict(distinct_outcomes=len(set(outcomes)), first_interesting=None, sink_hits=0, interesting_total=0,
                    status_counts={"400": len(outcomes)})
        meta = dict(target="shop", strategy=strategy, seed=seed, budget=len(outcomes), wordlist=wordlist)
        if params:
            meta["params"] = params
        (tmp_path / f"run_shop_{strategy}_{wordlist}_s{seed}.json").write_text(
            json.dumps({"meta": meta, "summary": summ, "records": recs}))
    write("baseline", "mini", 1, ["a", "b"])
    write("llm_openai_m", "none", 1, ["a", "b", "c"], {"usage": {"calls": 2, "cost_usd": 0.5}})
    write("llm_local_local_t0.7", "none", 1, ["a", "c", "c"], {"usage": {"calls": 4}})
    cells, usage, _ = cs.load(tmp_path)
    assert set(cells) == {("shop", "mini")}                                   # the "none" pseudo-cell is folded in
    assert cs.compared(cells[("shop", "mini")]) == ["llm_local_local_t0.7", "llm_openai_m"]
    assert set(usage) == {("shop", "llm_openai_m"), ("shop", "llm_local_local_t0.7")}
