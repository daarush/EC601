import argparse
import importlib
import time
from pathlib import Path
from urllib.parse import urlparse
from .core import BaselineStrategy, run, save, summarize
from .targets import TARGETS

STRATEGY_NAMES = ["baseline", "ml", "bandit", "llm"]
_LAZY = {"ml": ("ml_strategy", "MLStrategy"), "bandit": ("bandit_strategy", "BanditStrategy"),
         "llm": ("llm_strategy", "LLMStrategy")}


def load_strategy(name):
    """Return the strategy class. The ML, bandit and LLM strategies are imported lazily so the baseline CLI
    works in a checkout that does not include them."""
    if name == "baseline":
        return BaselineStrategy
    module, cls = _LAZY[name]
    try:
        mod = importlib.import_module(f".{module}", package=__package__)
    except ModuleNotFoundError as e:
        if (e.name or "").endswith(module):
            raise SystemExit(f"The '{name}' strategy is not in this checkout.")
        raise
    return getattr(mod, cls)


def _one_llm_config(a):
    """The single LLMConfig for `run` / `llm-check` (sweeps belong to scripts/run_matrix.py)."""
    from .llm_cli import configs_from_args
    cfgs = configs_from_args(a)
    if len(cfgs) != 1:
        raise SystemExit("This command takes one LLM configuration; use scripts/run_matrix.py for sweeps.")
    return cfgs[0]


def cmd_llm_check(a):
    """One tiny round trip through the real client: proves key/URL/model/schema work and shows latency and tokens."""
    from .llm_providers import LLMFatalError, make_client, preflight
    from .llm_strategy import build_schema
    try:
        cfg = _one_llm_config(a)
        preflight(cfg)
        client = make_client(cfg)
        t0 = time.perf_counter()
        items, tok = client("You assist an authorized test of a local application.",
                            "Propose 2 short, different example search strings for the field q.",
                            build_schema(["q"], 2))
    except (LLMFatalError, RuntimeError) as e:
        raise SystemExit(f"[FAIL] {e}")
    ms = (time.perf_counter() - t0) * 1000
    d = client.describe()
    print(f"[OK] {d['provider']} / {d['model']} @ {d['endpoint_host']}")
    pin, pout = cfg.resolved_prices()
    cost = ("" if pin is None and pout is None else
            f", cost ${(tok['input_tokens'] * (pin or 0) + tok['output_tokens'] * (pout or 0)) / 1e6:.6f}")
    print(f"     latency {ms:.0f} ms, tokens in/out {tok['input_tokens']}/{tok['output_tokens']}"
          + (f" (reasoning {tok['reasoning_tokens']})" if tok.get("reasoning_tokens") else "")
          + f"{cost}, payloads returned {len(items)}{' (REFUSED)' if tok.get('refusal') else ''}")
    print(f"     sampling sent: {d['sampling_sent'] or 'provider defaults'}"
          + (f"; ignored (unsupported): {d['dropped_params']}" if d["dropped_params"] else ""))


def cmd_llm_models(a):
    """List the models each API key can use and which one 'auto' would pick. Free: no tokens are spent."""
    import os
    from .llm_providers import KEY_ENV, LLMFatalError, is_chat_model, list_models, pick_model
    providers = a.providers or [p for p in ("anthropic", "openai") if os.environ.get(KEY_ENV[p])]
    if not providers:
        raise SystemExit("No API key found. Put ANTHROPIC_API_KEY and/or OPENAI_API_KEY in .env.")
    for prov in providers:
        try:
            models = list_models(prov)
            pick = pick_model(prov, models)
        except LLMFatalError as e:
            print(f"[FAIL] {prov}: {e}")
            continue
        chat = [m for m in models if is_chat_model(prov, m["id"])]
        print(f"{prov}: {len(chat)} chat model(s) available to this key ({len(models)} models in total)")
        for m in sorted(chat, key=lambda m: m["created"], reverse=True):
            print(f"  {'*' if m['id'] == pick else ' '} {m['id']}")
        print(f"  * = what 'auto' picks. Use it with {prov.upper()}_MODEL=auto in .env, or pass --llm-model <id>.\n")


def main(argv=None):
    from .llm_cli import add_llm_args
    from .llm_providers import LLMFatalError, load_env, preflight
    p = argparse.ArgumentParser(prog="fuzzer")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--target", choices=list(TARGETS), required=True)
    r.add_argument(
        "--strategy",
        choices=STRATEGY_NAMES,
        default="baseline",
        help="Fuzzing strategy (default: baseline). 'llm' ignores --wordlist; see the --llm-* options.",
    )
    r.add_argument("--budget", type=int, default=1000)
    r.add_argument("--seed", type=int, default=42)
    r.add_argument("--wordlist", default="data/wordlists/mini.txt")
    r.add_argument("--out-dir", default="results", help="Where to write the run JSON (default: results)")
    add_llm_args(r, multi=False)
    c = sub.add_parser("llm-check", help="Send one tiny request through the chosen LLM provider and report latency/tokens")
    add_llm_args(c, multi=False)
    lm = sub.add_parser("llm-models", help="List the models your API key(s) can use (free; no tokens spent)")
    lm.add_argument("--provider", dest="providers", nargs="+", choices=["anthropic", "openai"],
                    help="Default: every provider with a key in .env")
    a = p.parse_args(argv)

    load_env()                                      # reads .env (git-ignored) into the environment; keys stay there
    if a.cmd == "llm-check":
        return cmd_llm_check(a)
    if a.cmd == "llm-models":
        return cmd_llm_models(a)

    t = TARGETS[a.target]
    if urlparse(t["url"]).hostname not in {"127.0.0.1", "localhost"}:   # SPRINT1 §10 allowlist
        raise SystemExit("Refusing non-local target.")
    # The LLM strategy brings its own prior knowledge: it is never given the wordlist.
    words = [] if a.strategy == "llm" else \
        [w for w in Path(a.wordlist).read_text(encoding="utf-8").splitlines() if w]
    kwargs = {}
    try:
        if a.strategy == "llm":
            cfg = _one_llm_config(a)
            preflight(cfg)
            kwargs["config"] = cfg
        strat = load_strategy(a.strategy)(t["seed_request"], words, a.seed, **kwargs)
        records = run(t, strat, a.budget)
    except LLMFatalError as e:
        raise SystemExit(f"LLM error: {e}")
    except RuntimeError as e:
        raise SystemExit(str(e))
    wl_label = "none" if a.strategy == "llm" else Path(a.wordlist).stem
    print(save(records, a.target, strat.name, a.seed, a.budget,
               wordlist=wl_label, out_dir=a.out_dir,
               params=getattr(strat, "params", None)))
    print(summarize(records))

if __name__ == "__main__":
    main()
