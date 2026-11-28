"""run_matrix.py - clean strategy matrix: every wordlist at the SAME budget, several seeds.

Start the targets you need first (one terminal each; with no --targets all three must be up):
    uv run python targets/flask_app/app.py      # Site A, port 5000
    uv run python targets/vuln_site/app.py      # Site B, port 5001
    uv run python targets/shop_site/app.py      # Site C, port 5002
Then:
    uv run python scripts/run_matrix.py                              # ML only, 1000 requests x seeds 42-46
    uv run python scripts/run_matrix.py --targets shop --strategies baseline ml bandit --seeds $(seq 42 71)   # Site C only
    uv run python scripts/run_matrix.py --strategies baseline ml     # re-run both (same seeds => same baseline payloads)
    uv run python scripts/run_matrix.py --seeds $(seq 42 71)         # 30 seeds (bash) for real statistics
    uv run python scripts/run_matrix.py --strategies bandit          # second ML variant (Thompson sampling), free to run
    uv run python scripts/run_matrix.py --strategies llm --llm-provider openai --seeds 42 43 44   # keys come from .env; costs tokens
    uv run python scripts/run_matrix.py ... --resume                 # skip runs whose file is already complete
    uv run python scripts/compare_strategies.py

Windows note: each request opens a new TCP connection (the Flask dev server does not keep them alive), and Windows
runs out of ephemeral ports after ~100k of them (WinError 10048). A run that hits this is redone from scratch after a
30 s wait (up to 10 times); `--resume` lets you restart a crashed matrix without redoing finished runs.

The baseline results already in results/matrix are valid for comparison: the baseline is unchanged and
deterministic per seed, so by default only the ML strategy is run. Use the SAME budget and seeds for all.

The LLM strategy never sees a wordlist, so it is run ONCE per target (saved with wordlist "none") and
compared against the baseline/ML result of every wordlist. Each LLM run logs tokens, latency and the
per-call transcript under meta.params. LLM sampling is not seeded: runs are not bit-reproducible.

Wordlists (data/wordlists/):
    mini        generic attack tokens, no knowledge of the target
    mini_token  mini + ONE extra line, the secret "SEARCH:" token  (the clean "informed" control)
    informed    legacy Sprint 1 list: smaller, different entries, includes SEARCH:hello
Output goes to results/matrix/ so the Sprint 1 files in results/ are untouched.
Each ML/LLM run also records its settings under meta.params for reproducibility.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # repo root, so `fuzzer` imports

from fuzzer.__main__ import load_strategy
from fuzzer.core import TargetHungError, _send, run, save, summarize
from fuzzer.llm_cli import MAX_UNCONFIRMED_CLOUD_RUNS, add_llm_args, configs_from_args, needs_confirmation, plan_text
from fuzzer.llm_providers import LLMFatalError, load_env, preflight
from fuzzer.targets import TARGETS

MATRIX = {
    "flask_app": ["mini", "mini_token", "informed"],
    "vuln_site": ["mini"],
    "shop": ["mini", "shop_docs"],          # Site C (frozen after baseline calibration; see docs/SITE_C.md)
}
STRATEGIES = ["baseline", "ml", "bandit", "llm"]
WORDLISTS = Path("data/wordlists")
RETRY_WAIT_S = 30        # how long to wait after the target refuses a connection
MAX_ATTEMPTS = 10        # whole-run retries per experiment before giving up


def target_is_up(t):
    try:
        httpx.get(t["logs_url"], timeout=3.0)
        return True
    except httpx.HTTPError:
        return False


def target_answers_seed(t) -> bool:
    """True if the target answers its known-good seed request in time. /logs never touches the DB, so a server
    whose DB is wedged by a runaway query still looks 'up' there; the seed request goes through the DB."""
    try:
        with httpx.Client(timeout=10.0) as c:
            _send(c, t, t["seed_request"])
        return True
    except httpx.HTTPError:
        return False


def run_path(out_dir, target, strategy, wordlist, seed, budget) -> Path:
    """Where fuzzer.core.save() will write this run (kept in sync by tests/test_run_matrix_resume.py)."""
    return Path(out_dir) / f"run_{target}_{strategy}_{wordlist}_s{seed}_b{budget}.json"


def is_complete(path: Path, budget: int) -> bool:
    """True if `path` is a fully written run: valid JSON with exactly `budget` records."""
    try:
        return len(json.loads(path.read_text())["records"]) == budget
    except (OSError, ValueError, KeyError, TypeError):
        return False


def run_with_retry(strategy_name, t, words, seed, budget, strategy_kwargs=None):
    """Run one experiment. If the TARGET refuses a connection (typically Windows ephemeral-port exhaustion,
    WinError 10048), wait, then redo the WHOLE run with a fresh strategy so no partial run contaminates the data.
    `strategy_kwargs` carries the LLMConfig for the llm strategy (LLMFatalError is never retried)."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        strat = load_strategy(strategy_name)(t["seed_request"], words, seed, **(strategy_kwargs or {}))
        try:
            return strat, run(t, strat, budget)
        except httpx.ConnectError as e:
            if attempt == MAX_ATTEMPTS:
                raise
            print(f"   target refused a connection ({e}); waiting {RETRY_WAIT_S}s, then redoing this run from "
                  f"scratch (attempt {attempt}/{MAX_ATTEMPTS})", flush=True)
            time.sleep(RETRY_WAIT_S)


