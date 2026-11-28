# Conclusions (final, Sprints 1-3)

Details and statistics: `docs/SPRINT1.md`, `docs/SPRINT2.md`, `docs/SPRINT3.md`, `docs/SITE_C.md`, `results/compare.txt`.

## Final verdict

Pre-registered rule: a variant HELPS if Mann-Whitney p < 0.05 and A12 >= 0.64 on outcome-coverage AUC vs the baseline, per cell.

| Strategy | Site A (3 cells) | Site B (1 cell) | Site C (2 cells) | Verdict |
|---|---|---|---|---|
| ML scorer | no difference x3 | no difference | no difference x2 | **0 / 6 HELPS** |
| Bandit | no difference x3 | no difference | no difference x2 | **0 / 6 HELPS** |
| LLM (strict shape, pre-registered) | **HELPS x3** (A12 0.86-1.00, p <= 0.0008) | HURTS (A12 0.00) | HURTS x2 (A12 0.10) | **3 / 6 HELPS, 3 / 6 HURTS** |
| LLM (free shape, exploratory, 10 seeds) | not run | tie (A12 0.51) | **HELPS x2** (A12 0.95-0.97) | not pre-registered |

Bug-level results (runs that triggered the bug):

| Bug | Baseline | ML | Bandit | LLM (strict) |
|---|---|---|---|---|
| Site A hidden 500 | 0 / 90 | 5 / 90 | 1 / 90 | **10 / 10** |
| Site B SQL injection | 30 / 30 | 30 / 30 | 30 / 30 | 30 / 30 |
| Site C SQL injection | 50 / 60 | 48 / 60 | 48 / 60 | **30 / 30** |
| Site C coupon crash (`SAVE`) | 0 / 60 | 0 / 60 | 0 / 60 | 0 / 30 |
| Site C express zero-division | 0 / 60 | 1 / 60 | 0 / 60 | 1 / 30 |
| Site C tripwire (must be 0) | 0 / 60 | 0 / 60 | 0 / 60 | 0 / 30 |

**Answer to the research question.** Online-learning variants (ML scorer, bandit) do not find more kinds of behaviour or find them sooner on any target; the ML scorer only increases sink reach and repeat triggers. The LLM is the only strategy to clear the pre-registered bar: decisively on Site A, where the bug sits behind a format that must be inferred from error messages. On B and C its pre-registered loss is attributable to the strict payload schema (it cannot produce missing-field / wrong-type outcomes); the exploratory free-shape run reverses Site C and ties Site B. The LLM is consistently faster to first interesting response and deeper (higher sink rate) on every site. Cost: $15.25 for 90 runs.

**Limits.** Synthetic, author-built targets; one LLM (Claude Haiku 5.5); Site A LLM n = 10; free shape is post-hoc.

---

## Sprint-by-sprint record

The sections below are the record as written at the end of each sprint.
All numbers below come from `results/summary.csv` (30 runs per cell, 1,000 requests per run, seeds 42-71).

**The fuzzers being compared**
- **Sprint 1: base fuzzer** - random mutations plus a wordlist. No learning. (The baseline code is unchanged, so
  re-running it over 30 seeds is the same fuzzer as Sprint 1.)
- **Sprint 2: ML variants** - same mutations, but they *learn during the run* what works.
  `ml` = a gradient-boosting model picks the most promising payload. `bandit` = learns which mutation types pay off.
- **Sprint 3: LLM variant** - an LLM writes the payloads from the responses it sees, with no wordlist. Run on all three sites.

