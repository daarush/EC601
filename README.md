# AI-Assisted Web Fuzzing

EC 601 research project (Aarush Duvvuri). A controlled experiment that asks a simple question: **when you add "AI" to a web fuzzer, does it actually find more bugs, or just look like it does?**

## The question

A *fuzzer* finds bugs by throwing many automatically-generated inputs at a program and watching for ones that misbehave (a crash, an error, an injection). Classic fuzzers mutate inputs more or less at random. The recent claim is that adding machine learning, or a large language model, makes a fuzzer meaningfully smarter. That claim is usually shown with a flashy example, not a fair measurement.

This project builds **one** black-box HTTP fuzzer, swaps only the part that decides *what to send next*, and measures four versions of it against each other under identical conditions.

## Hypothesis

> A fuzzer that **learns during the run** (ML) or **reasons about the responses** (an LLM) will find **more kinds of bugs, sooner**, than a plain random-mutation baseline, given the same request budget.

The null hypothesis is that it makes no difference. The whole project is set up to give the hypothesis a fair chance to be true *and* a fair chance to be proven false, and to report whichever actually happens.

## How the experiment works

Every version runs the exact same loop, so any difference is due to the decision strategy and nothing else:

1. **Pick a payload**, send it as one HTTP request to a target site.
2. **See only what an outside attacker would see:** the response status code and body text. Never the source code, never the server's internal state.
3. **Repeat** until the budget is spent (**1,000 requests per run**).

Three things make it a fair test rather than a demo:

- **Black-box with hidden ground truth.** While it runs, the fuzzer sees only HTTP responses. Separately, each target secretly logs what *really* happened for every request (how deep into the code it got, whether it reached the vulnerable line, which outcome it caused), tagged by a correlation ID. That hidden log is used only afterward, to score the run. The fuzzer can never peek at it.
- **Identical budgets and seeds.** Every strategy gets the same 1,000 requests and the same random seeds (42-71, 30 of them), so they are compared on equal footing.
- **A metric and decision rule fixed *before* running.** The primary metric is **outcome-coverage**: how many *distinct kinds* of server behaviour the fuzzer discovers, and how early (area under the discovery curve). A version only counts as "better" if it clears a pre-set statistical bar (Mann-Whitney p < 0.05 **and** a Vargha-Delaney effect size A12 >= 0.64). Writing the rule down first stops us from cherry-picking a flattering result afterward.

## The four fuzzers

All four share the same loop above. They differ only in how they choose the next payload.

| Fuzzer | Sprint | How it chooses payloads | What it knows going in |
|---|---|---|---|
| **Baseline** | 1 | Random mutations of a seed request, drawing tokens from a **wordlist**. No learning. | Only the wordlist it is handed. |
| **ML scorer** | 2 | Generates 20 candidate mutations each turn; a gradient-boosting model, **trained live on this run's responses**, picks the most promising one. | Nothing; learns from responses. |
| **Bandit** | 2 | **Thompson sampling** learns which (field, mutation-type) pairs tend to pay off. | Nothing; learns from responses. |
| **LLM generator** | 3 | An **LLM writes the payloads**, reading the rejection messages it gets back and adapting. **No wordlist.** | Its own general knowledge of web attacks. |

The baseline and the two learners (ML, bandit) can only reshuffle tokens they are given or that they mutate. The LLM is the only one that can *read an error message and invent the format it asks for*.

## The three targets

The fuzzers are tested against three local, intentionally-vulnerable web apps of increasing difficulty. Each logs server-side ground truth by correlation ID.

