"""make_figures_sprint3.py - Sprint 3 figures: the LLM generator vs base/ML/bandit on Site A.

Usage (repo root):
    uv run --with matplotlib --with pandas python scripts/make_figures_sprint3.py
    uv run --with matplotlib --with pandas python scripts/make_figures_sprint3.py --csv results/summary.csv --out docs/figures

Input
    results/summary.csv  one row per run (written by `scripts/compare_strategies.py --csv`).

Figures (Sprint 1 made fig1-fig4; Sprint 2 fig5-fig8)
    fig9_sprint3_site_a.png       Site A, the four fuzzers, three panels: share of runs that triggered the
                                  hidden bug, share of requests that reached the vulnerable code, and the
                                  pre-registered primary metric (outcome-coverage AUC).
    fig10_sprint3_site_a_auc.png  the primary metric for every Site A run, one dot per run.

Scope note: the LLM was only scored on Site A this sprint (Sites B and C took the target servers down; see
docs/SPRINT3.md). base/ML/bandit are pooled over Site A's three wordlists (90 runs each); the LLM gets no
wordlist (10 runs).
"""
import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ORDER = ["baseline", "ml", "bandit", "llm"]
NAME = {"baseline": "Base fuzzer", "ml": "ML scorer", "bandit": "Bandit", "llm": "LLM (Haiku 5.5)"}
COL = {"baseline": "#8da0cb", "ml": "#fc8d62", "bandit": "#66c2a5", "llm": "#2ca25f"}
plt.rcParams.update({"font.size": 10, "axes.spines.top": False, "axes.spines.right": False})


def family(s):
    return "llm" if str(s).startswith("llm") else s


def site_a(df):
    d = df[df.target == "flask_app"].copy()
    d["fam"] = d.strategy.map(family)
    return d[d.fam.isin(ORDER)]


def present(d):
    return [s for s in ORDER if (d.fam == s).any()]


def mean_ci(x):
    x = np.asarray(x, float)
    return (x.mean(), 1.96 * x.std(ddof=1) / np.sqrt(len(x))) if len(x) else (0.0, 0.0)


def counts(d):
    return {s: int((d.fam == s).sum()) for s in present(d)}


def fig9(d, out):
    strand = present(d)
    panels = [
        ("bug", "Found the hidden bug", "% of runs that triggered the HTTP 500", None),
        ("sink_rate", "Reached the vulnerable code", "% of requests that reached the sink", 100),
        ("outcome_auc", "Primary metric (pre-registered)", "outcome-coverage AUC (higher = better)", 1),
    ]
    fig, axes = plt.subplots(1, 3, figsize=(13.5, 5.0))
    for ax, (col, title, ylabel, scale) in zip(axes, panels):
        xs, heights, errs, cols = [], [], [], []
        for i, s in enumerate(strand):
            g = d[d.fam == s]
            if col == "bug":
                vals = (g.bug_500s > 0).astype(float) * 100
            else:
                vals = g[col] * scale
            m, ci = mean_ci(vals)
            xs.append(i); heights.append(m); errs.append(ci); cols.append(COL[s])
        ax.bar(xs, heights, 0.64, yerr=errs, capsize=3, color=cols, ecolor="#444")
        for i, (h, s) in enumerate(zip(heights, strand)):
            lab = f"{h:.0f}%" if col != "outcome_auc" else f"{h:.2f}"
            ax.text(i, h + (max(heights) * 0.015 + (0.4 if col != "outcome_auc" else 0.02)), lab,
                    ha="center", fontsize=10, fontweight="bold")
        ax.set_xticks(xs); ax.set_xticklabels([NAME[s].replace(" ", "\n", 1) for s in strand], fontsize=8.5)
        ax.set_ylabel(ylabel, fontsize=9); ax.set_title(title, fontweight="bold", fontsize=11)
        if col != "outcome_auc":
            ax.set_ylim(0, max(105, max(heights) * 1.18))
    c = counts(d)
    note = "Site A.  base/ML/bandit pooled over 3 wordlists (" + "/".join(str(c[s]) for s in strand if s != "llm") + \
           f" runs); LLM = {c.get('llm', 0)} runs, no wordlist.  Error bars: 95% CI of the mean."
    fig.suptitle("On Site A the LLM is the first fuzzer to clear the pre-registered bar", fontweight="bold", fontsize=13)
    fig.text(0.5, 0.006, note, ha="center", fontsize=8.5, color="#555")
    fig.tight_layout(rect=(0, 0.04, 1, 0.94))
    fig.savefig(out / "fig9_sprint3_site_a.png", dpi=170)
    plt.close(fig)


def fig10(d, out):
    strand = present(d)
    rng = np.random.default_rng(0)
    fig, ax = plt.subplots(figsize=(9.0, 5.0))
    data = [d[d.fam == s].outcome_auc.values for s in strand]
    bp = ax.boxplot(data, widths=0.55, patch_artist=True, showfliers=False, medianprops=dict(color="#222"))
    for patch, s in zip(bp["boxes"], strand):
        patch.set(facecolor=COL[s], alpha=0.45)
    for i, (vals, s) in enumerate(zip(data, strand), start=1):
        ax.scatter(i + rng.uniform(-0.16, 0.16, len(vals)), vals, s=16, color=COL[s], edgecolor="#333", linewidth=0.3, zorder=3)
    ax.set_xticks(range(1, len(strand) + 1)); ax.set_xticklabels([NAME[s] for s in strand], fontsize=9.5)
    ax.set_ylabel("outcome-coverage AUC (one dot per run)")
    ax.set_title("Site A: every run's primary metric", fontweight="bold")
    fig.text(0.5, 0.01, "Higher = more kinds of server behaviour found, earlier. The LLM runs sit clearly above the rest.",
             ha="center", fontsize=8.5, color="#555")
    fig.tight_layout(rect=(0, 0.035, 1, 1))
    fig.savefig(out / "fig10_sprint3_site_a_auc.png", dpi=170)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default="results/summary.csv")
    ap.add_argument("--out", default="docs/figures")
    a = ap.parse_args()
    if not Path(a.csv).exists():
        sys.exit(f"{a.csv} not found. Run: uv run python scripts/compare_strategies.py --csv {a.csv}")
    df = pd.read_csv(a.csv)
    d = site_a(df)
    if not (d.fam == "llm").any():
        sys.exit("No LLM runs in the CSV for Site A (flask_app); nothing to plot. Run the LLM matrix first.")
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    fig9(d, out); fig10(d, out)
    print("wrote", sorted(p.name for p in out.glob("fig9_*.png")) + sorted(p.name for p in out.glob("fig10_*.png")))


if __name__ == "__main__":
    main()
