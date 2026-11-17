"""compare_strategies.py - baseline vs ML vs bandit vs LLM on the saved matrix runs.

    uv run python scripts/compare_strategies.py                 # reads results/matrix
    uv run python scripts/compare_strategies.py results/matrix
    uv run python scripts/compare_strategies.py --csv results/summary.csv   # also export one small row per run

For every (target, wordlist) cell and every non-baseline strategy it prints, per metric, the median
[mean] of both, the Vargha-Delaney A12 effect size (P(strategy > baseline); 0.5 = no difference) and the
Mann-Whitney U p-value. The LLM strategy never sees a wordlist, so its runs (saved with wordlist "none")
are compared against the baseline of every wordlist of the same target. LLM cost is reported at the end.

A DECISION block applies the pre-registered rule on outcome_auc: a variant "HELPS" only if Mann-Whitney
p < 0.05 and A12 >= 0.64 ("HURTS" if p < 0.05 and A12 <= 0.36). It also reports the bug-level view: in how
many runs the planted bug (an HTTP 500) was triggered at all, with a Fisher exact test (the pivot rule in
SPRINT1.md section 7 asks whether a variant reaches an error class the baseline cannot).

Read the metrics in this order:
  outcome_auc         PRE-REGISTERED PRIMARY METRIC (SPRINT1.md section 8): area under the discovery curve of
                      distinct server-side outcomes over the budget (mean #outcomes seen after each request;
                      higher = outcomes found earlier and more of them). Needs the per-request records.
  distinct_outcomes   do we reach MORE KINDS of server behaviour at the end of the budget?
  first_interesting   requests until the first interesting response (None => censored at budget + 1;
                      LOWER is better, so A12 < 0.5 favours the strategy here)
  sink_hits           requests that reached the vulnerable code (yield, rewards exploitation)
  interesting_total   interesting responses found (yield; counts duplicates of the same finding)
"""
import argparse
import csv
import json
import sys
from collections import defaultdict
from itertools import product
from pathlib import Path

import numpy as np

try:
    from scipy.stats import fisher_exact, mannwhitneyu
except ImportError:                      # scipy optional: p-values are skipped without it
    mannwhitneyu = fisher_exact = None

SUMMARY_METRICS = ["distinct_outcomes", "first_interesting", "sink_hits", "interesting_total"]
METRICS = ["outcome_auc"] + SUMMARY_METRICS
COMPARED = ["ml", "bandit", "llm"]       # kept for reference; compared() below also picks up every llm_* run name


def compared(strategies):
    """Strategies to put against the baseline: ml, bandit, then every LLM variant (run names start with 'llm')."""
    return [n for n in ("ml", "bandit") if n in strategies] + sorted(n for n in strategies if n.startswith("llm"))
# Planted bugs with known server-side outcome labels (ground truth), per target. Site C's last entry is a TRIPWIRE:
# it needs a secret HMAC, so no black-box strategy may ever trigger it; if one does, something is leaking.
BUG_OUTCOMES = {"shop": ["sqli_error", "coupon_parser_crash", "express_zero_division", "premium_crash"]}
TRIPWIRE = "premium_crash"


def a12(x, y):
    return float(np.mean([(xi > yi) + 0.5 * (xi == yi) for xi, yi in product(x, y)]))


def outcome_auc(records, budget):
    """Mean number of distinct server outcomes seen after each of the first `budget` requests."""
    seen, total, n = set(), 0, 0
    for r in sorted(records, key=lambda r: r.get("i", 0))[:budget]:
        if r.get("outcome") is not None:
            seen.add(r["outcome"])
        total += len(seen)
        n += 1
    if n == 0:
        return None
    return (total + len(seen) * (budget - n)) / budget      # a short run keeps its final count


def n_500(summary):
    sc = summary.get("status_counts", {})
    return sc.get(500, sc.get("500", 0))


def pvalue(m, b):
    if not mannwhitneyu:
        return None
    try:
        return float(mannwhitneyu(m, b, alternative="two-sided").pvalue)
    except ValueError:               # all values identical
        return 1.0


def verdict(p, a):
    """The pre-registered decision rule (SPRINT1.md section 8)."""
    if p is None:
        return "n/a (scipy missing)"
    if p < 0.05 and a >= 0.64:
        return "HELPS"
    if p < 0.05 and a <= 0.36:
        return "HURTS"
    return "no evidence"