| Target | Port | What it is | The bug(s) to find |
|---|---|---|---|
| **Site A** (`flask_app`) | 5000 | **Hard.** A chain of input checks guards the vulnerable code. You must send a request shaped like `SEARCH:<arg>` to get past them. | A hidden server crash (HTTP 500) reachable only after the validation chain. |
| **Site B** (`vuln_site`) | 5001 | **Easy.** A search endpoint with almost no validation. | A real SQL injection via the `q` parameter. |
| **Site C** (`shop`) | 5002 | **Realistic.** A checkout API where fields depend on each other (postal code depends on country, etc.). | SQL injection, a coupon-parser crash (needs the token `SAVE`), a divide-by-zero (needs `express` + quantity 10), and one **tripwire** bug that must *never* fire (a check that the test isn't leaking). |

Site A is the key test: a fuzzer that can't discover the `SEARCH:` format never reaches the bug at all. Site C was built deliberately to leave room for a smart fuzzer to win, and is calibrated on the baseline then frozen (hash-checked by a test) before any learner runs against it ([docs/SITE_C.md](docs/SITE_C.md)).

## Results by sprint

One figure per sprint; the rest live in `docs/figures/` and the linked reports. Plain-language running summary across all three: [docs/CONCLUSIONS.md](docs/CONCLUSIONS.md).

### Sprint 1 - baseline and targets

The baseline fuzzer on the hard target (Site A) vs the easy one (Site B), 5 seeds x 1,000 requests each. On Site A it **never** gets past the validation chain (0 / 5,000), and even a wordlist containing the secret token barely helps (3 / 5,000); a human who knows the format reaches the bug 10/10. Site B's injection, by contrast, is found in about 65 requests. **Takeaway: the hard target is genuinely hard, and random mutation alone cannot crack it.**

![Site A vs Site B](docs/figures/fig2_site_a_vs_b.png)

Design, the pre-registered metric and decision rule: [docs/SPRINT1.md](docs/SPRINT1.md) (other figures: `fig1`, `fig3`, `fig4`). Slides: [docs/slides/Sprint1 - Slides.pdf](docs/slides/).

### Sprint 2 - do the learners help?

The ML scorer and the bandit learn online from the target's responses. They send **more** requests that reach the vulnerable code (left panel), but find **no more kinds of behaviour** (right panel): **0 of 12** comparisons beat the baseline on the pre-registered metric, across all three targets, including Site C which was built to leave room to win. **Takeaway: learning to aim better is not the same as finding more, and under a fair test the learners did not clear the bar.**

![Reach vs coverage](docs/figures/fig5_sprint2_reach_vs_coverage.png)

Results, interpretation, deviations: [docs/SPRINT2.md](docs/SPRINT2.md) (other figures: `fig6`, `fig7`). Slides: [docs/slides/Sprint2 - Slides.pdf](docs/slides/).

### Sprint 3 - the LLM generator (latest)

Claude Haiku 5.5 writes the payloads from the responses it sees, with **no wordlist**. On **Site A** it reads the rejection messages, reconstructs the `SEARCH:` format the other fuzzers could only get from a human, triggers the hidden bug in **10/10 runs**, and is the **first strategy in the project to clear the pre-registered bar** (3 of 3 cells, p < 0.001). On **Sites B and C** it reaches the vulnerable code in 1-5 requests and 2-4x more often than anything else, but **loses on the pre-registered metric** (3 of 3 cells): its payload schema required every field as a string, so it could never trigger the "missing field" / "wrong type" responses the baseline gets for free. An exploratory follow-up confirmed the cause: letting the same model drop fields and send non-string values turns Site C into a clear **win** (A12 0.95-0.97) and Site B into a tie (every fuzzer finds all of B's 4 outcomes). **Takeaway: the LLM goes deeper and faster everywhere; whether it also goes *wider* depends on what the harness lets it send.** Total API cost for all 90 LLM runs: $15.25.

![Primary metric on all three sites](docs/figures/fig11_sprint3_primary_all_sites.png)

Results, the outcome map that explains B/C, cost, caveats: [docs/SPRINT3.md](docs/SPRINT3.md) (other figures: `fig9`, `fig10`, `fig12`, `fig13`). The first B/C attempt hung the target servers; that was fixed with a per-query time limit (details in the same doc). Slides: [docs/slides/Sprint3 - Slides.pdf](docs/slides/).

---

## Quickstart

```bash
# 1. Install uv (https://docs.astral.sh/uv/)
#    macOS/Linux: curl -LsSf https://astral.sh/uv/install.sh | sh
#    Windows:     powershell -c "irm https://astral.sh/uv/install.ps1 | iex"

# 2. Clone and set up
git clone https://github.com/daarush/EC601.git && cd EC601
uv sync                    # creates .venv from uv.lock
uv run pytest -q           # unit tests (all should pass)

# 3. Start the three targets (one terminal each)
uv run python targets/flask_app/app.py     # Site A, port 5000
uv run python targets/vuln_site/app.py     # Site B, port 5001
uv run python targets/shop_site/app.py     # Site C, port 5002

# 4. Run a strategy (baseline / ml / bandit / llm)
uv run python -m fuzzer run --target flask_app --strategy baseline --budget 1000 --seed 42
uv run python -m fuzzer run --target flask_app --strategy ml       --budget 1000 --seed 42

# 5. LLM variant (needs a key in .env; see the LLM section below)
uv run python -m fuzzer llm-check --llm-provider anthropic            # one tiny request, prints latency/tokens/cost
uv run python -m fuzzer run --target flask_app --strategy llm --budget 1000 --seed 42
```

Each run writes `results/run_<target>_<strategy>[_<wordlist>]_s<seed>_b<budget>.json` (every request, its response, and the hidden ground truth joined by correlation ID). LLM runs encode the provider, model and sampling settings in the filename so configurations never overwrite each other.

## The LLM variant in practice

Three providers sit behind one interface (`fuzzer/llm_providers.py`): **`anthropic`**, **`openai`**, and **`local`** (a llama.cpp server on your own machine). Full usage: **[docs/LLM_HARNESS.md](docs/LLM_HARNESS.md)**.

- **Black-box**, like every other strategy: the model sees only status codes and response text.
- **Security.** Each provider is locked to its own host (local is 127.0.0.1 only); redirects are never followed; keys come only from `.env` and never reach run files or logs; an HTTP 4xx aborts the run instead of silently falling back to the baseline.
- **Cost logged.** Tokens, latency, and (with prices in `.env`) dollars are saved per run; `scripts/compare_strategies.py` prints a cost-and-efficiency table.
- **Model discovery.** `uv run python -m fuzzer llm-models` lists the models your key can use; `ANTHROPIC_MODEL=auto` picks one for you.

Copy `.env.example` to `.env` (git-ignored) and fill in only the providers you will use.

## CLI options

| Option | Default | Meaning |
|---|---|---|
| `--target` | required | `flask_app` (A), `vuln_site` (B), `shop` (C) |
| `--strategy` | `baseline` | `baseline`, `ml`, `bandit`, `llm` |
| `--budget` | 1000 | Exact number of requests |
| `--seed` | 42 | Random seed (same seed = same payload sequence for the non-LLM strategies) |
| `--wordlist` | `data/wordlists/mini.txt` | Ignored by `llm` (it gets no wordlist) |
| `--out-dir` | `results` | Where the run JSON is written |
| `--llm-*` | - | Provider, model, sampling, feedback, batch size, payload shape (`--llm-shape strict|free`), prices (see `docs/LLM_HARNESS.md`) |

Commands: `run`, `llm-check` (test a provider), `llm-models` (list available models). `scripts/run_matrix.py` runs the full seed matrix; `scripts/compare_strategies.py` scores every strategy against the baseline.

## Reproduce the experiment

```bash
uv run pytest -q
uv run python scripts/freeze_check.py          # Site C unchanged since its freeze

# the full matrix (start all three targets first), then the comparison
uv run python scripts/run_matrix.py --strategies baseline ml bandit --seeds $(seq 42 71) --resume
uv run python scripts/run_matrix.py --strategies llm --llm-provider anthropic --seeds $(seq 42 71) --yes --resume
uv run python scripts/compare_strategies.py --csv results/summary.csv > results/compare.txt

# figures
uv run --with matplotlib python scripts/make_figures.py                            # fig1-fig4  (Sprint 1)
uv run --with matplotlib --with pandas python scripts/make_figures_sprint2.py      # fig5-fig8  (Sprint 2)
uv run --with matplotlib --with pandas python scripts/make_figures_sprint3.py      # fig9-fig13 (Sprint 3)
```

The raw per-run JSON (`results/matrix/` and friends, hundreds of MB) is **not** committed; `results/summary.csv` holds one small row per run and `results/compare.txt` the scored tables.

## Repository layout

```
fuzzer/        core loop, mutators, strategies, CLI (python -m fuzzer)
               llm_providers.py / llm_strategy.py / llm_cli.py = the LLM variant
targets/       flask_app (A), vuln_site (B), shop_site (C), each with server logs
scripts/       run_matrix, compare_strategies, summarize_results, freeze_check,
               cheapest_test, make_figures[_sprint2|_sprint3], verify_dvwa.sh
data/wordlists mini.txt, mini_token.txt, informed.txt, shop_docs.txt
tests/         pytest suite
results/       summary.csv + compare.txt committed; raw run folders are git-ignored
docs/          sprint reports, CONCLUSIONS, SITE_C, LLM_HARNESS, figures/, slides/
trash/         quarantined files (git-ignored; safe to delete once you're sure)
```

## Documentation

| File | What it is |
|---|---|
| [docs/CONCLUSIONS.md](docs/CONCLUSIONS.md) | Running, plain-language summary across all sprints |
| [docs/SPRINT1.md](docs/SPRINT1.md) | Baseline, the first two targets, pre-registered metric and decision rule |
| [docs/SPRINT2.md](docs/SPRINT2.md) | ML scorer and bandit vs baseline on Sites A, B, C |
| [docs/SPRINT3_STATUS.md](docs/SPRINT3_STATUS.md) | Sprint 3: the LLM harness, Site A result, the Sites B/C failure, and what's left |
| [docs/LLM_HARNESS.md](docs/LLM_HARNESS.md) | How to run the LLM variant: providers, options, cost, security |
| [docs/SITE_C.md](docs/SITE_C.md) | Site C design, planted bugs, freeze, and predictions |
| [docs/slides/](docs/slides/) | Sprint 1, 2, 3 presentation decks (PDF; Sprint 3 also as editable .pptx) |
| [docs/TEAM.md](docs/TEAM.md) · [docs/Faculty-List.md](docs/Faculty-List.md) · [docs/AI-Review-Log.md](docs/AI-Review-Log.md) | Course administration and review log |

## Safety

The fuzzer refuses any target that is not `localhost` / `127.0.0.1`, and the LLM providers refuse any non-local host beyond their own API. Only test systems you own or are authorized to test. The LLM sees synthetic local-target data only; do not point it at a real system. API keys live in `.env` (never committed).

## Roadmap

- **Sprints 1-3 (built):** baseline, ML scorer, bandit, LLM generator; three instrumented targets; oracle; harness; cost logging; target hardening (per-query time limit); 222 tests (`uv run pytest -q`: 221 pass, 1 skipped unless matplotlib is installed).
- **Next:** pre-register the free-shape harness and run it on all three sites with 30 seeds, plus a no-feedback control, a context-equalized baseline, and Site A to 30 seeds. Details in [docs/SPRINT3_STATUS.md](docs/SPRINT3_STATUS.md).
- **Later:** benchmark against an industry-standard fuzzer (AFL++) and try other models.
