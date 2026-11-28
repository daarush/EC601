# LLM harness (Sprint 3)

Three interchangeable providers behind one interface (`fuzzer/llm_providers.py`), driven from the CLI.
The fuzzer core, targets, metrics and `LLMStrategy` are identical across providers; only the client differs.

| Provider | Endpoint | Key | Accepted knobs | Seed |
|---|---|---|---|---|
| `anthropic` | api.anthropic.com only | `ANTHROPIC_API_KEY` | temperature, top-p, top-k | none (not reproducible) |
| `openai` | api.openai.com only | `OPENAI_API_KEY` | temperature, top-p | best effort |
| `local` | 127.0.0.1 / localhost only (llama.cpp `llama-server`) | none | temperature, top-p, top-k, min-p, thinking | near exact (same build + hardware) |

Knobs a provider does not accept are dropped with a warning and recorded in `meta.params.dropped_params`.

## Setup
1. `cp .env.example .env` and fill in keys / model names. `.env` is git-ignored.
2. Local: start `llama-server` yourself (e.g. `llama-server -m <model.gguf> --jinja --port 8080`).
3. Verify each provider (one tiny request; prints latency and tokens):
   `uv run python -m fuzzer llm-check --llm-provider openai` (also `anthropic`, `local`)

## Running
Single run:
`uv run python -m fuzzer run --target flask_app --strategy llm --llm-provider local --llm-temperature 0.7 --llm-top-k 40 --seed 42 --budget 100`

Sweep (grid of every listed value, one run at a time; needs the target servers up):
`uv run python scripts/run_matrix.py --strategies llm --targets flask_app --seeds 42 43 44 --budget 100 --llm-provider local --llm-temperature 0 0.7 1.0 --llm-top-k 20 40`

Compare (each LLM config is its own row against the baseline): `uv run python scripts/compare_strategies.py`

Payload shape: `--llm-shape strict` (default; the Sprint 3 pre-registered harness: every payload has every field,
all strings) or `--llm-shape free` (the model may also name fields to `omit` and fields whose value is a `raw_json`
literal such as 123, true, null, [] or {}; value-length hint 300 instead of 200 characters). Free runs are saved
as `..._free`. Strict-mode prompts and schemas are byte-identical to the ones the Sprint 3 runs used.

Other options: `--llm-model --llm-max-tokens --llm-seed --llm-batch-size --llm-feedback on|off --llm-thinking on|off
--llm-url --llm-timeout --llm-tag --llm-price-in --llm-price-out`. Results are saved under a name that encodes
provider, model and settings (e.g. `llm_local_local_t0.7_k20_nothink`), so configs never overwrite each other.
`--resume` works. Cloud sweeps over 10 runs need `--yes`.

## Cost and efficiency metrics
Each LLM run saves `meta.params.usage` (raw counters) and `meta.params.metrics` (derived), and
`compare_strategies.py` prints a per-config block plus LLM columns in `--csv`:
- Tokens: in/out/total per run and summed over all runs, reasoning tokens, cached input tokens,
  tokens per call, per fuzz request, per valid payload, per distinct outcome.
- Cost (cloud only, needs `*_PRICE_IN/OUT` in `.env`): per run, per call, per 1k requests, per distinct outcome,
  per planted-bug hit, total. List price; cached-input discounts are not applied, so it is an upper bound.
- Local model: no dollars; tokens, latency, and llama.cpp server generation speed (tokens/s).
- Time: latency per call (mean, p50, p95), LLM time per run, share of run wall time.
- Quality: acceptance / duplicate / invalid / fallback / refusal rates, retries, failed calls.
- `HEAD-TO-HEAD`: every strategy vs every other (LLMs vs each other, vs ML and bandit) on outcome AUC.
  Secondary analysis; the pre-registered rule is still variant vs baseline.

## Security model
- Model output is data only: parsed as JSON, used as field values. Never executed, never a URL, never written to disk.
  An AST test fails if this layer imports subprocess/socket/shutil/pickle or calls eval/exec/open.
- No tools are given to the model. No redirects followed. Hosts are allowlisted per provider before any request.
- Keys come from the environment only; never in CLI args, run files, transcripts or errors (`redact`).
- HTTP 4xx and 3 consecutive failed calls abort the run instead of silently falling back to baseline mutations.
- Prompts to the cloud providers contain payloads and response excerpts from the local target. Local targets only.
- Prompt injection: target response text is shown to the model. It can only influence the payloads it proposes.

## Methodology cautions
- Pre-register ONE primary config per provider before looking at data. A sweep multiplies the number of tests;
  report the rest as exploratory (the rule p < 0.05 and A12 >= 0.64 has no multiple-comparison correction).
- Tune only on the 100-request pilot, then freeze prompt, model and settings before the full matrix.
- Report `refusals`, `fallback_payloads`, `failed_calls` and cost next to any gain (printed by compare_strategies).
- `--llm-feedback off` is the no-feedback control (separates prior knowledge from learning from responses).