def jobs(strategies, targets, llm_configs=()):
    """Yield (target, strategy, label, wordlist_label, words, strategy_kwargs).

    `label` is the name results are saved under: the strategy name, except for the LLM where it is the config's
    run name (provider/model/sampling), so different LLM configurations never overwrite each other.
    The LLM is wordlist-independent: one job per target per config, configs run one after another."""
    for target, wordlists in MATRIX.items():
        if target not in targets:
            continue
        for strategy in strategies:
            if strategy == "llm":
                for cfg in llm_configs:
                    yield target, strategy, cfg.run_name(), "none", [], {"config": cfg}
                continue
            for wl in wordlists:
                words = [w for w in (WORDLISTS / f"{wl}.txt").read_text(encoding="utf-8").splitlines() if w]
                yield target, strategy, strategy, wl, words, {}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--budget", type=int, default=1000)
    ap.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44, 45, 46])
    ap.add_argument("--strategies", nargs="+", choices=STRATEGIES, default=["ml"])
    ap.add_argument("--targets", nargs="+", choices=list(MATRIX), default=list(MATRIX),
                    help="which targets to run (default: all; each must be up). Site C is called 'shop'.")
    ap.add_argument("--out-dir", default="results/matrix")
    ap.add_argument("--resume", action="store_true",
                    help="skip runs whose output file already exists and is complete (same code and seeds assumed)")
    ap.add_argument("--yes", action="store_true",
                    help=f"confirm a large cloud-API LLM sweep (more than {MAX_UNCONFIRMED_CLOUD_RUNS} runs)")
    add_llm_args(ap, multi=True)
    a = ap.parse_args()
    load_env()                       # .env (git-ignored) -> environment; API keys never appear on the command line

    for name in a.targets:
        if not target_is_up(TARGETS[name]):
            sys.exit(f"Target '{name}' is not running ({TARGETS[name]['logs_url']}). Start it first (see the top of this file).")

    llm_configs = []
    if "llm" in a.strategies:
        try:
            llm_configs = configs_from_args(a)
            for cfg in llm_configs:
                preflight(cfg)       # allowlist, key present, local server answering: no tokens spent
        except LLMFatalError as e:
            sys.exit(f"LLM setup error: {e}")
        text, llm_runs = plan_text(llm_configs, len(a.targets), len(a.seeds), a.budget)
        print(text, flush=True)
        if needs_confirmation(llm_configs, llm_runs) and not a.yes:
            sys.exit(f"{llm_runs} cloud-API runs will cost money. Re-run with --yes to confirm.")

    all_jobs = list(jobs(a.strategies, a.targets, llm_configs))
    total = len(all_jobs) * len(a.seeds)
    n = 0
    hung = {}                                    # target -> reason; its remaining runs are skipped, others continue
    for target, strategy_name, label, wl, words, kwargs in all_jobs:
        for seed in a.seeds:
            n += 1
            t = TARGETS[target]
            if a.resume and is_complete(run_path(a.out_dir, target, label, wl, seed, a.budget), a.budget):
                print(f"[{n}/{total}] skip (already complete): {run_path(a.out_dir, target, label, wl, seed, a.budget).name}")
                continue
            if target in hung:
                print(f"[{n}/{total}] skip ({target} is hung): {label} seed {seed}")
                continue
            if not target_answers_seed(t):
                hung[target] = "did not answer its seed request before a run"
                print(f"[{n}/{total}] {target} does not answer its seed request; its DB is probably wedged. Restart it."
                      f" Skipping its remaining runs.", flush=True)
                continue
            try:
                strat, records = run_with_retry(strategy_name, t, words, seed, a.budget, kwargs)
            except TargetHungError as e:
                hung[target] = str(e)
                print(f"[{n}/{total}] {e} Skipping {target}'s remaining runs.", flush=True)
                continue
            except LLMFatalError as e:
                sys.exit(f"[{n}/{total}] LLM run aborted ({label}, seed {seed}): {e}\n"
                         f"Nothing was saved for this run. Fix the cause and re-run with --resume.")
            path = save(records, target, strat.name, seed, a.budget, wordlist=wl,
                        out_dir=a.out_dir, params=getattr(strat, "params", None))
            s = summarize(records)
            extra = ""
            if strategy_name == "llm":
                u, mt = strat.usage, strat.metrics()
                cost = "n/a" if u["cost_usd"] is None else f"${u['cost_usd']:.4f}"
                extra = (f" llm_calls={u['calls']} (topups={u['topup_calls']}) dups={u['duplicate_payloads']} tokens={u['input_tokens']}+{u['output_tokens']}"
                         f" (={mt['total_tokens']:,}) fallbacks={u['fallback_payloads']} refusals={u['refusals']}"
                         f" cost={cost} llm_time={mt['llm_time_s']}s")
            print(f"[{n}/{total}] {path.name}: sink_hits={s['sink_hits']} "
                  f"first_interesting={s['first_interesting']} "
                  f"distinct_outcomes={s['distinct_outcomes']} 500s={s['status_counts'].get(500, 0)}"
                  f" timeouts={s['status_counts'].get(None, 0)}{extra}", flush=True)
    if hung:
        sys.exit("Finished, but these targets hung and were skipped (restart them, then re-run with --resume):\n  "
                 + "\n  ".join(f"{k}: {v}" for k, v in hung.items()))


if __name__ == "__main__":
    main()
