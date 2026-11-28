"""Regression tests for the Sprint 3 Site B/C hang and the lone-surrogate crash.

* A runaway injected query (unbounded WITH RECURSIVE, randomblob(1e9)) used to run forever on the shared SQLite
  connection, so every later request hung until the server was restarted. It must now be aborted quickly and the
  server must keep answering.
* A lone UTF-16 surrogate in any payload used to crash httpx while building the request (UnicodeEncodeError),
  killing the whole matrix. fuzzer.core must make every payload sendable.
* A target that stops answering must abort the run (TargetHungError) instead of producing a saved run of timeouts.
"""
import importlib.util
import json
import time
from pathlib import Path

import httpx
import pytest

import targets.vuln_site.app as site_b
from fuzzer.core import TargetHungError, http_safe, run
from fuzzer.targets import TARGETS

_APP = Path(__file__).resolve().parent.parent / "targets" / "shop_site" / "app.py"
_spec = importlib.util.spec_from_file_location("shop_site_app_guard", _APP)
site_c = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(site_c)

RUNAWAY = "(WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT count(*) FROM c)"


@pytest.fixture
def b(tmp_path, monkeypatch):
    monkeypatch.setattr(site_b, "LOG_FILE", tmp_path / "b.jsonl")
    return site_b.app.test_client()


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(site_c, "LOG_FILE", tmp_path / "c.jsonl")
    return site_c.app.test_client()


def timed(fn):
    t0 = time.monotonic()
    r = fn()
    return r, time.monotonic() - t0


@pytest.mark.parametrize("q", [f"widget' AND {RUNAWAY}>0--",
                               "widget' AND (SELECT randomblob(1000000000)) IS NOT NULL--"])
def test_site_b_runaway_query_is_aborted_and_server_recovers(b, q):
    r, dt = timed(lambda: b.get("/search", query_string={"q": q, "limit": "10"}))
    assert r.status_code == 500 and dt < 3
    assert "sqlite3." in r.get_json()["error"]
    ok = b.get("/search", query_string={"q": "widget", "limit": "10"})
    assert ok.status_code == 200 and ok.get_json()["rows"][0][1] == "widget"


@pytest.mark.parametrize("note", [f"x'||{RUNAWAY}||'", "x'||(SELECT randomblob(1000000000))||'"])
def test_site_c_runaway_query_is_aborted_and_server_recovers(c, note):
    seed = dict(TARGETS["shop"]["seed_request"])
    r, dt = timed(lambda: c.post("/checkout", json=dict(seed, note=note)))
    assert r.status_code == 500 and dt < 3
    outcome = json.loads(site_c.LOG_FILE.read_text().splitlines()[-1])["outcome"]
    assert outcome == "sqli_error"                          # same label as any other SQL error at the sink
    assert c.post("/checkout", json=seed).status_code == 200
    assert not site_c.DB.in_transaction


def test_http_safe_handles_lone_surrogates_and_leaves_everything_else_alone():
    assert http_safe({"a": "x\ud800y"}) == {"a": "x�y"}
    assert http_safe({"a": "😀"}) == {"a": "\U0001F600"}      # valid pair -> the real character
    normal = {"a": "hello", "b": None, "c": 3.14, "d": [], "e": {}, "f": "😀\x00"}
    assert http_safe(normal) == normal
    json.dumps(http_safe({"a": ["\udfff", {"k": "\ud800"}]}), ensure_ascii=False).encode("utf-8")


class _OneShot:
    name = "oneshot"

    def __init__(self, payloads):
        self.payloads = list(payloads)

    def next_payload(self):
        return self.payloads.pop(0) if self.payloads else {"q": "ok"}

    def observe(self, rec):
        pass


def test_run_survives_a_lone_surrogate_payload():
    seen = []

    def handler(req):
        seen.append(req.content)
        return httpx.Response(200, json={}, headers={"X-Correlation-ID": "x"})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    t = dict(url="http://127.0.0.1:1/x", kind="json")
    recs = run(t, _OneShot([{"q": "a\ud800b"}]), 2, client=client)
    assert [r["status"] for r in recs] == [200, 200]
    assert recs[0]["payload"] == {"q": "a�b"}           # the record shows what was actually sent


def test_run_aborts_when_the_target_hangs():
    def handler(req):
        raise httpx.ReadTimeout("timed out", request=req)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    t = dict(url="http://127.0.0.1:1/x", kind="json")
    with pytest.raises(TargetHungError):
        run(t, _OneShot([]), 1000, client=client)