LLM_COLUMNS = ["llm_total_tokens", "llm_tokens_per_request", "llm_reasoning_tokens", "llm_cost_usd",
               "llm_latency_ms_mean", "llm_fallback_payloads", "llm_refusals", "tokens_per_outcome",
               "cost_usd_per_outcome"]


def _llm_row(m, s):
    """Per-run LLM cost columns (None for non-LLM runs, so every CSV row has the same columns)."""
    if not m["strategy"].startswith("llm"):
        return dict.fromkeys(LLM_COLUMNS)
    p = m.get("params", {})
    u, mt = p.get("usage", {}), p.get("metrics", {})
    total = mt.get("total_tokens", u.get("input_tokens", 0) + u.get("output_tokens", 0))
    cost = u.get("cost_usd")
    outs = s.get("distinct_outcomes") or 0
    return dict(llm_total_tokens=total, llm_tokens_per_request=mt.get("tokens_per_request"),
                llm_reasoning_tokens=u.get("reasoning_tokens", 0), llm_cost_usd=cost,
                llm_latency_ms_mean=mt.get("latency_ms_mean"), llm_fallback_payloads=u.get("fallback_payloads", 0),
                llm_refusals=u.get("refusals", 0),
                tokens_per_outcome=round(total / outs, 1) if outs else None,
                cost_usd_per_outcome=round(cost / outs, 6) if outs and cost is not None else None)


def load(out_dir):
    cells = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    llm_usage = defaultdict(list)                       # (target, llm run name) -> [per-run dicts]
    rows = []                                           # one flat row per run (for --csv)
    for p in sorted(Path(out_dir).glob("run_*.json")):
        d = json.loads(p.read_text())
        m, s = d["meta"], d["summary"]
        auc = outcome_auc(d.get("records", []), m["budget"])
        outs = {r.get("outcome") for r in d.get("records", []) if r.get("outcome")}
        bugs = sorted(outs & set(BUG_OUTCOMES.get(m["target"], [])))
        rows.append(dict(target=m["target"], wordlist=m.get("wordlist", "-"), strategy=m["strategy"],
                         seed=m["seed"], budget=m["budget"], outcome_auc=None if auc is None else round(auc, 3),
                         **{k: s[k] for k in SUMMARY_METRICS}, bug_500s=n_500(s),
                         sink_rate=round(s["sink_hits"] / m["budget"], 4), bugs_found=";".join(bugs),
                         **_llm_row(m, s)))
        store = cells[(m["target"], m.get("wordlist", "-"))][m["strategy"]]
        for k in SUMMARY_METRICS:
            v = s[k]
            if k == "first_interesting" and v is None:
                v = m["budget"] + 1       # censored: never found within the budget
            store[k].append(v)
        if auc is not None:
            store["outcome_auc"].append(auc)
        store["bug_found"].append(int(n_500(s) > 0))
        store["bug_sets"].append(bugs)
        if m["strategy"].startswith("llm"):
            p = m.get("params", {})
            llm_usage[(m["target"], m["strategy"])].append(dict(
                usage=p.get("usage", {}), metrics=p.get("metrics", {}), provider=p.get("provider"),
                distinct_outcomes=s["distinct_outcomes"], bugs=len([b for b in bugs if b != TRIPWIRE])))
    # The LLM is wordlist-independent: compare it against every wordlist cell of its target.
    for (target, wl) in list(cells):
        if wl == "none":
            continue
        for name, store in list(cells.get((target, "none"), {}).items()):
            if name.startswith("llm"):
                cells[(target, wl)][name] = store
    for key in [k for k in cells if k[1] == "none"]:
        del cells[key]
    return cells, llm_usage, rows


def row(cell, k, name, b, m):
    pv = pvalue(m, b)
    p = f"{pv:9.4f}" if pv is not None else "      n/a"
    print(f"{cell[0] + '/' + cell[1]:24}{name:36}{k:20}{np.median(b):9.1f} [{b.mean():7.2f}]"
          f"{np.median(m):9.1f} [{m.mean():7.2f}]{a12(m, b):7.2f}{p}  {len(b)}v{len(m)}")


