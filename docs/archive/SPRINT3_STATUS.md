> **Archived.** Working handoff notes from during Sprint 3, kept for the record. Some sections (e.g. "Results so far (Site A only)") are out of date. The final Sprint 3 report is [../SPRINT3.md](../SPRINT3.md); final results are in [../CONCLUSIONS.md](../CONCLUSIONS.md).

# Sprint 3 status and handoff

Last updated: 2026-11-21. Repo: `C:\Users\dksaa\Desktop\BU\EC 601\EC601`.
Sprint 3 goal: run the LLM fuzzer variant and compare it against the Sprint 2 baseline / ML / bandit,
and compare LLMs against each other.

## TL;DR of where things stand
- **LLM harness is built, tested, and working.** 227 tests: `uv run pytest -q` gives 221 passed, 1 skipped (the 6-test Sprint 2 figure module skips without matplotlib; `uv run --with matplotlib --with pandas pytest -q` gives 227 passed).
- **Only Anthropic is available** (professor's key). No OpenAI key, no local llama.cpp model. Model = `auto` -> `claude-haiku-5-5`.
- **Site A is done and the result is strong.** 10 clean LLM runs. The LLM is the FIRST strategy in the whole project to beat the baseline on the primary metric.
- **Sites B and C: done (2026-11-21), 30 clean seeds each, LLM HURTS on the primary metric** (A12 0.00 on B, 0.10 on C)
  while reaching the vulnerable code faster and more often. Mostly a harness limit (strict schema). Write-up: `docs/SPRINT3.md`.
- **Exploratory `--llm-shape free` done (2026-11-21, B and C, seeds 42-51):** C flips to HELPS (A12 0.97 / 0.95), B ties
  the baseline (A12 0.51; all fuzzers hit B's 4 outcomes). Confirms the B/C loss was mostly the strict schema. Not run on Site A.
- **Total LLM API cost, all 90 runs: $15.25.**
- **Deck for today is done:** `docs/slides/Sprint3 - Slides.pptx` (+ .pdf). 7 slides, Site A only, B/C framed as a failure + prediction.

## What was built this session (all committed to disk, not yet git-committed unless you did so)
Multi-provider LLM harness, so one interface drives Anthropic, OpenAI, and a local llama.cpp server:
- `fuzzer/llm_providers.py` — the three clients behind one callable. Security model: each provider locked to its own host (local = 127.0.0.1 only), no redirects, keys from env only and never logged (`redact`), HTTP 4xx is fatal (never silently falls back to baseline). Also: `list_models` / `pick_model` / `resolve_auto` for the `auto` model feature. `salvage_items` (lenient parse of malformed payload JSON).
- `fuzzer/llm_cli.py` — shared `--llm-*` CLI args (single value for `run`, multi-value grid for `run_matrix`), config de-dup, cost guard (`--yes` needed for >10 cloud runs).
- `fuzzer/llm_strategy.py` — rewritten to use the provider layer. `LLMConfig.run_name()` encodes provider/model/sampling so configs never overwrite each other. Over-ask + top-up logic (see fixes). Cost/token `metrics()`.
- `fuzzer/__main__.py` — `--llm-*` options on `run`; new `llm-check` (one tiny request, reports latency/tokens/cost) and `llm-models` (lists models the key can use; free) commands.
- `scripts/run_matrix.py` — LLM sweeps, preflight, cost guard, per-config result filenames.
- `scripts/compare_strategies.py` — compares every `llm_*` run name vs baseline; adds HEAD-TO-HEAD table (LLM vs LLM, LLM vs ML) and an LLM cost/efficiency table.
- `.env.example` (adds model = auto, optional price vars), `.gitignore` (.env*), `docs/LLM_HARNESS.md` (usage).

### Metrics added
Every LLM run saves `meta.params.usage` (raw counters incl. reasoning/cached tokens, server timing, sanitized_values, topup_calls, short_rounds, empty_rounds) and `meta.params.metrics` (derived: total tokens, tokens/request, tokens/outcome, cost/run, cost/1k requests, latency mean/p50/p95, acceptance/duplicate/fallback/refusal rates). Prices come from `.env` (`ANTHROPIC_PRICE_IN/OUT`); left blank = tokens only, no dollars.

### Bugs found and fixed (all during the pilot/main runs; all have regression tests)
1. **Repeated payloads** (model only sees recent history, repeated itself; 11-31% of a first pass was baseline fill). Fix: each call over-asks ~20%, then re-asks the model up to 2 times naming the repeats; only what's still missing after that comes from the baseline mutator. A short round now just triggers the next LLM round sooner, it does NOT pull in baseline payloads.
2. **Malformed reply** (model returned the payload list as a broken JSON string). Fix: `salvage_items` recovers every payload object that still parses.
3. **Lone-surrogate Unicode crash** (`\ud800` fuzz payloads can't be UTF-8 encoded; crashed the client on ALL OSes, not a Windows issue). Fix: `_sendable` replaces them with U+FFFD, counted as `sanitized_values`.
4. **Abort guards:** HTTP 4xx and 3 consecutive failed calls abort the run instead of quietly becoming a baseline run.

## Site B/C hang fix (2026-11-19)

**Root cause (measured from the saved runs):** the LLM sends an unbounded recursive CTE through the SQL injection,
e.g. `x'||(WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT count(*) FROM c)||'`. That query
never finishes. It runs on a server thread holding the single shared in-memory SQLite connection, so every later
request that reaches the DB blocks forever, including the next run's request 0. Requests rejected before the DB
(400s, NUL-byte 500s) still answered, which is why it looked like "75-80% timeouts" and not a full crash. The
client's 5 s timeout only abandons the client side; the server thread keeps running. A delay between requests
would not help.

**Fix:**
- `targets/vuln_site/app.py`, `targets/shop_site/app.py`: every SQL statement runs under a 1 s time limit
  (sqlite progress handler) and a 10 MB string/blob limit, behind a lock, with rollback on error. A runaway
  query now returns a normal 500 SQL error (`sql_error` / `sqli_error`, same labels) in ~1 s and the server keeps
  working.
- Replay check: all 270 saved Site B/C baseline/ML/bandit runs (270,000 requests) give **0 outcome differences**
  on the patched servers, so those results stay valid. Site C was re-frozen with an `amendments` entry in
  `docs/site_c.freeze.json`.
- `fuzzer/core.py`: `http_safe()` replaces lone UTF-16 surrogates at the HTTP layer, for every strategy, so a
  `'\ud800'` payload can no longer crash the matrix with `UnicodeEncodeError`. It does not change payloads that
  have no surrogates. A run that gets 25 timeouts in a row raises `TargetHungError` and is not saved.
- `scripts/run_matrix.py`: sends the seed request before each run; a hung target is skipped (other targets keep
  going) and listed at the end. The progress line now prints `timeouts=`.
- Tests: `tests/test_hang_guards.py` (7 tests).

## Config decisions (locked for this sprint)
- Model: `auto` -> `claude-haiku-5-5`. Run `uv run python -m fuzzer llm-models` to see what the key can use.
- No `--llm-temperature` (provider default; sampling_sent = {}). Some OpenAI models reject temperature, so we left it off.
- Budget: 1000 requests/run. Seeds: planned 42-71 (30); Site A has 42-51 (10) done.
- Cost is a non-issue: Haiku 5.5 is $0.10/$0.50 per 1M in/out tokens. All 10 Site A runs cost ~$0.87. Budget is $200.

## Results so far (Site A only)
LLM (claude-haiku-5-5), 10 seeds, 1000 req, NO wordlist:
- Found the planted HTTP-500 bug in 10/10 runs (baseline 0/30; best ML 5/30 informed).
- 81% of requests reached the vulnerable code (sink). Best prior: ML informed 8.6%; baseline ~1%. ~9x.
- Median first interesting response: request #23.
- Distinct outcomes: 8.0. Primary metric outcome-coverage AUC: 7.63 (baseline informed 6.68, ML informed 6.70).
- **DECISION rule (p<0.05 and A12>=0.64): LLM HELPS in all 3 Site A cells** (mini A12=1.00, mini_token 0.98, informed 0.86; all p<0.001). In Sprint 2, 0 of 12 comparisons helped. This is the headline.

## Data/file state (IMPORTANT before final analysis)
- `results/matrix/` has the real Sprint 2 runs (baseline/ml/bandit, 30 seeds) + the 10 clean Site A LLM runs (seeds 42-51).
- `results/matrix/` now also has the clean Site B/C LLM runs (seeds 42-71, 2026-11-21). The hung Site B runs were moved to `results/matrix_llm_hung/`.
- `results/matrix_llm_v1/` (48 files) = the FIRST main pass, contaminated with 11-31% baseline fallback (pre-fix). Keep as evidence; do NOT include in final stats.
- The deck's Site A numbers were computed directly from the 10 clean files, so they are correct regardless of the above.

## Outstanding work (what a fresh chat should pick up)
0. ~~**Free-shape runs (exploratory)**~~ DONE on B and C (10 seeds). Next: pre-register free shape and run it on A, B, C with 30 seeds.
1. ~~**Fix the Site B/C server hang.**~~ DONE 2026-11-19 (see "Site B/C hang fix"). `targets/vuln_site/app.py` (SQL injection via f-string `LIKE '%{q}%' LIMIT {limit}`, in-memory sqlite, `check_same_thread=False`) and `targets/shop_site/app.py` stop responding under certain LLM payloads (~75-80% of Site B requests time out). Make the targets survive: reset/isolate the DB per request, add a server-side query timeout, or rate-limit. Then the LLM runs on B/C can complete.
2. ~~**Re-run B and C** (seeds 42-71) after the fix.~~ DONE 2026-11-21: 60 runs, 0 timeouts, $10.28.
3. **Finish Site A to 30 seeds** (currently 10): seeds 52-71.
4. **No-feedback control** (`--llm-feedback off`) on at least Site A — separates the model's prior knowledge from what it learns from responses.
5. **Context-equalized baseline — NOT BUILT.** A baseline handed the same field names + example request the LLM sees. Without it, "LLM beats baseline" is partly "informed beats uninformed." This is the main methodological gap.
6. ~~**Quarantine the hung/v1 runs**~~ DONE: they live in `results/matrix_llm_v1/` and `results/matrix_llm_hung/`.
7. **Predictions doc** — recommended before the pilot; confirm whether it was written. If not, note in the report that predictions came after the pilot.
8. ~~**Write `docs/SPRINT3.md`**~~ DONE 2026-11-21, including the free-shape results (section 6).
9. Optional: second Claude model (`--llm-model claude-sonnet-5-5`) for an LLM-vs-LLM comparison; other providers if keys appear.

## Caveats to carry into the writeup
- Site A is n=10 vs baseline n=30 (time). Same 1000-req budget.
- Anthropic has no seed param -> runs not bit-reproducible; per-call transcripts are saved instead.
- One vendor, one model (Haiku 5.5). "LLM vs LLM" needs a second model.
- Site C is synthetic and its token-gated bugs favor a model that reads error messages (design bias; state it).
- The B/C denial-of-service is itself a finding, not only a failure.

## How to run (reminders)
Env: `.env` needs `ANTHROPIC_API_KEY` (+ `ANTHROPIC_MODEL=auto`). Start 3 target servers first (ports 5000/5001/5002).
Seed syntax differs by shell: PowerShell `(42..71)`, Git Bash `{42..71}`.
```
uv run pytest -q
uv run python -m fuzzer llm-models
uv run python -m fuzzer llm-check --llm-provider anthropic
uv run python scripts/run_matrix.py --strategies llm --llm-provider anthropic --targets flask_app --seeds (42..71) --yes --resume
uv run python scripts/compare_strategies.py --csv results/summary.csv > results/compare.txt
```

## Deliverables produced this session
- `docs/slides/Sprint3 - Slides.pptx` (+ .pdf) — 7-slide deck, Site A results, B/C as failure + prediction.
- `docs/LLM_HARNESS.md` — harness usage.
- `docs/figures/fig9_sprint3_site_a.png`, `fig10_sprint3_site_a_auc.png` + `scripts/make_figures_sprint3.py`.
- This file.
