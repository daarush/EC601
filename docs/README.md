# Documentation index

Start with **CONCLUSIONS.md** for the plain-language results, then the sprint reports for detail. The project README is one level up ([../README.md](../README.md)).

| File | What it is |
|---|---|
| `CONCLUSIONS.md` | Running summary across sprints, per target. Includes the Sprint 3 LLM result on Site A. |
| `SPRINT1.md` | Sprint 1: the baseline fuzzer, the first two targets (Sites A and B), the experiment design, and the **pre-registered metric and decision rule** (sections 7-8). |
| `SPRINT2.md` | Sprint 2: the two from-scratch learning variants (ML scorer, bandit) vs the baseline on Sites A, B and C. Results, interpretation, deviations. |
| `SPRINT3_STATUS.md` | Sprint 3: the multi-provider LLM harness, the Site A result, the Sites B/C denial-of-service failure, data/file state, and the outstanding work (the handoff doc). |
| `LLM_HARNESS.md` | How to run the LLM variant: the three providers, CLI options, cost/token metrics, and the security model. |
| `SITE_C.md` | Site C ("shop"): design, planted bugs, baseline calibration, freeze, **predictions written before the run**, and the results scored against them. |
| `site_c.freeze.json` | SHA-256 hashes of everything that defines Site C. A test fails if any of it changes after the freeze. |
| `AI-Review-Log.md` | Cross-review of the Sprint 1 plan, plus the Sprint 2 log of AI-assisted work. |
| `TEAM.md`, `Faculty-List.md` | Course administration. |
| `slides/` | Presentation decks: `Sprint1 - Slides.pdf`, `Sprint2 - Slides.pdf`, `Sprint3 - Slides.pdf` (+ editable `.pptx`). |
| `figures/` | `fig1-fig4`: Sprint 1 (`scripts/make_figures.py`). `fig5-fig8`: Sprint 2 (`scripts/make_figures_sprint2.py`). `fig9-fig10`: Sprint 3 (`scripts/make_figures_sprint3.py`). |

## Reproducing the results
```
# targets (one terminal each)
uv run python targets/flask_app/app.py        # Site A, port 5000
uv run python targets/vuln_site/app.py        # Site B, port 5001
uv run python targets/shop_site/app.py        # Site C, port 5002

uv run pytest -q                                                                  # tests
uv run python scripts/freeze_check.py                                             # Site C unchanged since the freeze
uv run python scripts/run_matrix.py --strategies baseline ml bandit --seeds $(seq 42 71) --resume
uv run python scripts/run_matrix.py --strategies llm --llm-provider anthropic --seeds $(seq 42 71) --yes --resume
uv run python scripts/compare_strategies.py --csv results/summary.csv > results/compare.txt
uv run --with matplotlib python scripts/make_figures.py                           # fig1-fig4 (Sprint 1 data)
uv run --with matplotlib --with pandas python scripts/make_figures_sprint2.py     # fig5-fig8
uv run --with matplotlib --with pandas python scripts/make_figures_sprint3.py     # fig9-fig10
```
The raw run files (`results/matrix/` and the other run folders, hundreds of MB) are not committed; `results/summary.csv` holds one small row per run.

## Status (Sprint 3)
The LLM variant is run on **Site A** (first fuzzer to beat the baseline on the primary metric). **Sites B and C are blocked:** the LLM's injection payloads take the target servers down, so those runs are excluded until the targets are hardened. Full detail and the to-do list: `SPRINT3_STATUS.md`.
