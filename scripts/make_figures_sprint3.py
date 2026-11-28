"""make_figures_sprint3.py - Sprint 3 figures: the LLM generator vs base/ML/bandit on Sites A, B and C.

Usage (repo root):
    uv run python scripts/compare_strategies.py --csv results/summary.csv    # refresh the per-run table first
    uv run --with matplotlib --with pandas python scripts/make_figures_sprint3.py

Inputs
    results/summary.csv   one row per run (written by `scripts/compare_strategies.py --csv`).
    results/matrix/*.json the per-request records (fig13 needs the server-side outcome of every request).

Figures (Sprint 1 made fig1-fig4; Sprint 2 fig5-fig8)
    fig9_sprint3_site_a.png        Site A: bug found / reached vulnerable code / primary metric, per fuzzer.
    fig10_sprint3_site_a_auc.png   Site A: the primary metric for every run, one dot per run.
    fig11_sprint3_primary_all_sites.png  the pre-registered primary metric on all three sites, with the verdict.
    fig12_sprint3_fast_and_deep.png      how fast (first interesting response) and how deep (share of requests
                                         that reached the vulnerable code) each fuzzer gets, per site.
    fig13_sprint3_outcome_map.png        Sites B and C: % of runs that reached each server outcome. Shows WHY the
                                         LLM loses the primary metric there (outcomes its payload schema cannot
                                         produce) and what it finds that nobody else does.

Fuzzer families: base/ML/bandit are pooled over each site's wordlists (the LLM gets no wordlist).
"LLM" is the pre-registered harness (strict payload shape). "LLM, free shape" (--llm-shape free) is plotted
next to it automatically once those runs exist; it is an exploratory variant, NOT the pre-registered result.
"""
import argparse
import glob
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

try:
    from scipy.stats import mannwhitneyu
except ImportError:                       # scipy comes with scikit-learn; without it the verdict is left out
    mannwhitneyu = None

ORDER = ["baseline", "ml", "bandit", "llm", "llm_free"]
NAME = {"baseline": "Base fuzzer", "ml": "ML scorer", "bandit": "Bandit", "llm": "LLM",
        "llm_free": "LLM, free\n(exploratory)"}
# Validated categorical palette (dataviz skill: lightness band, chroma, CVD and normal-vision separation all pass).
# Three of the hues are below 3:1 contrast on white, so every mark is also labelled by name on its axis.
COL = {"baseline": "#2a78d6", "ml": "#eb6834", "bandit": "#1baf7a", "llm": "#eda100", "llm_free": "#e87ba4"}
INK, MUTED, GRID = "#222222", "#666666", "#e6e6e6"
SITE = {"flask_app": "Site A (form validation)", "vuln_site": "Site B (search, SQLi)", "shop": "Site C (checkout)"}
plt.rcParams.update({"font.size": 10, "axes.spines.top": False, "axes.spines.right": False,
                     "axes.edgecolor": "#999999", "axes.labelcolor": INK, "xtick.color": INK, "ytick.color": MUTED,
                     "axes.titlecolor": INK})

# Outcome labels per site, in the order the server's validation chain checks them (fig13 rows).
OUTCOMES = {
    "vuln_site": ["missing_q", "bad_limit", "sql_error", "ok"],
    "shop": ["missing_fields", "bad_type", "bad_email", "bad_country", "bad_postal", "bad_quantity", "bad_shipping",
             "bad_coupon", "unknown_coupon", "coupon_out_of_range", "coupon_parser_crash", "express_zero_division",
             "bad_signature", "premium_crash", "note_too_long", "sqli_error", "order_ok"],
}
SCHEMA_BLOCKED = {"missing_q", "missing_fields", "bad_type"}      # need a dropped field / non-string value


def family(label):
    s = str(label)
    if s.startswith("llm"):
        return "llm_free" if s.endswith("_free") or "_free_" in s else "llm"
    return s


