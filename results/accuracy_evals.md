# Accuracy Evaluations

Consolidated benchmark accuracy results across Stage-1 self-drafting checkpoints and standard-CoT baselines.

## Evaluation Settings

- **DeepMath `val500` @ 16k:** 500 held-out DeepMath-103K problems (`difficulty` in `[3.5, 5.5]`, `split_manifest.json` from `MiniCPM5-2B-SFT-500`), `max_total_tokens=16384`, `k=1`, `T=0.6`, `top_p=0.95`, `seed=42`.
- **AIME25 @ 16k:** `math-ai/aime25` (`n=30` problems), `max_total_tokens=16384`, `k=16` (`480` rollouts/model), `T=1.0`, `top_p=0.95`, `seed=42`.
- **Scoring:** `math_verify` on the final synced `<draft>` for `interleaved` runs and on the post-`</think>` response for `standard` baselines. Raw traces and per-run summaries live under `/data/ujan/iterative-generation/runs/{sft,grpo,ppo}/<run>/eval/`.

## Results

| Model | Mode | Init / Data | Optimizer | DeepMath `val500` @ 16k | `val500` `PASS \| Fin` | `val500` Hit Budget | `val500` Multi-Draft (Mean) | AIME25 `avg@16` (±SE) | AIME25 `pass@16` | AIME25 Hit Budget |
| :--- | :--- | :--- | :--- | ---: | ---: | ---: | :---: | :---: | ---: | ---: |
| Untouched `MiniCPM5-2B-SFT` | `standard` | Base model | — | **80.6%** (403/500) | 89.6% | 10.0% | 0.0% (0.00) | **47.29%** (±7.21) | **80.0%** (24/30) | 40.8% |
| `MiniCPM5-2B-SFT-500` | `interleaved` (sys) | Qwen3.8 `[TBD]` (sys) | AdamW | 58.0% (290/500) | 75.1% | 27.2% | 83.0% (2.42) | 16.25% (±4.78) | 50.0% (15/30) | 65.0% |
| `MiniCPM5-2B-SFT-1k` | `interleaved` (sys) | Qwen3.8 `[TBD]` (sys) | AdamW | 57.0% (285/500) | 73.3% | 27.2% | 88.6% (2.49) | 20.62% (±5.28) | 50.0% (15/30) | 60.0% |
| `MiniCPM5-2B-SFT-no-sysprompt` | `interleaved` (nosys) | Qwen3.8 `[TBD]` (nosys) | AdamW | 58.6% (293/500) | 75.3% | 26.6% | 76.4% (2.39) | 21.46% (±5.55) | 43.3% (13/30) | 55.0% |
| `MiniCPM5-2B-GRPO-sft500-draft_only` | `interleaved` (sys) | `SFT-500` | AdamW | 60.6% (303/500) | 76.7% | 27.6% | 86.0% (2.60) | 18.96% (±5.35) | 46.7% (14/30) | 64.8% |
| `MiniCPM5-2B-GRPO-sft500-draft_or_post` | `interleaved` (sys) | `SFT-500` | AdamW | 58.2% (291/500) | 77.5% | 30.4% | 84.4% (2.56) | 22.50% (±5.78) | 53.3% (16/30) | 63.5% |
| `MiniCPM5-2B-GRPO-sft1k-draft_only` | `interleaved` (sys) | `SFT-1k` | AdamW | 60.6% (303/500) | 76.6% | 27.0% | 90.8% (2.68) | 21.46% (±5.40) | 50.0% (15/30) | 56.9% |
| `MiniCPM5-2B-GRPO-nosys-draft_only` | `interleaved` (nosys) | `SFT-no-sysprompt` | AdamW | 54.8% (274/500) | 73.2% | 29.6% | 77.8% (2.61) | 18.96% (±4.79) | 50.0% (15/30) | 52.9% |
| `MiniCPM5-2B-PPO-sft500-draft_only` | `interleaved` (sys) | `SFT-500` | AdamW | 58.4% (292/500) | 76.2% | 26.2% | 82.6% (2.38) | 23.54% (±5.84) | 50.0% (15/30) | 62.3% |
| `MiniCPM5-2B-PPO-sft500-draft_or_post` | `interleaved` (sys) | `SFT-500` | AdamW | 58.0% (290/500) | 78.2% | 29.0% | 81.2% (2.33) | 21.88% (±6.03) | 53.3% (16/30) | 64.0% |
| `MiniCPM5-2B-PPO-sft1k-draft_only` | `interleaved` (sys) | `SFT-1k` | AdamW | **64.6%** (323/500) | 80.4% | 22.2% | 88.8% (2.49) | 18.54% (±5.25) | 53.3% (16/30) | 65.4% |
| `MiniCPM5-2B-PPO-nosys-draft_only` | `interleaved` (nosys) | `SFT-no-sysprompt` | AdamW | 58.2% (291/500) | 75.8% | 29.0% | 79.6% (2.54) | 19.79% (±4.89) | 56.7% (17/30) | 60.4% |

## Pending Evaluations (Newer Trained Models)

- **SFT (completed):** `MiniCPM5-2B-SFT-no-sysprompt-kahan`, `MiniCPM5-2B-Midtrain-SFT-no-sysprompt`, `MiniCPM5-2B-Base-SFT-no-sysprompt`, `Qwen3.5-2B-Base-SFT-no-sysprompt`, `Qwen3.5-2B-Base-SFT-no-sysprompt-kahan`
- **PPO Kahan (completed):** `MiniCPM5-2B-SFT-kahan-PPO-nosys-draft_only-kahan`, `MiniCPM5-2B-SFT-PPO-nosys-draft_only_kahan`, `MiniCPM5-2B-Midtrain-PPO-nosys-draft_only_kahan`, `MiniCPM5-2B-Base-PPO-nosys-draft_only_kahan`
- **Training in progress:** `MiniCPM5-2B-SFT-muse-open-no-sysprompt-kahan`, `Qwen3-4B-muse-open-no-sysprompt-kahan`, `Qwen3.5-2B-Base-kahan-GRPO-nosys-draft_only-kahan`
- **Standard baselines (not yet run):** `Qwen/Qwen3-4B`, `Qwen/Qwen3.5-2B-Base`, `openbmb/MiniCPM5-2B-Midtrain`, `openbmb/MiniCPM5-2B-Base`