**The three targets**
- **Site A** - a hidden server error behind a chain of input checks (capped by the fuzzer's own mutations).
- **Site B** - a real SQL injection in a two-parameter search (found by the base fuzzer in about 65 requests).
- **Site C** - a checkout API with a deep validation chain, three planted bugs and one unreachable "tripwire" bug.
  Built to leave room for a better fuzzer to win, and frozen before any ML run (`docs/SITE_C.md`).

---

## Sprint 2: do the ML variants help?

**The ML variants reach the vulnerable code more often, but they do not find more kinds of problems, and they do not
find them sooner.** This held on all three targets, including Site C, which was designed so a better fuzzer *could* win.

- **On the question we pre-registered** (does a variant find more kinds of server behaviour, earlier?): the answer is
  **"no evidence" in every one of the 12 comparisons (8 on Sites A and B, 4 on Site C).**
- **On how often they hit vulnerable code:** the ML model is clearly better (Site C: 9,632 requests reached the
  database insert vs 6,313 for the base fuzzer; Site A `informed`: 86 vs 10 per run; Site B: 714 vs 491 per run).
- **On finding things the base fuzzer cannot:** one small, borderline signal (Site A's hidden error: ML 5 of 30 runs vs
  0 of 30 for the base fuzzer, p = 0.052). The bugs on Site C that need a specific token (`SAVE`, or `express` with
  quantity 10) were **not** found by either ML variant (1 run of 60 for ML, 0 for the bandit, 0 for the base fuzzer).

---

![Reach vs coverage](figures/fig5_sprint2_reach_vs_coverage.png)  


![Planted bugs triggered](figures/fig7_sprint2_bugs_triggered.png)

(Figures are written to `docs/figures/` by `scripts/make_figures_sprint2.py`.)

---

## Site C: the harder target (30 runs x 2 wordlists = 60 runs per fuzzer)

| | Base fuzzer (Sprint 1) | ML model (Sprint 2) | Bandit (Sprint 2) |
|---|---|---|---|
| Tripwire bug triggered (must be 0) | 0 / 60 | 0 / 60 | 0 / 60 |
| Runs that triggered the SQL injection | 50 / 60 | 48 / 60 | 48 / 60 |
| Runs that triggered the coupon-parser crash (needs the token `SAVE`) | 0 / 60 | 0 / 60 | 0 / 60 |
| Runs that triggered the express zero-division (needs `express` + quantity 10) | 0 / 60 | 1 / 60 | 0 / 60 |
| Requests that reached the database (of 60,000) | 6,313 | **9,632** | 6,507 |
| Kinds of server behaviour found (avg per run, of 16 reachable) | 11.6 | 11.6 | 11.6 |
| Pre-registered test (does it find more kinds, earlier?) | - | **no evidence** | **no evidence** |

Plain reading: the ML model sends about 50% more requests that reach the database, but all three fuzzers find the
same 11-12 kinds of behaviour, and none of them gets past the two bugs that need a specific token. Before running,
we predicted the bandit would help a little; it did not (we were wrong).

## Site B: a real SQL injection (30 runs)

| | Base fuzzer | ML model | Bandit |
|---|---|---|---|
| Runs that found the SQL injection | 30 / 30 | 30 / 30 | 30 / 30 |
| Total requests that triggered it (HTTP 500) | 445 | **4,280** | 612 |
| Total requests that reached the database code | 14,726 | **21,425** | **21,508** |
| Kinds of server behaviour found (avg per run) | 4 | 4 | 4 |

Everyone finds this bug every time. The ML model just triggers the *same* bug about 10x as often.

## Site A: a hidden server error behind input checks (90 runs: 3 wordlists x 30)

| | Base fuzzer | ML model | Bandit |
|---|---|---|---|
| Runs that triggered the hidden server error (HTTP 500) | **0 / 90** | **5 / 90** | **1 / 90** |
| Total requests that reached the vulnerable code | 313 | **2,617** | 382 |
| Kinds of server behaviour found (avg per run) | 6.4 | 6.4 | 6.5 |

All five ML successes (and the bandit's one) were on the `informed` wordlist (the one that already contains the
`SEARCH:` token). With no hints, nobody got past the first checks.

---

## Sprint 1 -> Sprint 2 in five sentences

1. **Same bugs found.** Every bug the base fuzzer found, the ML variants also found.
2. **Far more hits on the bugs it already finds** (Site B: 445 -> 4,280 error-triggering requests; Site C: 6,313 -> 9,632
   requests reaching the database).
3. **A small, borderline gain on one hidden bug** (Site A: 0 of 30 -> 5 of 30 `informed` runs, p = 0.052).
4. **No gain in variety or speed**, on any of the three targets, under the pre-registered test.
5. **The bugs that need a specific token stay out of reach** for learners that only reshuffle the fuzzer's own tokens.

## What we can and cannot claim

- **Can claim:** the learned variants send more *valid, bug-reaching* requests, and the ML model occasionally gets past a
  check the base fuzzer never does.
- **Cannot claim:** that they find *more kinds* of bugs or find them *faster*. Three targets, including one built to
  reward a better fuzzer, show no such effect.
- **The earlier worry is now answered.** After Sites A and B we said the null might be a test problem (no room to win).
  Site C had room (the base fuzzer found only ~70% of what was reachable) and the result did not change, so the null is
  stronger, not weaker.
- **Open hypothesis, not a finding:** pooling all cells, the ML model may be slightly *slower* to a first interesting
  response (exploratory, p = 0.050, not pre-registered). Worth a deliberate test in Sprint 3.
- **Caveat on Site C:** it is synthetic and its token-gated bugs favour a fuzzer that can read error messages. That
  is a design choice, stated in `docs/SITE_C.md`.

---

## Sprint 3: the LLM variant

Model: **Claude Haiku 5.5**, 10 seeds, 1,000 requests each, **no wordlist**. Figures: `make_figures_sprint3.py` -> `figures/fig9-fig13`.

| Site A (90 runs for base/ML/bandit, 10 for LLM) | Base fuzzer | ML model | Bandit | **LLM** |
|---|---|---|---|---|
| Runs that triggered the hidden error (HTTP 500) | 0 / 90 | 5 / 90 | 1 / 90 | **10 / 10** |
| Requests that reached the vulnerable code | ~1% | 9% | ~1% | **81%** |
| Primary metric: outcome-coverage AUC (mean) | 6.15 | 6.12 | 6.17 | **7.63** |
| Beats baseline on the pre-registered rule? | - | no | no | **yes (p < 0.001)** |
| Cost per run (API) | none | none | none | ~$0.09 |

**The LLM is the first strategy in the project to clear the pre-registered bar** (p < 0.05 and A12 >= 0.64), and it does it on all three Site A wordlist cells with no wordlist of its own. It reads the rejection messages and reconstructs the `SEARCH:` format that the baseline and ML can only get from a human-supplied wordlist.

![Site A: the four fuzzers](figures/fig9_sprint3_site_a.png)

### Sites B and C: deeper and faster, but it loses on the primary metric
After the targets were hardened (a 1 s limit per SQL query; the first attempt's runaway queries had hung both servers), 30 LLM runs per site:

| | Site B: base | Site B: **LLM** | Site C: base | Site C: **LLM** |
|---|---|---|---|---|
| First interesting response (median request #) | 64 | **1** | 196-290 | **4.5** |
| Requests that reached the vulnerable code | 49% | **87%** | 11% | **45%** |
| Distinct server outcomes (mean) | 4.0 | 3.0 | 11.6-11.7 | 10.5 |
| Pre-registered verdict | - | **HURTS** (A12 0.00) | - | **HURTS** (A12 0.10, both cells) |

The loss is mostly the harness: the LLM had to send every field, as a string, so "missing field" and "wrong type" responses were impossible for it (1 of B's 4 outcomes, 2 of C's 16). It also rarely sent a note over 200 characters, because the prompt told it not to. It found `coupon_out_of_range` in every run (no other fuzzer ever did) and the SQL injection on C in 30/30 runs (baseline 24-26/30). The Site C prediction that the LLM would help was **wrong**. Full detail and figures: `docs/SPRINT3.md`.

### Exploratory follow-up: was it the harness? Yes, mostly.
Same model, but allowed to leave fields out and send non-string values (`--llm-shape free`, 10 seeds per site, chosen after seeing the data so **not** pre-registered):

| | Site B: base | Site B: free LLM | Site C: base | Site C: free LLM |
|---|---|---|---|---|
| Distinct server outcomes (mean) | 4.0 | 4.0 | 11.6-11.7 | **12.3** |
| Primary metric verdict vs base | - | no difference (A12 0.51) | - | **HELPS** (A12 0.95-0.97) |

It now reaches the "missing field" / "wrong type" responses in every run and keeps its lead on speed and depth. Site B is a tie because every fuzzer finds all 4 of its outcomes. The pre-registered B/C verdict stays HURTS; this result says why. Not yet run on Site A.

### What is left
Pre-register free shape and run it on all three sites with 30 seeds, the no-feedback control, a context-equalized baseline, and Site A to 30 seeds. See `docs/SPRINT3.md` section 8.
