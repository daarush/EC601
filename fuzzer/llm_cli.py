"""Shared command-line options for every entry point that runs the LLM variant.

``python -m fuzzer run ... --strategy llm`` takes ONE value per option (a single run).
``scripts/run_matrix.py`` takes MANY values for provider / temperature / top-p / top-k / min-p and runs the full
grid, one run at a time. Options a provider's API does not accept (for example top-k on OpenAI) are dropped with a
warning, recorded in the run metadata, and duplicate configurations that result are collapsed.
"""
from __future__ import annotations

import math
import os
import sys
from itertools import product

from .llm_providers import DEFAULT_BATCH_SIZE, PROVIDERS, LLMConfig, LLMFatalError, resolve_auto

MAX_UNCONFIRMED_CLOUD_RUNS = 10      # more cloud-API runs than this need an explicit --yes


def add_llm_args(p, multi: bool) -> None:
    """Add the --llm-* options. multi=True lets provider and sampling options take several values (a sweep)."""
    g = p.add_argument_group("LLM options (strategy 'llm' and the llm-check command)")
    n = "+" if multi else None
    sweep = " Several values run as a grid." if multi else ""
    g.add_argument("--llm-provider", nargs=n, choices=PROVIDERS,
                   help="anthropic | openai | local (llama.cpp on this machine). Default: $FUZZ_LLM_PROVIDER or anthropic."
                        + (" Several providers run one after another." if multi else ""))
    g.add_argument("--llm-model", help="Model name. Per-provider defaults: $ANTHROPIC_MODEL / $OPENAI_MODEL / "
                                       "$LLAMACPP_MODEL (OpenAI has no built-in default). Single provider only.")
    g.add_argument("--llm-temperature", type=float, nargs=n, help="Sampling temperature." + sweep)
    g.add_argument("--llm-top-p", type=float, nargs=n, help="Nucleus sampling." + sweep)
    g.add_argument("--llm-top-k", type=int, nargs=n, help="Top-k (anthropic, local only)." + sweep)
    g.add_argument("--llm-min-p", type=float, nargs=n, help="Min-p (local only)." + sweep)
    g.add_argument("--llm-max-tokens", type=int, help="Output token cap per call (default scales with batch size).")
    g.add_argument("--llm-seed", type=int,
                   help="Sampling seed sent to openai/local. Default: the run's --seed. Anthropic has no seed.")
    g.add_argument("--llm-batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Payloads requested per LLM call.")
    g.add_argument("--llm-feedback", choices=["on", "off"], default="on",
                   help="off = no-feedback control: the model never sees any response after the first example.")
    g.add_argument("--llm-thinking", choices=["on", "off"],
                   help="local only: enable/disable the model's thinking mode (chat_template_kwargs).")
    g.add_argument("--llm-url", help="local only: llama-server base URL (localhost only). Default $LLAMACPP_URL "
                                     "or http://127.0.0.1:8080")
    g.add_argument("--llm-timeout", type=float, help="Per-request timeout in seconds.")
    g.add_argument("--llm-shape", choices=["strict", "free"], default="strict",
                   help="strict (default, the pre-registered Sprint 3 harness): every payload has every field, all strings. "
                        "free: the model may also leave fields out and send raw JSON values (numbers, null, lists...), "
                        "like the baseline mutator can. Saved under its own run name ('..._free').")
    g.add_argument("--llm-tag", default="", help="Free label appended to the run name (separates reruns).")
    g.add_argument("--llm-price-in", type=float, metavar="USD_PER_MTOK", help="Input price, for cost reporting.")
    g.add_argument("--llm-price-out", type=float, metavar="USD_PER_MTOK", help="Output price, for cost reporting.")


def _list(v):
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def configs_from_args(a) -> list[LLMConfig]:
    """Parsed args -> de-duplicated list of validated LLMConfig (the grid)."""
    providers = _list(a.llm_provider) or [os.environ.get("FUZZ_LLM_PROVIDER") or "anthropic"]   # blank .env value => default
    if len(providers) > 1 and a.llm_model:
        raise LLMFatalError("--llm-model names one model; use $ANTHROPIC_MODEL / $OPENAI_MODEL / $LLAMACPP_MODEL "
                            "in .env when sweeping several providers.")
    thinking = {"on": True, "off": False, None: None}[a.llm_thinking]
    out: dict[str, LLMConfig] = {}
    warned = set()
    auto_cache: dict[str, str] = {}
    for prov, t, tp, tk, mp in product(providers, _list(a.llm_temperature) or [None], _list(a.llm_top_p) or [None],
                                       _list(a.llm_top_k) or [None], _list(a.llm_min_p) or [None]):
        cfg = LLMConfig(provider=prov, model=a.llm_model, temperature=t, top_p=tp, top_k=tk, min_p=mp,
                        max_tokens=a.llm_max_tokens, llm_seed=a.llm_seed, batch_size=a.llm_batch_size,
                        feedback=(a.llm_feedback == "on"), thinking=thinking, base_url=a.llm_url,
                        timeout=a.llm_timeout, tag=a.llm_tag, shape=a.llm_shape, price_in=a.llm_price_in, price_out=a.llm_price_out)
        had_auto = prov in auto_cache
        cfg = resolve_auto(cfg, auto_cache)              # 'auto' -> concrete model id (one free list call)
        if prov in auto_cache and not had_auto:
            print(f"{prov}: model 'auto' resolved to {auto_cache[prov]}", file=sys.stderr)
        eff, dropped = cfg.normalised()
        eff.validate()
        for d in dropped:
            if (prov, d) not in warned:
                warned.add((prov, d))
                print(f"warning: {prov} does not accept --llm-{d.replace('_', '-')}; ignoring it for that provider",
                      file=sys.stderr)
        out.setdefault(eff.run_name(), cfg)            # identical effective configs collapse into one; keep the original so ignored knobs stay on record
    return list(out.values())


def plan_text(configs, n_targets: int, n_seeds: int, budget: int) -> tuple[str, int]:
    """Human-readable summary of what is about to run, and the number of LLM runs (for the cost guard)."""
    runs = len(configs) * n_targets * n_seeds
    lines = [f"LLM plan: {len(configs)} config(s) x {n_targets} target(s) x {n_seeds} seed(s) = {runs} runs, "
             f"run one at a time"]
    for c in configs:
        calls = math.ceil((budget - 1) / c.batch_size)
        lines.append(f"  {c.run_name()}  (~{calls} LLM calls per run, ~{calls * n_targets * n_seeds} in total)")
    return "\n".join(lines), runs


def needs_confirmation(configs, runs: int) -> bool:
    return runs > MAX_UNCONFIRMED_CLOUD_RUNS and any(c.provider != "local" for c in configs)
