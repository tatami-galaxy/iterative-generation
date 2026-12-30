# Accuracy Evaluations

Consolidated benchmark accuracy results across Stage-1 `KahanAdamW` self-drafting checkpoints and standard-CoT baselines.

All rows below are scored under the current verifier: whenever `\boxed` is present (in both `interleaved` and `standard` modes), the last `\boxed{...}` is authoritative; complete unboxed responses/drafts use standard extraction; incomplete unboxed drafts (`TBD`, `TODO`, `[In progress]`) and sync-spanning drafts fail. The 32k results were evaluated live with the current verifier and fixed `find_draft_open` parser; the 16k results were re-scored offline from their saved `eval_traces.jsonl` rollouts.

## Evaluation Settings

- **DeepMath `val500`:** 500 held-out DeepMath-103K problems (`difficulty` in `[3.5, 5.5]`, `split_manifest.json` from `MiniCPM5-2B-SFT-500` for Qwen3.8 `[TBD]` runs; `*` denotes the run's own held-out `muse_open_v1` `val500` split with 0 train overlap), `k=1`, `T=0.6`, `top_p=0.95`, `seed=42`.
- **AIME25:** `math-ai/aime25` (`n=30` problems), `k=16` (`480` rollouts/model), `T=1.0`, `top_p=0.95`, `seed=42`.
- **Budgets:** `32k` uses `max_total_tokens=32768`, `max_model_len=40960`, `max_drafts=8`; `16k` uses `max_total_tokens=16384`, `max_drafts=8`.
- **Scoring:** `verify_final_draft` on the final synced `<draft>` for `interleaved` runs and `check_math_match_verify(..., require_boxed=False)` on the post-`</think>` response for `standard` baselines. Raw traces live under `/data/ujan/iterative-generation/runs/{sft,grpo,ppo}/<run>/eval/`.

## Results (32k Budget)

| Model | Mode | Init / Data | DeepMath `val500` @ 32k | `val500` `PASS \| Fin` | `val500` Hit Budget | `val500` Multi-Draft (Mean) | AIME25 `avg@16` (±SE) | AIME25 Hit Budget |
| :--- | :--- | :--- | ---: | ---: | ---: | :---: | :---: | ---: |
| Untouched `MiniCPM5-2B-SFT` | `standard` | Base model | **82.6%** (413/500) | 89.2% | 7.4% | 0.0% (0.00) | **61.25%** (±6.78) | 22.3% |
| `MiniCPM5-2B-SFT-no-sysprompt-kahan` | `interleaved` (nosys) | Qwen3.8 `[TBD]` (nosys) | 72.4% (362/500) | 80.5% | 10.8% | 98.6% (3.05) | 27.50% (±5.91) | 32.5% |
| `MiniCPM5-2B-SFT-muse-open-no-sysprompt-kahan` | `interleaved` (nosys) | Muse-Glimmer open (nosys) | 66.0%* (330/500) | 74.3% | 12.2% | 99.8% (3.41) | 24.79% (±6.05) | 43.3% |
| `Qwen3-4B-muse-open-no-sysprompt-kahan` | `interleaved` (nosys) | Qwen3-4B + Muse-Glimmer open (nosys) | 58.4%* (292/500) | 65.2% | 10.8% | 100.0% (3.25) | 17.08% (±5.39) | 44.2% |
| `MiniCPM5-2B-SFT-kahan-PPO-nosys-draft_only-kahan` | `interleaved` (nosys) | `SFT-no-sysprompt-kahan` | **81.4%** (407/500) | 92.1% | 13.8% | 93.8% (2.54) | **43.75%** (±7.34) | 52.1% |
| `MiniCPM5-2B-Midtrain-PPO-nosys-draft_only_kahan` | `interleaved` (nosys) | `Midtrain-SFT-no-sysprompt` (AdamW) | 56.6% (283/500) | 76.9% | 97.2% | 81.2% (2.71) | 34.79% (±6.80) | 90.8% |

## Results (16k Budget)

| Model | Mode | Init / Data | DeepMath `val500` @ 16k | `val500` `PASS \| Fin` | `val500` Hit Budget | `val500` Multi-Draft (Mean) | AIME25 `avg@16` (±SE) | AIME25 Hit Budget |
| :--- | :--- | :--- | ---: | ---: | ---: | :---: | :---: | ---: |
| Untouched `MiniCPM5-2B-SFT` | `standard` | Base model | **80.6%** (403/500) | 89.6% | 10.0% | 0.0% (0.00) | **47.29%** (±7.21) | 40.8% |
| `MiniCPM5-2B-SFT-no-sysprompt-kahan` | `interleaved` (nosys) | Qwen3.8 `[TBD]` (nosys) | 67.4% (337/500) | 79.5% | 16.0% | 98.8% (2.97) | 25.62% (±5.89) | 45.6% |
| `MiniCPM5-2B-SFT-muse-open-no-sysprompt-kahan` | `interleaved` (nosys) | Muse-Glimmer open (nosys) | 62.8%* (314/500) | 75.2% | 19.2% | 99.8% (3.29) | 21.46% (±5.75) | 54.8% |
| `Qwen3-4B-muse-open-no-sysprompt-kahan` | `interleaved` (nosys) | Qwen3-4B + Muse-Glimmer open (nosys) | 54.8%* (274/500) | 66.2% | 19.6% | 100.0% (3.18) | 16.46% (±5.31) | 56.7% |
| `MiniCPM5-2B-SFT-kahan-PPO-nosys-draft_only-kahan` | `interleaved` (nosys) | `SFT-no-sysprompt-kahan` | **76.6%** (383/500) | 92.9% | 21.6% | 92.6% (2.49) | **36.25%** (±7.25) | 63.3% |
| `MiniCPM5-2B-Midtrain-PPO-nosys-draft_only_kahan` | `interleaved` (nosys) | `Midtrain-SFT-no-sysprompt` (AdamW) | 54.8% (274/500) | 90.0% | 97.8% | 80.2% (2.50) | 29.58% (±6.50) | 95.2% |

## Pending Evaluations

- **Ready (`final/` saved):** `Qwen3.5-2B-Base-kahan-GRPO-nosys-draft_only-kahan`
- **Deferred (investigating PPO reward collapse):** `MiniCPM5-2B-SFT-muse-open-PPO-nosys-draft_only-kahan`
- **Training in progress:** `Qwen3-4B-muse-open-PPO-nosys-draft_only-kahan`
- **Standard baselines (not yet run):** `Qwen/Qwen3-4B`, `Qwen/Qwen3.5-2B-Base`, `openbmb/MiniCPM5-2B-Midtrain`, `openbmb/MiniCPM5-2B-Base`
