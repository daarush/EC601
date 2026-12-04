# AI-Assisted Web Fuzzing

EC 601 research project by Aarush Duvvuri. A controlled experiment that asks one question:

> **When you add "AI" to a web fuzzer, does it actually find more bugs, or does it just look like it does?**

## What this project does

A **fuzzer** is a tool that tests a website by sending it thousands of automatically generated, often weird, inputs and watching for ones that break something: a crash, an error page, a security hole. Classic fuzzers make their inputs mostly at random.

I claim that adding machine learning or a large language model (LLM, like ChatGPT or Claude) makes fuzzers much smarter. This project tests that claim fairly. It builds **one** fuzzer and swaps out only the part that decides *what to send next*, giving four versions:

| Fuzzer | In one sentence |
|---|---|
| **Baseline** | Makes random changes to a starting input, using a list of words it's given. Never learns. |
| **ML scorer** | Generates 20 options each turn, and a small model trained on the run so far picks the most promising one. |
| **Bandit** | Keeps score of which kinds of changes have paid off, and does more of those. |
| **LLM** | An AI model (Claude Haiku) reads the website's error messages and writes new inputs itself. No word list. |

Each version got the **same 1,000 tries** against the **same three practice websites** we built, each hiding known bugs:

- **Site A (hard):** the bug is behind a "password-shaped" format the fuzzer has to figure out from error messages.
- **Site B (easy):** a classic database bug (SQL injection) that almost anything can find.
- **Site C (realistic):** a checkout form with several hidden bugs, built so that a smarter fuzzer *could* win.

The rules for "who wins" were written down **before** any results came in, so the result couldn't be cherry-picked afterward.

## So who won?

**Short answer: the LLM is the only version that ever beat the plain baseline, and it did so clearly on the hardest site. The machine-learning versions never did.**

| | Site A (hard) | Site B (easy) | Site C (realistic) | Overall |
|---|---|---|---|---|
| **Baseline** | Found the hidden bug in **0 / 90** runs | Found the bug in **30 / 30** | Found the database bug in **50 / 60** | The reference point |
| **ML scorer** | **5 / 90** | **30 / 30** | **48 / 60** | **Never beat the baseline** (0 of 6 tests) |
| **Bandit** | **1 / 90** | **30 / 30** | **48 / 60** | **Never beat the baseline** (0 of 6 tests) |
| **LLM** | **10 / 10** | **30 / 30** | **30 / 30** | **Won on Site A** (3 of 3 tests); **lost on B and C** under the original rules |

What that means in plain terms:

- **On the hard site, the LLM won outright.** It read the error messages, worked out the hidden format, and hit the bug every single time. The other three almost never got past the front door.
- **On the easy and realistic sites, the LLM went deeper and faster, but found fewer *kinds* of problems.** It hit its first interesting result on try 1-5 (the baseline needed 60-300), but the rules we gave it forced every input to be neat and complete. That meant it could never trigger the "you left a field out" or "that's the wrong type" errors that a messy random fuzzer gets for free.
- **When we loosened that rule** (a follow-up test, decided after seeing the data, so treat it as a strong hint rather than proof), the LLM **won on Site C** and **tied on Site B**. Site B is a tie because every fuzzer already finds everything there.
- **The machine-learning versions aimed better but didn't find more.** The ML scorer reached the vulnerable code more often and triggered Site B's bug about 10x as many times, but it kept finding the *same* bugs, not new ones.
- **One bug no one found:** a Site C crash that needs the exact word `SAVE` was found in **0** runs by every fuzzer.
- **Cost:** all 90 LLM runs together cost **$15.25** in API fees. The other three are free to run.

**Takeaway:** an LLM can crack input formats that random and ML-based fuzzers can't. Whether it also finds a *wider* range of bugs depends heavily on how much freedom the testing harness gives it.

![Pre-registered verdict for every fuzzer on every site](docs/figures/fig11_sprint3_primary_all_sites.png)

### Pros and cons of each fuzzer

| Fuzzer | Pros | Cons |
|---|---|---|
| **Baseline** | Free, fast, fully repeatable; sends lots of messy inputs, which surfaces many *kinds* of errors | Blind: can't get past a check unless the word list already holds the answer (0 / 90 on Site A) |
| **ML scorer** | Free; learns during the run; hits the vulnerable code much more often | Mostly re-finds the same bugs; never beat the baseline on the main test; adds complexity |
| **Bandit** | Free; very simple; learns which kinds of changes pay off | Barely different from the baseline in practice; never beat it on the main test |
| **LLM** | Reads error messages and invents the right format (10 / 10 on Site A); reaches bugs in the first few tries; no word list needed | Costs money per run; not exactly repeatable; only as broad as the harness lets it be; one model tested |

### What this does *not* prove