def with_family(df):
    d = df.copy()
    d["fam"] = d.strategy.map(family)
    d = d[d.fam.isin(ORDER)]
    for (t, f), g in d.groupby(["target", "fam"]):
        if f.startswith("llm") and g.strategy.nunique() > 1:
            print(f"warning: {t}: several LLM configs pooled as '{f}': {sorted(g.strategy.unique())}", file=sys.stderr)
    return d


def present(d):
    return [s for s in ORDER if (d.fam == s).any()]


def mean_ci(x):
    x = np.asarray(x, float)
    if len(x) < 2:
        return (float(x.mean()) if len(x) else 0.0), 0.0
    return x.mean(), 1.96 * x.std(ddof=1) / np.sqrt(len(x))


def a12(x, y):
    """Vargha-Delaney A12: probability that a run of x scores higher than a run of y (ties count half)."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    gt = (x[:, None] > y[None, :]).sum() + 0.5 * (x[:, None] == y[None, :]).sum()
    return gt / (len(x) * len(y))


def verdict(strat, base):
    """Same rule as compare_strategies.py: HELPS if p < 0.05 and A12 >= 0.64, HURTS if p < 0.05 and A12 <= 0.36."""
    if mannwhitneyu is None or len(strat) < 2 or len(base) < 2:
        return None
    a = a12(strat, base)
    p = 1.0 if np.all(strat == strat[0]) and np.all(base == strat[0]) else \
        float(mannwhitneyu(strat, base, alternative="two-sided").pvalue)
    v = "HELPS" if p < 0.05 and a >= 0.64 else "HURTS" if p < 0.05 and a <= 0.36 else "no difference"
    return v, a, p


def style(ax):
    ax.yaxis.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def ticklabels(ax, strand, d=None):
    labs = []
    for s in strand:
        lab = NAME[s].replace(" ", "\n", 1) if "\n" not in NAME[s] else NAME[s]
        if d is not None:
            lab += f"\n(n={int((d.fam == s).sum())})"
        labs.append(lab)
    ax.set_xticks(range(len(strand)))
    ax.set_xticklabels(labs, fontsize=8.5)


def bars(ax, d, strand, vals_of, fmt, ylabel):
    hs, cis = [], []
    for i, s in enumerate(strand):
        m, ci = mean_ci(vals_of(d[d.fam == s]))
        hs.append(m); cis.append(ci)
        ax.bar(i, m, 0.62, yerr=ci, capsize=3, color=COL[s], ecolor="#444444", edgecolor="white", linewidth=2)
    top = max(h + c for h, c in zip(hs, cis)) if hs else 1
    for i, (h, c) in enumerate(zip(hs, cis)):          # label sits above the error bar, never on it
        ax.text(i, h + c + top * 0.03, fmt(h), ha="center", va="bottom", fontsize=9.5, fontweight="bold", color=INK)
    ax.set_ylim(0, top * 1.2 if top > 0 else 1)
    ax.set_ylabel(ylabel, fontsize=9)
    ticklabels(ax, strand)
    style(ax)


def strip(ax, d, strand, col, rng):
    data = [d[d.fam == s][col].values for s in strand]
    bp = ax.boxplot(data, positions=range(len(strand)), widths=0.55, patch_artist=True, showfliers=False,
                    medianprops=dict(color=INK, linewidth=1.6), whiskerprops=dict(color="#888888"),
                    capprops=dict(color="#888888"), boxprops=dict(edgecolor="#888888"))
    for patch, s in zip(bp["boxes"], strand):
        patch.set(facecolor=COL[s], alpha=0.35)
    for i, (vals, s) in enumerate(zip(data, strand)):
        ax.scatter(i + rng.uniform(-0.17, 0.17, len(vals)), vals, s=18, color=COL[s], edgecolor="white",
                   linewidth=0.6, zorder=3)
    style(ax)


# ------------------------------------------------------------------------------------------- Site A (fig9, fig10)
def fig9(d, out):
    d = d[d.target == "flask_app"]
    strand = present(d)
    panels = [("Found the hidden bug", "% of runs that triggered the HTTP 500", lambda g: (g.bug_500s > 0) * 100.0, "{:.0f}%"),
              ("Reached the vulnerable code", "% of requests that reached the sink", lambda g: g.sink_rate * 100, "{:.0f}%"),
              ("Primary metric (pre-registered)", "outcome-coverage AUC (higher = better)", lambda g: g.outcome_auc, "{:.2f}")]
    fig, axes = plt.subplots(1, 3, figsize=(13.5, 5.0))
    for ax, (title, ylabel, fn, fmt) in zip(axes, panels):
        bars(ax, d, strand, fn, fmt.format, ylabel)
        ax.set_title(title, fontweight="bold", fontsize=11)
    n = {s: int((d.fam == s).sum()) for s in strand}
    note = ("Site A.  base/ML/bandit pooled over 3 wordlists (" + "/".join(str(n[s]) for s in strand if not s.startswith("llm"))
            + " runs); " + ", ".join(f"{NAME[s].replace(chr(10), ' ')}: {n[s]} runs" for s in strand if s.startswith("llm")) + " (no wordlist)"
            + ".  Error bars: 95% CI of the mean.")
    fig.suptitle("On Site A the LLM is the first fuzzer to clear the pre-registered bar", fontweight="bold", fontsize=13)
    fig.text(0.5, 0.006, note, ha="center", fontsize=8.5, color=MUTED)
    fig.tight_layout(rect=(0, 0.04, 1, 0.94))
    fig.savefig(out / "fig9_sprint3_site_a.png", dpi=170)
    plt.close(fig)


def fig10(d, out):
    d = d[d.target == "flask_app"]
    strand = present(d)
    fig, ax = plt.subplots(figsize=(9.0, 5.0))
    strip(ax, d, strand, "outcome_auc", np.random.default_rng(0))
    ticklabels(ax, strand, d)
    ax.set_ylabel("outcome-coverage AUC (one dot per run)")
    ax.set_title("Site A: every run's primary metric", fontweight="bold")
    fig.text(0.5, 0.01, "Higher = more kinds of server behaviour found, earlier.", ha="center", fontsize=8.5, color=MUTED)
    fig.tight_layout(rect=(0, 0.035, 1, 1))
    fig.savefig(out / "fig10_sprint3_site_a_auc.png", dpi=170)
    plt.close(fig)


# ------------------------------------------------------------------------------------------- all sites (fig11, fig12)
def fig11(d, out):
    sites = [t for t in SITE if (d.target == t).any()]
    fig, axes = plt.subplots(1, len(sites), figsize=(5.0 * len(sites), 5.4))
    axes = np.atleast_1d(axes)
    rng = np.random.default_rng(1)
    for ax, t in zip(axes, sites):
        g = d[d.target == t]
        strand = present(g)
        strip(ax, g, strand, "outcome_auc", rng)
        ticklabels(ax, strand, g)
        ax.set_title(SITE[t], fontweight="bold", fontsize=11)
        base = g[g.fam == "baseline"].outcome_auc.values
        lines = []
        for s in [s for s in strand if s.startswith("llm")]:
            v = verdict(g[g.fam == s].outcome_auc.values, base)
            if v:
                lines.append(f"{NAME[s].replace(chr(10), ' ')} vs base: {v[0]}  (A12 {v[1]:.2f})")
        if lines:
            ax.text(0.02, 0.02, "\n".join(lines), transform=ax.transAxes, fontsize=8.5, color=INK, va="bottom",
                    bbox=dict(boxstyle="round,pad=0.35", facecolor="white", edgecolor="#cccccc"))
        lo, hi = ax.get_ylim()
        ax.set_ylim(lo - (hi - lo) * 0.28, hi)              # room for the verdict box under the data
    axes[0].set_ylabel("outcome-coverage AUC (one dot per run; higher = better)")
    title = "Pre-registered primary metric: the LLM wins on Site A and loses on Sites B and C"
    if (d.fam == "llm_free").any():
        title = ("Primary metric: the strict LLM harness loses on B and C; letting it drop fields and send "
                 "non-strings (exploratory) wins on C and ties on B")
    fig.suptitle(title, fontweight="bold", fontsize=12.5)
    fig.text(0.5, 0.006, "Verdict rule (pre-registered): HELPS if Mann-Whitney p < 0.05 and A12 >= 0.64, HURTS if "
             "p < 0.05 and A12 <= 0.36.  base/ML/bandit pooled over each site's wordlists.  Each panel has its own scale.",
             ha="center", fontsize=8.5, color=MUTED)
    fig.tight_layout(rect=(0, 0.04, 1, 0.93))
    fig.savefig(out / "fig11_sprint3_primary_all_sites.png", dpi=170)
    plt.close(fig)


def fig12(d, out):
    sites = [t for t in SITE if (d.target == t).any()]
    fig, axes = plt.subplots(2, len(sites), figsize=(5.0 * len(sites), 8.6))
    axes = np.atleast_2d(axes) if len(sites) > 1 else axes.reshape(2, 1)
    for j, t in enumerate(sites):
        g = d[d.target == t].copy()
        strand = present(g)
        # first_interesting is empty when a run found nothing interesting: count it as the full budget (pessimistic)
        g["fi"] = g.first_interesting.fillna(g.budget)
        ax = axes[0, j]
        meds = [g[g.fam == s].fi.median() for s in strand]
        for i, (s, m) in enumerate(zip(strand, meds)):
            ax.bar(i, m, 0.62, color=COL[s], edgecolor="white", linewidth=2)
            ax.text(i, m + max(meds) * 0.03, f"{m:.0f}", ha="center", va="bottom", fontsize=9.5, fontweight="bold")
        ax.set_ylim(0, max(meds) * 1.2 if max(meds) > 0 else 1)
        ticklabels(ax, strand); style(ax)
        ax.set_title(SITE[t], fontweight="bold", fontsize=11)
        bars(axes[1, j], g, strand, lambda x: x.sink_rate * 100, "{:.0f}%".format, "")
    axes[0, 0].set_ylabel("request # of the first interesting response\n(median; lower = faster)", fontsize=9)
    axes[1, 0].set_ylabel("% of requests that reached the vulnerable code\n(mean, 95% CI; higher = deeper)", fontsize=9)
    fig.suptitle("Everywhere, the LLM gets to the vulnerable code faster and far more often",
                 fontweight="bold", fontsize=13)
    fig.text(0.5, 0.006, "Runs with no interesting response count as the full budget (1000) in the top row.  "
             "base/ML/bandit pooled over each site's wordlists.", ha="center", fontsize=8.5, color=MUTED)
    fig.tight_layout(rect=(0, 0.03, 1, 0.95))
    fig.savefig(out / "fig12_sprint3_fast_and_deep.png", dpi=170)
    plt.close(fig)


# ------------------------------------------------------------------------------------------- outcome map (fig13)
def outcome_table(results_dir):
    """{target: {family: (n_runs, {outcome: n_runs_reaching_it})}} from the per-request records."""
    acc = defaultdict(lambda: defaultdict(lambda: [0, defaultdict(int)]))
    for f in glob.glob(str(Path(results_dir) / "run_*_b1000.json")):
        name = Path(f).name
        t = next((t for t in OUTCOMES if name.startswith(f"run_{t}_")), None)
        if t is None:
            continue
        d = json.loads(Path(f).read_text(encoding="utf-8"))
        fam = family(d["meta"]["strategy"])
        if fam not in ORDER:
            continue
        cell = acc[t][fam]
        cell[0] += 1
        for o in {r.get("outcome") for r in d["records"]} - {None}:
            cell[1][o] += 1
    return acc


def fig13(results_dir, out):
    acc = outcome_table(results_dir)
    sites = [t for t in ("vuln_site", "shop") if t in acc]
    if not sites:
        return False
    heights = [len(OUTCOMES[t]) for t in sites]
    fig, axes = plt.subplots(len(sites), 1, figsize=(9.0, 0.36 * sum(heights) + 2.6),
                             gridspec_kw=dict(height_ratios=heights))
    axes = np.atleast_1d(axes)
    cmap = matplotlib.colors.LinearSegmentedColormap.from_list("blue", ["#f4f8fd", "#86b6ef", "#2a78d6", "#104281"])
    for ax, t in zip(axes, sites):
        fams = [s for s in ORDER if s in acc[t]]
        rows = OUTCOMES[t]
        m = np.array([[100.0 * acc[t][f][1].get(o, 0) / acc[t][f][0] for f in fams] for o in rows])
        ax.imshow(m, cmap=cmap, vmin=0, vmax=100, aspect="auto")
        for i in range(len(rows)):
            for j in range(len(fams)):
                v = m[i, j]
                ax.text(j, i, f"{v:.0f}%", ha="center", va="center", fontsize=8.5,
                        color="white" if v >= 55 else INK, fontweight="bold" if v > 0 else "normal")
        ax.set_xticks(range(len(fams)))
        ax.set_xticklabels([f"{NAME[f].replace(chr(10), ' ')}\n(n={acc[t][f][0]})" for f in fams], fontsize=8.5)
        ax.xaxis.tick_top()
        labels = [o + ("  [schema-blocked*]" if o in SCHEMA_BLOCKED else "") for o in rows]
        ax.set_yticks(range(len(rows))); ax.set_yticklabels(labels, fontsize=8.5)
        for lab, o in zip(ax.get_yticklabels(), rows):
            if o in SCHEMA_BLOCKED:
                lab.set_color("#b03a2e")
        ax.set_xticks(np.arange(-0.5, len(fams)), minor=True); ax.set_yticks(np.arange(-0.5, len(rows)), minor=True)
        ax.grid(which="minor", color="white", linewidth=2); ax.tick_params(which="minor", length=0)
        ax.tick_params(length=0)
        for sp in ax.spines.values():
            sp.set_visible(False)
        ax.set_ylabel(SITE[t], fontweight="bold", fontsize=10)
    fig.suptitle("Which server outcomes each fuzzer reached (% of runs)", fontweight="bold", fontsize=13)
    fig.text(0.5, 0.008, "* the strict LLM harness requires every field and makes every value a string, so these outcomes "
             "are impossible for it.\nRows follow the server's validation order.  base/ML/bandit pooled over each "
             "site's wordlists.", ha="center", fontsize=8.5, color=MUTED)
    fig.tight_layout(rect=(0, 0.045, 1, 0.96))
    fig.savefig(out / "fig13_sprint3_outcome_map.png", dpi=170)
    plt.close(fig)
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default="results/summary.csv")
    ap.add_argument("--results", default="results/matrix", help="per-run JSON files (for fig13)")
    ap.add_argument("--out", default="docs/figures")
    a = ap.parse_args()
    if not Path(a.csv).exists():
        sys.exit(f"{a.csv} not found. Run: uv run python scripts/compare_strategies.py --csv {a.csv}")
    d = with_family(pd.read_csv(a.csv))
    if not d.fam.str.startswith("llm").any():
        sys.exit("No LLM runs in the CSV; nothing to plot. Run the LLM matrix first.")
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    made = []
    if ((d.target == "flask_app") & d.fam.str.startswith("llm")).any():
        fig9(d, out); fig10(d, out); made += ["fig9", "fig10"]
    fig11(d, out); fig12(d, out); made += ["fig11", "fig12"]
    if fig13(a.results, out):
        made.append("fig13")
    print("wrote", ", ".join(made), "to", out)


if __name__ == "__main__":
    main()
