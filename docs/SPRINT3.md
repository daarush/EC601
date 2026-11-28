# Sprint 3: an LLM payload generator vs the baseline, ML and bandit, on three targets

Short version:
- **Pre-registered result:** on Site A the LLM is the first strategy in the project to beat the baseline on the
  primary metric (3 of 3 cells). On Sites B and C it **loses** on that same metric (3 of 3 cells), even though it
  reaches the vulnerable code far faster and far more often everywhere.
- **Why it lost (exploratory follow-up):** the payload schema forced the LLM to send every field, as a string. With
  that restriction lifted (`--llm-shape free`, 10 seeds), the same model **beats the baseline on Site C** (A12 0.95-0.97)
  and **ties it on Site B**, where every fuzzer already finds all 4 outcomes. So the B/C loss was mostly the harness,
  not the model. This follow-up was chosen after seeing the data, so it does not replace the pre-registered verdict.

Working notes kept during the sprint (superseded by this report): [archive/SPRINT3_STATUS.md](archive/SPRINT3_STATUS.md). Harness usage: [LLM_HARNESS.md](LLM_HARNESS.md).

## 1. What was built

- **LLM strategy** (`fuzzer/llm_strategy.py`): every 25 requests the model is asked for a new batch of payloads.
  It sees only what a black-box tester sees: the field names, one known-good request and its response, a table of
  the kinds of responses seen so far (status + start of the body, with an example payload each), and the last 15
  results. It never sees the source, the wordlist, the URL, or the server-side ground truth.
- **Provider layer** (`fuzzer/llm_providers.py`, `fuzzer/llm_cli.py`): Anthropic, OpenAI and a local llama.cpp
  server behind one interface, a host allowlist, keys only from `.env`, 4xx = abort, and token/latency/cost
  accounting per run.
- **Target hardening (2026-11-19).** The first B/C runs hung the servers (section 5). Sites B and C now give each
  SQL statement a 1 s time limit and a 10 MB string/blob limit. All 270 earlier Site B/C baseline/ML/bandit runs
  replay with **0 outcome differences** on the patched servers, so they stay valid. Site C was re-frozen with the
  evidence in `docs/site_c.freeze.json` (`amendments`).
- **Client guards** (`fuzzer/core.py`, `scripts/run_matrix.py`): payloads are made UTF-8-sendable for every strategy;
  a target that times out 25 times in a row aborts the run (not saved); a hung target is skipped and reported.
- **Opt-in "free shape" harness** (`--llm-shape free`, section 6). Not part of the pre-registered result.

## 2. Protocol (unchanged from Sprint 2)

1,000 requests per run. Primary metric: **outcome-coverage AUC** (mean number of distinct server outcomes seen
after each request). A variant **HELPS** if Mann-Whitney p < 0.05 and A12 >= 0.64 against the baseline, **HURTS**
if p < 0.05 and A12 <= 0.36, otherwise "no difference". Each (site, wordlist) cell is tested on its own.

LLM config, frozen before the main runs: Anthropic, model `auto` = `claude-haiku-5-5`, provider-default sampling
(no temperature set), batch 25, feedback on, strict payload shape. The LLM gets **no wordlist**, so its one set of
runs per site is compared against the baseline of every wordlist cell.

Runs: Site A 10 seeds (42-51); Sites B and C 30 seeds each (42-71). Baseline/ML/bandit: 30 seeds per cell.

## 3. Results

All numbers from `results/compare.txt` and `results/summary.csv`.

### Primary metric (pre-registered decision)

| Cell | Base AUC (mean) | LLM AUC (mean) | A12 | p | Verdict |
|---|---|---|---|---|---|
| Site A / informed | 6.68 | 7.63 | 0.86 | 0.0008 | **HELPS** |
| Site A / mini | 5.78 | 7.63 | 1.00 | < 0.0001 | **HELPS** |
| Site A / mini_token | 6.00 | 7.63 | 0.98 | < 0.0001 | **HELPS** |
| Site B / mini | 3.90 | 2.98 | 0.00 | < 0.0001 | **HURTS** |
| Site C / mini | 10.98 | 10.08 | 0.10 | < 0.0001 | **HURTS** |
| Site C / shop_docs | 11.01 | 10.08 | 0.10 | < 0.0001 | **HURTS** |

Sprint 2's learners went 0 for 12. The LLM goes 3 HELPS, 3 HURTS.

![Primary metric, all sites](figures/fig11_sprint3_primary_all_sites.png)

### Speed and depth (secondary)

