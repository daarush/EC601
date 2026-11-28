# Documentation index

Start with **CONCLUSIONS.md** for the final verdict and the numbers behind it, then the sprint reports for detail. The project README is one level up ([../README.md](../README.md)).

| File | What it is |
|---|---|
| `CONCLUSIONS.md` | Final verdict per strategy and site (pre-registered tests and bug-level counts), followed by the sprint-by-sprint record. |
| `SPRINT1.md` | Sprint 1: baseline fuzzer, Sites A and B, experiment design, and the **pre-registered metric and decision rule** (sections 7-8). |
| `SPRINT2.md` | Sprint 2: the online-learning variants (ML scorer, bandit) vs the baseline on Sites A, B and C. |
| `SPRINT3.md` | Sprint 3: the LLM generator on all three sites, the target hang fix, the exploratory free-shape follow-up, cost, and next steps. |
| `SITE_C.md` | Site C ("shop"): design, planted bugs, calibration, freeze (and the Sprint 3 amendment), predictions written before the runs, and how they scored. |
| `site_c.freeze.json` | SHA-256 hashes of everything that defines Site C. `tests/test_site_c_frozen.py` fails if any of it changes. |
| `LLM_HARNESS.md` | How to run the LLM variant: providers, CLI options, payload shape, cost/token metrics, security model. |
| `AI-Review-Log.md` | AI cross-review of the Sprint 1 plan and the log of AI-assisted work. |
| `TEAM.md`, `Faculty-List.md` | Course administration (team, roles, AI contributors). |
| `slides/` | Sprint presentation decks (PDF). |
| `figures/` | `fig1-fig4`: Sprint 1 (`scripts/make_figures.py`). `fig5-fig8`: Sprint 2 (`scripts/make_figures_sprint2.py`). `fig9-fig13`: Sprint 3 (`scripts/make_figures_sprint3.py`). |
| `archive/SPRINT3_STATUS.md` | Working handoff notes from during Sprint 3. Superseded by `SPRINT3.md`; kept for the record. |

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
uv run --with matplotlib python scripts/make_figures.py                           # fig1-fig4
uv run --with matplotlib --with pandas python scripts/make_figures_sprint2.py     # fig5-fig8
uv run --with matplotlib --with pandas python scripts/make_figures_sprint3.py     # fig9-fig13
```
Raw per-run logs are not in git; download `ec601-raw-results.zip` from the repo's `v1.0-final` release and unzip it in the repo root.