The three sites are small practice apps we built ourselves, only one LLM (Claude Haiku 5.5) was tested, and Site A has 10 LLM runs rather than 30. These results are strong evidence *for these setups*, not a guarantee for real-world websites. Additional Details: [docs/CONCLUSIONS.md](docs/CONCLUSIONS.md).

---

# Technical details

## Method in brief

- **Black-box loop.** Every strategy picks a payload, sends one HTTP request, sees only the status code and body, and repeats for exactly **1,000 requests**. Seeds 42-71 (30 per cell).
- **Hidden ground truth.** Each target logs, per correlation ID, how deep the request got, whether it reached the sink, and which outcome it caused. That log is only read after the run, for scoring.
- **Pre-registered metric.** The primary metric is outcome-coverage AUC (distinct outcomes discovered over the budget). A variant **helps** only if Mann-Whitney p < 0.05 **and** Vargha-Delaney A12 >= 0.64. The metric and rule are defined in [docs/SPRINT1.md](docs/SPRINT1.md) (sections 7-8).
- **Site C** was calibrated on the baseline only, frozen (SHA-256 hash-checked by a test), and its predictions were written before any learner ran: [docs/SITE_C.md](docs/SITE_C.md).

Full numbers: [docs/CONCLUSIONS.md](docs/CONCLUSIONS.md) and [`results/compare.txt`](results/compare.txt).

## Results by sprint

| Sprint | What was built | Headline result | Report |
|---|---|---|---|
| 1 | Baseline fuzzer, Sites A and B, harness, metric | Site A is genuinely hard: 0 / 5,000 baseline requests reach the bug; Site B's injection is found in ~65 requests | [SPRINT1.md](docs/SPRINT1.md) |
| 2 | ML scorer, bandit, Site C | 0 / 12 comparisons beat the baseline; ML reaches the sink more often but finds no more outcome kinds | [SPRINT2.md](docs/SPRINT2.md) |
| 3 | LLM generator (Claude Haiku 5.5), target hardening | Site A: HELPS 3 / 3 (A12 0.86-1.00). B/C: HURTS 3 / 3 (strict schema). Exploratory free shape: C HELPS, B tie | [SPRINT3.md](docs/SPRINT3.md) |

Slides for each sprint: [docs/slides/](docs/slides/). LLM harness (providers, options, cost, security): [docs/LLM_HARNESS.md](docs/LLM_HARNESS.md).

## Quickstart

```bash
# Install uv: https://docs.astral.sh/uv/
git clone https://github.com/daarush/EC601.git && cd EC601
uv sync
uv run pytest -q                      # 227 tests; without matplotlib one 6-test figure module is skipped (221 pass, 1 skipped)

# start the targets (one terminal each)
uv run python targets/flask_app/app.py     # Site A, port 5000
uv run python targets/vuln_site/app.py     # Site B, port 5001
uv run python targets/shop_site/app.py     # Site C, port 5002

# one run (strategy: baseline | ml | bandit | llm; target: flask_app | vuln_site | shop)
uv run python -m fuzzer run --target flask_app --strategy baseline --budget 1000 --seed 42
```

The LLM strategy needs an API key in `.env` (copy `.env.example`). See [docs/LLM_HARNESS.md](docs/LLM_HARNESS.md).

## Reproduce the experiment

```bash
uv run python scripts/freeze_check.py      # Site C unchanged since its freeze
uv run python scripts/run_matrix.py --strategies baseline ml bandit --seeds $(seq 42 71) --resume
uv run python scripts/run_matrix.py --strategies llm --llm-provider anthropic --seeds $(seq 42 71) --yes --resume
uv run python scripts/compare_strategies.py --csv results/summary.csv > results/compare.txt

uv run --with matplotlib python scripts/make_figures.py                         # fig1-fig4
uv run --with matplotlib --with pandas python scripts/make_figures_sprint2.py   # fig5-fig8
uv run --with matplotlib --with pandas python scripts/make_figures_sprint3.py   # fig9-fig13
```

**Raw data.** The per-run JSON logs (~430 MB, 709 runs) are not in git. They're in `ec601-raw-results.zip` on the [v1.0-final release](https://github.com/daarush/EC601/releases). `results/summary.csv` (one row per run) and `results/compare.txt` (scored tables) are committed.

## Repository layout

```
fuzzer/        core loop, mutators, strategies (baseline, ml, bandit, llm), CLI
targets/       flask_app (Site A), vuln_site (Site B), shop_site (Site C)
scripts/       run_matrix, compare_strategies, figure scripts, freeze_check, Sprint 1 helpers
data/wordlists word lists for the non-LLM strategies
tests/         pytest suite
results/       summary.csv, compare.txt, and the Sprint 1 cheapest-test runs
docs/          sprint reports, CONCLUSIONS, SITE_C, LLM_HARNESS, figures/, slides/, archive/
```

Full documentation index: [docs/README.md](docs/README.md).

## Safety

The fuzzer refuses any target that is not `localhost` / `127.0.0.1`, and the LLM client only talks to its own provider's API. Only test systems you own or are authorized to test. API keys stay in `.env`, which is never committed.