def decision(cells):
    print("DECISION (pre-registered): primary metric outcome_auc; a variant HELPS only if p < 0.05 and A12 >= 0.64")
    print(f"{'cell':24}{'vs':36}{'A12':>6}{'p':>9}  {'verdict':13}{'runs with a 500 (planted bug): base vs strat':>46}  Fisher p")
    for cell, strategies in sorted(cells.items()):
        base = strategies.get("baseline")
        if not base:
            continue
        for name in compared(strategies):
            st = strategies[name]
            bb, sb = base["bug_found"], st["bug_found"]
            fp = ""
            if fisher_exact and bb and sb:
                fp = f"{fisher_exact([[sum(sb), len(sb) - sum(sb)], [sum(bb), len(bb) - sum(bb)]])[1]:.4f}"
            bugs = f"{sum(bb)}/{len(bb)} vs {sum(sb)}/{len(sb)}"
            if base["outcome_auc"] and st["outcome_auc"]:
                b, m = np.array(base["outcome_auc"], float), np.array(st["outcome_auc"], float)
                pv, a = pvalue(m, b), a12(m, b)
                ps = f"{pv:9.4f}" if pv is not None else "      n/a"
                print(f"{cell[0] + '/' + cell[1]:24}{name:36}{a:6.2f}{ps}  {verdict(pv, a):13}{bugs:>46}  {fp}")
            else:
                print(f"{cell[0] + '/' + cell[1]:24}{name:36}{'':6}{'':9}  {'no records':13}{bugs:>46}  {fp}")
    print()


def bug_table(cells):
    """Simple 'caught X vs Y' view: in how many runs did each strategy trigger each planted bug?"""
    for cell, strategies in sorted(cells.items()):
        bugs = BUG_OUTCOMES.get(cell[0])
        if not bugs or "baseline" not in strategies:
            continue
        names = ["baseline"] + compared(strategies)
        print(f"PLANTED BUGS TRIGGERED ({cell[0]}/{cell[1]}): runs that triggered each bug")
        print(f"  {'bug':24}" + "".join(f"{n[:34]:>36}" for n in names))
        for bug in bugs:
            counts = [(sum(bug in s for s in strategies[n]["bug_sets"]), len(strategies[n]["bug_sets"])) for n in names]
            tag = "   <- TRIPWIRE (must be 0)" if bug == TRIPWIRE else ""
            print(f"  {bug:24}" + "".join(f"{f'{c}/{n}':>36}" for c, n in counts) + tag)
            if bug == TRIPWIRE and any(c for c, _ in counts):
                print("  !! TRIPWIRE TRIGGERED: a strategy reached the bug that needs the secret. Investigate before "
                      "trusting ANY result on this target.")
        print()


def head_to_head(cells):
    """Every strategy against every other on the primary metric, per cell. Answers 'which LLM is best' and
    'LLM vs ML/bandit'. NOT part of the pre-registered rule (that is variant vs baseline): report as secondary."""
    print("HEAD-TO-HEAD on outcome_auc (secondary; A12 = P(row strategy > column strategy))")
    for cell, strategies in sorted(cells.items()):
        names = [n for n in ["baseline"] + compared(strategies) if strategies.get(n, {}).get("outcome_auc")]
        if len(names) < 3:
            continue
        print(f"  {cell[0]}/{cell[1]}")
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                x = np.array(strategies[a]["outcome_auc"], float)
                y = np.array(strategies[b]["outcome_auc"], float)
                pv = pvalue(x, y)
                ps = f"{pv:.4f}" if pv is not None else "n/a"
                print(f"    {a[:34]:36} vs {b[:34]:36} A12={a12(x, y):.2f}  p={ps}  ({len(x)}v{len(y)})")
    print()


def _mean(vals):
    vals = [v for v in vals if v is not None]
    return float(np.mean(vals)) if vals else None


def _fmt(v, spec, none="n/a"):
    return none if v is None else format(v, spec)