| | Site A | Site B | Site C |
|---|---|---|---|
| First interesting response, median request # (base -> LLM) | 62 (informed) or never (mini, mini_token) -> **23** | 64 -> **1** | 196-290 -> **4.5** |
| Requests that reached the vulnerable code (base -> LLM) | ~0% -> **81%** | 49% -> **87%** | 11% -> **45%** |
| Runs that triggered the planted SQL error / crash (base -> LLM) | 0/30 -> **10/10** | 30/30 -> 30/30 | 24-26/30 -> **30/30** |

![Fast and deep](figures/fig12_sprint3_fast_and_deep.png)

### Why the LLM loses on B and C: the outcome map

![Outcome map](figures/fig13_sprint3_outcome_map.png)

- **Impossible for the strict harness:** `missing_q` (Site B) and `missing_fields`, `bad_type` (Site C) need a
  missing field or a non-string value. Every baseline/ML/bandit run hits them; the LLM cannot. On Site B that is
  the whole gap (3 of 4 outcomes is the LLM's ceiling there).
- **Discouraged by the prompt:** `note_too_long` (note > 200 characters): base 72% of runs, LLM 7%. The prompt told
  the model to keep values under 200 characters.
- **Where the LLM is better:** `coupon_out_of_range` 100% of LLM runs vs 0% for everyone else; `unknown_coupon` 40% vs
  8-13%; `sqli_error` 100% vs 80-83%.
- **Hardest bugs:** `express_zero_division` 1/30 LLM runs (ML also 1/60, baseline 0/60). `coupon_parser_crash`
  (bare `SAVE`) 0 runs for every strategy: the LLM followed the error message's example `SAVE10` and probed
  `SAVE99`-style codes (hence `coupon_out_of_range`) but never sent `SAVE` with no digits.
- **Tripwire** (`premium_crash`): 0 runs for every strategy. Site C is still valid.

### Prediction scorecard (Site C, predictions in `docs/SITE_C.md`, written before any variant ran)

| Prediction | Result |
|---|---|
| LLM most likely to help (~70%) | **Wrong.** HURTS in both cells (A12 0.10). |
| LLM triggers `coupon_parser_crash` in at least half of runs | **Wrong.** 0/30. |
| LLM triggers `express_zero_division` in a minority of runs | **Confirmed** (1/30), barely. |
| Tripwire never fires | **Confirmed.** |

### Cost (Claude Haiku 5.5)

| | Site A (10 runs) | Site B (30 runs) | Site C (30 runs) |
|---|---|---|---|
| Cost per run / total | $0.09 / $0.87 | $0.17 / $5.09 | $0.17 / $5.19 |
| LLM calls per run (incl. top-ups) | 73 | 132 | 107 |
| Proposals that repeated an earlier payload | 26% | 59% | 45% |
| Wall time per run (98% is waiting on the API) | ~9 min | ~16 min | ~14 min |
| Refusals / fallback payloads / failed calls | 0 / 0 / 0 | 0 / 0 / 0 | 0 / 0 / 0 |

Free-shape runs (section 6): Site B $1.80 and Site C $2.30 for 10 runs each. **All Sprint 3 LLM runs together:
$15.25** (90 runs, about 65 million tokens).

## 4. Interpretation

- **The LLM's advantage is reading the server.** On Site A it rebuilds the `SEARCH:` format from rejection messages,
  which no other strategy managed without a human wordlist. On B and C it reaches the database on the first few
  requests and stays there.
- **Its weakness here is breadth, not depth.** The primary metric rewards *kinds* of behaviour. A fuzzer that never
  drops a field or sends a number cannot produce the "missing field" or "wrong type" responses, and those count
  as much as the planted bug. Site A has no such outcomes in reach, so the LLM wins there.
- **How much is the harness and how much is the model?** The strict schema rules out 1 of B's 4 outcomes and 2 of
  C's 16 reachable ones. That roughly matches the LLM's deficit (B: 1.0; C: about 1.1-1.2 outcomes), so most of the gap is the
  harness. The free-shape runs (section 6) tested this directly and confirmed it: with the restriction lifted the
  LLM gets those outcomes in every run and wins on Site C.
- **Site B cannot separate good fuzzers.** It has only 4 outcomes and the baseline finds all of them within about
  100 requests, so the best possible result there is a tie (same as Sprint 2).

## 5. Deviations and limitations

- **Site B/C hang.** The first B/C pass (`results/matrix_llm_v1`, `results/matrix_llm_hung`) is invalid: an LLM
  payload with an unbounded recursive CTE ran forever on the shared SQLite connection and every later DB request
  timed out. Fixed by the query guard (section 1); those runs are kept as evidence and excluded from all statistics.
  Making a server stop responding is a real finding (denial of service via SQL injection) that no other fuzzer produced.
- **Site C was modified after its freeze** (the query guard). Justified by the replay check (0 changed outcomes over
  270,000 requests), recorded in `docs/site_c.freeze.json`.
- **Site A has 10 LLM runs**, not 30. The result is already decisive (p <= 0.0008 in all three cells).
- **No context-equalized baseline.** The LLM sees field names and one example; the baseline sees the seed request
  too, but not the response table. "LLM beats baseline" on Site A is partly "informed beats uninformed."
- **No no-feedback control yet** (`--llm-feedback off`), so prior knowledge vs learning from responses is not separated.
- **One model, one vendor, not bit-reproducible** (Anthropic has no seed). Per-call transcripts are saved in each run.
- **Site C is synthetic** and its token-gated bugs were designed to favour a reader of error messages; it still lost.
- **No multiple-comparison correction**, same as Sprints 1-2.

## 6. Exploratory (NOT pre-registered): the free-shape harness

`--llm-shape free` keeps the model, prompt structure, sampling and budget identical but lets the model, per payload,
name fields to **omit** and fields whose value is a **raw JSON** literal (123, true, null, [], {}), so it can do what
the baseline's mutator does. Two things changed at once: the shape, and the value-length hint (300 characters, the
hard clip, instead of 200). Runs: Sites B and C, seeds 42-51 (10 each), saved as `llm_anthropic_claude-haiku-5-5_free`.