## Future work

Pre-register the free-shape harness and run it on all three sites with 30 seeds; a no-feedback LLM control; a context-equalized baseline; Site A to 30 LLM seeds; a second LLM. Details: [docs/SPRINT3.md](docs/SPRINT3.md).

## References

Per-paper notes on what each one contributes and where it falls short for web fuzzing: [docs/SPRINT1.md](docs/SPRINT1.md) (section 9).

### Fuzzing research

1. V. J. M. Manès et al., "The Art, Science, and Engineering of Fuzzing: A Survey," *IEEE TSE*, vol. 47, no. 11, 2021. [IEEE Xplore](https://ieeexplore.ieee.org/document/8863940) · doi:10.1109/TSE.2019.2946563
2. S. Gan et al., "CollAFL: Path Sensitive Fuzzing," *IEEE S&P*, 2018. [IEEE CS](https://www.computer.org/csdl/proceedings-article/sp/2018/435301a679/12OmNBKEyoL) · doi:10.1109/SP.2018.00040
3. A. Fioraldi, A. Mantovani, D. Maier, D. Balzarotti, "Dissecting American Fuzzy Lop: A FuzzBench Evaluation," *ACM TOSEM*, vol. 32, no. 2, 2023. [ACM DL](https://dl.acm.org/doi/10.1145/3580596) · doi:10.1145/3580596
4. A. Fioraldi, D. Maier, H. Eißfeldt, M. Heuse, "AFL++: Combining Incremental Steps of Fuzzing Research," *USENIX WOOT*, 2020. [USENIX](https://www.usenix.org/conference/woot20/presentation/fioraldi)
5. M. Böhme, V.-T. Pham, A. Roychoudhury, "Coverage-Based Greybox Fuzzing as Markov Chain," *IEEE TSE*, 2019. [IEEE Xplore](https://ieeexplore.ieee.org/document/8233151)
6. R. Meng, M. Mirchev, M. Böhme, A. Roychoudhury, "Large Language Model guided Protocol Fuzzing" (ChatAFL), *NDSS*, 2024. [NDSS](https://www.ndss-symposium.org/ndss-paper/large-language-model-guided-protocol-fuzzing/)
7. C. S. Xia, M. Paltenghi, J. L. Tian, M. Pradel, L. Zhang, "Fuzz4All: Universal Fuzzing with Large Language Models," *ICSE*, 2024. [arXiv](https://arxiv.org/abs/2308.04748)
8. G. J. C. da Silva, C. B. Westphall, "A Survey of Large Language Models in Cybersecurity," arXiv:2402.16968, 2024. [arXiv](https://arxiv.org/abs/2402.16968)
9. P. Godefroid, A. Kiezun, M. Y. Levin, "Grammar-based Whitebox Fuzzing," *PLDI*, 2008. [ACM DL](https://dl.acm.org/doi/10.1145/1375581.1375607)
10. Google, [OSS-Fuzz](https://github.com/google/oss-fuzz) and [FuzzBench](https://fuzzbench.com/).

### Statistics (decision rule)

11. H. B. Mann, D. R. Whitney, "On a Test of Whether One of Two Random Variables is Stochastically Larger than the Other," *Annals of Mathematical Statistics*, vol. 18, no. 1, 1947. doi:10.1214/aoms/1177730491
12. A. Vargha, H. D. Delaney, "A Critique and Improvement of the CL Common Language Effect Size Statistics of McGraw and Wong," *J. Educational and Behavioral Statistics*, vol. 25, no. 2, 2000. doi:10.3102/10769986025002101 (source of the A12 statistic; 0.64 is its "medium" effect threshold)

### Tools, libraries, and APIs

- [Flask](https://flask.palletsprojects.com/): the three target sites
- [HTTPX](https://www.python-httpx.org/): HTTP client for the fuzzer and LLM providers
- [scikit-learn](https://scikit-learn.org/): ML scorer (`sklearn.ensemble`)
- [SciPy](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.mannwhitneyu.html): Mann-Whitney U and Fisher exact tests in `scripts/compare_strategies.py`
- [Anthropic Messages API](https://docs.claude.com/en/api/messages): LLM strategy (Claude Haiku 5.5)
- [OpenAI Chat Completions API](https://platform.openai.com/docs/api-reference/chat): alternative LLM provider
- [DVWA](https://github.com/digininja/DVWA): external environment smoke test (`scripts/verify_dvwa.sh`)
- [uv](https://docs.astral.sh/uv/): environment and dependency management

## Credits

Built by Aarush Duvvuri for EC 601 (Boston University). AI assistance, as required by the course: Claude (Anthropic) for code, analysis, and documentation, and Qwen for plan review. All AI work was reviewed by the author. See [docs/TEAM.md](docs/TEAM.md) and [docs/AI-Review-Log.md](docs/AI-Review-Log.md).