def llm_cost_table(llm_usage):
    """Cost and efficiency per (target, LLM config). Local models have no price: tokens and time only."""
    print("LLM COST AND EFFICIENCY (mean per run; totals are summed over all runs of that config)")
    for (target, name), runs in sorted(llm_usage.items()):
        U = lambda k: [r["usage"].get(k) for r in runs]
        M = lambda k: [r["metrics"].get(k) for r in runs]
        n = len(runs)
        tin, tout = [v or 0 for v in U("input_tokens")], [v or 0 for v in U("output_tokens")]
        tot = [a + b for a, b in zip(tin, tout)]
        costs = U("cost_usd")
        priced = any(c is not None for c in costs)
        outs = [r["distinct_outcomes"] for r in runs]
        bugs = sum(r["bugs"] for r in runs)
        print(f"  {target} / {name}  (n={n})")
        print(f"    tokens/run      in={np.mean(tin):,.0f}  out={np.mean(tout):,.0f}  total={np.mean(tot):,.0f}  "
              f"reasoning={_mean(U('reasoning_tokens')) or 0:,.0f}  ALL RUNS total={sum(tot):,}")
        print(f"    per unit        tokens/request={_fmt(_mean(M('tokens_per_request')), ',.1f')}  "
              f"tokens/call={_fmt(np.mean(tot) / max(_mean(U('calls')) or 1, 1e-9), ',.0f')}  "
              f"tokens/distinct outcome={_fmt(_mean([t / o if o else None for t, o in zip(tot, outs)]), ',.0f')}")
        if priced:
            c = [x or 0.0 for x in costs]
            print(f"    cost (USD)      per run={np.mean(c):.4f}  ALL RUNS={sum(c):.2f}  "
                  f"per 1k requests={_fmt(_mean(M('cost_per_1k_requests_usd')), '.4f')}  "
                  f"per distinct outcome={_fmt(_mean([x / o if o else None for x, o in zip(c, outs)]), '.5f')}  "
                  f"per planted-bug hit={_fmt(sum(c) / bugs if bugs else None, '.4f', 'no hits')}")
        else:
            print("    cost (USD)      not priced (local model, or no *_PRICE_* in .env): report tokens and time")
        print(f"    time            latency/call mean={_fmt(_mean(M('latency_ms_mean')), ',.0f')} ms  "
              f"p95={_fmt(_mean(M('latency_ms_p95')), ',.0f')} ms  LLM time/run={_fmt(_mean(M('llm_time_s')), ',.0f')} s  "
              f"share of run={_fmt(_mean(M('llm_time_share')), '.0%')}  "
              f"out tok/s={_fmt(_mean(M('output_tokens_per_s')), ',.1f')}"
              + (f"  server gen tok/s={_fmt(_mean(M('server_gen_tokens_per_s')), ',.1f')}"
                 if _mean(M("server_gen_tokens_per_s")) else ""))
        print(f"    quality         calls={_mean(U('calls')):.1f}  acceptance={_fmt(_mean(M('acceptance_rate')), '.0%')}  "
              f"duplicates={_fmt(_mean(M('duplicate_rate')), '.0%')}  invalid={_fmt(_mean(M('invalid_rate')), '.0%')}  "
              f"refusals={_mean(U('refusals')) or 0:.1f}  retries={_mean(U('retries')) or 0:.1f}  "
              f"failed_calls={_mean(U('failed_calls')) or 0:.1f}  fallback_payloads={_mean(U('fallback_payloads')) or 0:.1f}")
        if any((r["usage"].get("fallback_payloads") or 0) > 0 for r in runs):
            print("    WARNING: some payloads came from the baseline fallback (API failures); "
                  "those runs are not pure LLM runs.")
    print()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out_dir", nargs="?", default="results/matrix")
    ap.add_argument("--csv", help="also write one row per run (small; safe to commit) to this path")
    a = ap.parse_args()
    cells, llm_usage, rows = load(a.out_dir)
    if not cells:
        sys.exit(f"No run_*.json found in {a.out_dir}")
    if a.csv:
        Path(a.csv).parent.mkdir(parents=True, exist_ok=True)
        with open(a.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        print(f"wrote {len(rows)} rows to {a.csv}\n")
    print(f"{'cell':24}{'vs':36}{'metric':20}{'base med [mean]':>19}{'strat med [mean]':>19}{'A12':>7}{'p':>9}  n")
    for cell, strategies in sorted(cells.items()):
        if "baseline" not in strategies:
            print(f"{cell[0] + '/' + cell[1]:24}(no baseline runs)")
            continue
        for name in compared(strategies):
            for k in METRICS:
                if not strategies["baseline"][k] or not strategies[name][k]:
                    continue                      # e.g. outcome_auc when a run file has no records
                b = np.array(strategies["baseline"][k], float)
                m = np.array(strategies[name][k], float)
                row(cell, k, name, b, m)
        print()
    decision(cells)
    head_to_head(cells)
    bug_table(cells)
    if llm_usage:
        llm_cost_table(llm_usage)


if __name__ == "__main__":
    main()