| | Site B | Site C (mini / shop_docs) |
|---|---|---|
| Primary metric, base -> free (mean AUC) | 3.90 -> 3.91 | 10.98 / 11.01 -> **12.00** |
| Verdict vs baseline (same rule as section 2) | no difference (A12 0.51, p = 0.91) | **HELPS** (A12 0.97 / 0.95, p < 0.0001) |
| Free vs strict LLM, same seeds 42-51 | A12 1.00, p = 0.0002 | A12 0.98, p = 0.0003 |
| Distinct outcomes, base / strict / free | 4.0 / 3.0 / **4.0** | 11.6-11.7 / 10.5 / **12.3** |
| First interesting response (median request #) | 1 | 1 |
| Requests that reached the vulnerable code | 93% (strict 87%, base 49%) | 57% (strict 45%, base 11%) |
| Cost per run / total | $0.18 / $1.80 | $0.23 / $2.30 |
| Refusals / fallback payloads / failed calls / timeouts | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |

What changed at the outcome level (fig13):
- `missing_q`, `missing_fields`, `bad_type`: 0% of strict runs -> **100%** of free runs.
- It kept the strict LLM's strengths: `coupon_out_of_range` 90% (no non-LLM fuzzer ever), `sqli_error` 10/10.
- Still weak: `note_too_long` 20% of runs (baseline 72%), even with the 300-character hint.
- Not found by either LLM shape: `coupon_parser_crash` (bare `SAVE`). `express_zero_division` 0/10 (strict 1/30).
- Tripwire: 0/10.
- How much it used the new freedom (per run): Site B about 29 omitted fields and 47 raw JSON values; Site C about
  252 and 153. Many fields it marked as raw JSON were not valid JSON (Site C about 360 per run); those were sent
  as plain strings, as designed.

**How to report this.** The pre-registered result for Sites B and C stays **HURTS**. The free-shape result is a
post-hoc explanation test: it shows the loss came from what the harness let the model send, and that an LLM given
the same freedom as the mutator covers more server behaviour than the baseline on the one target that has room
(Site C). Caveats: 10 seeds, two changes at once (shape and length hint), and **not run on Site A**, where the
strict shape is the one that won (whether free shape changes Site A is unknown).

## 7. Figures

`uv run --with matplotlib --with pandas python scripts/make_figures_sprint3.py` writes:
`fig9` (Site A, three panels), `fig10` (Site A, every run), `fig11` (primary metric, all sites, with verdicts),
`fig12` (speed and depth, all sites), `fig13` (outcome map for Sites B and C).

## 8. Next

1. Pre-register free shape as the LLM harness for the next round and run it on all three sites (including Site A)
   with 30 seeds, so the free-shape result can become a confirmatory one.
2. Context-equalized baseline and the no-feedback control.
3. Site A to 30 seeds; optionally a second model (e.g. Sonnet) for an LLM-vs-LLM comparison.
