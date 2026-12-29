# Accuracy Evaluations

Consolidated benchmark accuracy results across Stage-1 self-drafting checkpoints and standard-CoT baselines.

These historical scores allowed full-text extraction from drafts. The current verifier requires a final draft with a nonempty `\boxed{...}` answer and grades only the last box.

## Evaluation Settings

- **DeepMath `val500` @ 16k:** 500 held-out DeepMath-103K problems (`difficulty` in `[3.5, 5.5]`, `split_manifest.json` from `MiniCPM5-2B-SFT-500` for Qwen3.8 `[TBD]` runs; `*` denotes the run's own held-out `muse_open_v1` `val500` split with 0 train overlap), `max_total_tokens=16384`, `k=1`, `T=0.6`, `top_p=0.95`, `seed=42`.
- **AIME25 @ 16k:** `math-ai/aime25` (`n=30` problems), `max_total_tokens=16384`, `k=16` (`480` rollouts/model), `T=1.0`, `top_p=0.95`, `seed=42`.
- **Scoring:** `math_verify` on the final synced `<draft>` for `interleaved` runs and on the post-`</think>` response for `standard` baselines. Raw traces and per-run summaries live under `/data/ujan/iterative-generation/runs/{sft,grpo,ppo}/<run>/eval/`.

## Results

| Model | Mode | Init / Data | Optimizer | DeepMath `val500` @ 16k | `val500` `PASS \| Fin` | `val500` Hit Budget | `val500` Multi-Draft (Mean) | AIME25 `avg@16` (±SE) | AIME25 `pass@16` | AIME25 Hit Budget |
| :--- | :--- | :--- | :--- | ---: | ---: | ---: | :---: | :---: | ---: | ---: |
| Untouched `MiniCPM5-2B-SFT` | `standard` | Base model | — | **80.6%** (403/500) | 89.6% | 10.0% | 0.0% (0.00) | **47.29%** (±7.21) | **80.0%** (24/30) | 40.8% |
| `MiniCPM5-2B-SFT-500` | `interleaved` (sys) | Qwen3.8 `[TBD]` (sys) | AdamW | 58.0% (290/500) | 75.1% | 27.2% | 83.0% (2.42) | 16.25% (±4.78) | 50.0% (15/30) | 65.0% |
| `MiniCPM5-2B-SFT-1k` | `interleaved` (sys) | Qwen3.8 `[TBD]` (sys) | AdamW | 57.0% (285/500) | 73.3% | 27.2% | 88.6% (2.49) | 20.62% (±5.28) | 50.0% (15/30) | 60.0% |
| `MiniCPM5-2B-SFT-no-sysprompt` | `interleaved` (nosys) | Qwen3.8 `[TBD]` (nosys) | AdamW | 58.6% (293/500) | 75.3% | 26.6% | 76.4% (2.39) | 21.46% (±5.55) | 43.3% (13/30) | 55.0% |
| `MiniCPM5-2B-SFT-no-sysprompt-kahan` | `interleaved` (nosys) | Qwen3.8 `[TBD]` (nosys) | `KahanAdamW` | **68.8%** (344/500) | 80.5% | 16.0% | 98.8% (2.97) | **25.83%** (±5.87) | **63.3%** (19/30) | 45.6% |
| `MiniCPM5-2B-SFT-muse-open-no-sysprompt-kahan` | `interleaved` (nosys) | Muse-Glimmer open (nosys) | `KahanAdamW` | 63.2%* (316/500) | 75.7% | 19.2% | 99.8% (3.29) | 21.46% (±5.75) | 56.7% (17/30) | 54.8% |
| `Qwen3-4B-muse-open-no-sysprompt-kahan` | `interleaved` (nosys) | Qwen3-4B + Muse-Glimmer open (nosys) | `KahanAdamW` | 54.8%* (274/500) | 66.2% | 19.6% | 100.0% (3.18) | 16.46% (±5.31) | 40.0% (12/30) | 56.7% |
| `MiniCPM5-2B-Midtrain-SFT-no-sysprompt` | `interleaved` (nosys) | Midtrain + Qwen3.8 `[TBD]` (nosys) | AdamW | 60.0% (300/500) | 76.7% | 25.4% | 79.4% (2.44) | 21.04% (±5.55) | 56.7% (17/30) | 52.9% |
| `MiniCPM5-2B-Base-SFT-no-sysprompt` | `interleaved` (nosys) | Base + Qwen3.8 `[TBD]` (nosys) | AdamW | 36.8% (184/500) | 59.6% | 40.6% | 72.6% (2.35) | 10.83% (±4.29) | 36.7% (11/30) | 62.5% |
| `Qwen3.5-2B-Base-SFT-no-sysprompt` | `interleaved` (nosys) | Qwen3.5-2B-Base + Qwen3.8 `[TBD]` (nosys) | AdamW | 31.2% (156/500) | 45.3% | 37.8% | 93.6% (3.10) | 2.71% (±1.49) | 13.3% (4/30) | 56.0% |
| `Qwen3.5-2B-Base-SFT-no-sysprompt-kahan` | `interleaved` (nosys) | Qwen3.5-2B-Base + Qwen3.8 `[TBD]` (nosys) | `KahanAdamW` | 35.6% (178/500) | 49.5% | 34.2% | 97.0% (3.15) | 5.62% (±2.13) | 30.0% (9/30) | 55.6% |
| `MiniCPM5-2B-GRPO-sft500-draft_only` | `interleaved` (sys) | `SFT-500` | AdamW | 60.6% (303/500) | 76.7% | 27.6% | 86.0% (2.60) | 18.96% (±5.35) | 46.7% (14/30) | 64.8% |
| `MiniCPM5-2B-GRPO-sft500-draft_or_post` | `interleaved` (sys) | `SFT-500` | AdamW | 58.2% (291/500) | 77.5% | 30.4% | 84.4% (2.56) | 22.50% (±5.78) | 53.3% (16/30) | 63.5% |
| `MiniCPM5-2B-GRPO-sft1k-draft_only` | `interleaved` (sys) | `SFT-1k` | AdamW | 60.6% (303/500) | 76.6% | 27.0% | 90.8% (2.68) | 21.46% (±5.40) | 50.0% (15/30) | 56.9% |
| `MiniCPM5-2B-GRPO-nosys-draft_only` | `interleaved` (nosys) | `SFT-no-sysprompt` | AdamW | 54.8% (274/500) | 73.2% | 29.6% | 77.8% (2.61) | 18.96% (±4.79) | 50.0% (15/30) | 52.9% |
| `MiniCPM5-2B-PPO-sft500-draft_only` | `interleaved` (sys) | `SFT-500` | AdamW | 58.4% (292/500) | 76.2% | 26.2% | 82.6% (2.38) | 23.54% (±5.84) | 50.0% (15/30) | 62.3% |
| `MiniCPM5-2B-PPO-sft500-draft_or_post` | `interleaved` (sys) | `SFT-500` | AdamW | 58.0% (290/500) | 78.2% | 29.0% | 81.2% (2.33) | 21.88% (±6.03) | 53.3% (16/30) | 64.0% |
| `MiniCPM5-2B-PPO-sft1k-draft_only` | `interleaved` (sys) | `SFT-1k` | AdamW | **64.6%** (323/500) | 80.4% | 22.2% | 88.8% (2.49) | 18.54% (±5.25) | 53.3% (16/30) | 65.4% |
| `MiniCPM5-2B-PPO-nosys-draft_only` | `interleaved` (nosys) | `SFT-no-sysprompt` | AdamW | 58.2% (291/500) | 75.8% | 29.0% | 79.6% (2.54) | 19.79% (±4.89) | 56.7% (17/30) | 60.4% |
| `MiniCPM5-2B-SFT-kahan-PPO-nosys-draft_only-kahan` | `interleaved` (nosys) | `SFT-no-sysprompt-kahan` | `KahanAdamW` | **77.6%** (388/500) | 92.9% | 21.6% | 92.6% (2.49) | **36.88%** (±7.21) | **66.7%** (20/30) | 63.3% |
| `MiniCPM5-2B-SFT-PPO-nosys-draft_only_kahan` | `interleaved` (nosys) | `SFT-no-sysprompt` (AdamW) | `KahanAdamW` | 70.0% (350/500) | 96.7% | 69.4% | 96.0% (5.24) | 30.00% (±7.13) | 56.7% (17/30) | 80.8% |
| `MiniCPM5-2B-Midtrain-PPO-nosys-draft_only_kahan` | `interleaved` (nosys) | `Midtrain-SFT-no-sysprompt` (AdamW) | `KahanAdamW` | 57.8% (289/500) | 90.0% | 97.8% | 80.2% (2.50) | 30.63% (±6.62) | 60.0% (18/30) | 95.2% |
| `MiniCPM5-2B-Base-PPO-nosys-draft_only_kahan` | `interleaved` (nosys) | `Base-SFT-no-sysprompt` (AdamW) | `KahanAdamW` | 43.8% (219/500) | 100.0% | 99.8% | 90.0% (3.56) | 11.88% (±4.97) | 26.7% (8/30) | 94.4% |

## Pending Evaluations (Newer Trained Models)

- **Training in progress:** `Qwen3.5-2B-Base-kahan-GRPO-nosys-draft_only-kahan` (past checkpoint-200)
- **Standard baselines (not yet run):** `Qwen/Qwen3-4B`, `Qwen/Qwen3.5-2B-Base`, `openbmb/MiniCPM5-2B-Midtrain`, `openbmb/MiniCPM5-2B-Base`
