# Iterative Response Generation

Exploring how to train small LLMs to construct a response iteratively as a mutable text file, instead of producing a long CoT followed by the final answer. We have two threads currently : 

- **Self draft:** The model itself is in charge of the text file / response. It reasons in its CoT, then updates the response or draft as needed before continuing to reason.
- **Separate drafter:** The model reasons in its CoT and a separate drafter updates the draft given the previous draft and the CoT that followed.

## Motivation

The motivations can be manyfold depending on how we implement this.

- **Free form CoT:** This applies to the self draft mechanism. This might allow the CoT to be as free-form as needed while progressively building and revising `response.txt`.
- **Semantic CoT:** If we have drafter that is trained to draft faithfully given the previous draft and the following CoT, then it might force the model to produce semantically meaningful CoT. 
- **Cleaner RL credit assignment:** Credit assignment on the drafts `D_1 → D_2 → ... → D_T` might be easier than grading long, messy CoTs directly. For the separate drafter setup, we could model the drafts as states and the intermediate CoTs as actions. The drafter is then in charge of environment transitions.
- **Live output constraints:** `response.txt` is always visible to the user providing greater interpretability of the reasoning process. We could also apply arbitrary verifiable constraints (word limits, formatting, linters, tests, structural checks) to `response.txt` during generation (and potentially training) so the model can iteratively converge on them.

---

## Self Draft

We start with `self draft` and full-draft overwrites to test whether small models can reliably learn the iterative drafting behavior before introducing localized edit primitives (`str_replace`, `hashline`).

### Stage 1 — Append-Only CoT + Synced Full-Draft Overwrites
- **Behavior:** The model alternates short `<think>` blocks and `<draft> D_t </draft>` updates in an append-only stream until emitting `<done/>`. Each `D_t` overwrites `response.txt` (optionally returning live deterministic constraint diagnostics).
- **Context:** Full history preserved (`Prompt`, all prior `CoT_k` and `D_k`).
- **Goal:** Establish a baseline for small models — verify whether they learn progressive drafting (outline/partial draft → expand/revise) and live constraint satisfaction, and measure whether superseded drafts cause version-copying interference.

**Math scoring.** Interleaved evaluation and RL rewards grade only the last synced draft, and standard evaluation grades the post-`</think>` response. If the graded text contains `\boxed{...}`, the last box determines the score. Unboxed text uses standard answer extraction unless an interleaved draft contains an incomplete marker such as `TBD`, `TODO`, or `[In progress]`. SFT targets still require a correct boxed answer. The historical results below used unrestricted full-text fallback.

**Rechecked SFT data.** The SFT loader now rechecks DeepMath targets after splitting. It excludes failures from training and validation loss while preserving all held-out question IDs for generation. Counts below precede token-length filtering. The prompt-free Qwen set is a subset of the full Qwen set.

| Teacher data | Original | No valid box | Box failed verification | Kept | Kept train | Kept validation targets |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen | 10,643 | 704 | 37 | 9,902 | 9,440 | 462 |
| Qwen prompt-free | 5,552 | 275 | 26 | 5,251 | 5,009 | 242 |
| Muse prompt-free | 9,717 | 301 | 9 | 9,407 | 8,929 | 478 |

Run `python -m expts.sft_data.verify_sft_dataset --input FILE --split-manifest MANIFEST` to export verified rows and per-ID rejection reports under `boxed/` beside the source file. For SFT on a subset or export, pass the original `--split_manifest` recorded in its report to avoid reshuffling held-out questions into training. For generation on all 500 questions, use the original full Qwen or Muse file with its matching manifest.

#### SFT Cold-Start (`MiniCPM5-2B-SFT`, DeepMath-103K)
Full-parameter SFT (`expts/sft/`) on audited, `math_verify`-verified `Qwen/Qwen3.8-27B` traces (`10,143` train with reasoner system prompt; `5,293` train after dropping prompt/environment references for prompt-free raw-question SFT), masking loss on prompt and `<file_sync>` spans. Evaluated on the same 500 held-out problems (`T=0.6`, `top_p=0.95`, `seed=42`):

| Model (Eval Mode) | PASS @ 8k | PASS @ 16k | PASS \| Finish (16k) | Hit Budget (16k) | Any / Multi Draft (16k) | Faithful Trace / Trans (16k) |
| :--- | ---: | ---: | ---: | ---: | :---: | :---: |
| Untouched Base (`standard`, raw Q) | 71.8% | **80.6%** | 89.6% | 10.0% | 0% / 0% | — |
| `SFT-500` (`interleaved`, sysprompt) | 51.0% | **58.0%** | 75.1% | 27.2% | 98.2% / 83.0% | 75.8% / 87.0% |
| `SFT-1k` (`interleaved`, sysprompt) | 54.8% | **57.0%** | 73.3% | 27.2% | 99.4% / 88.6% | 75.7% / 87.7% |
| `SFT-no-sysprompt` (500 steps, raw Q) | 55.4% | **58.6%** | 75.4% | 26.6% | 95.6% / 76.4% | 71.3% / 83.5% |

- **Native drafting works:** Prompting untouched `MiniCPM5-2B-SFT` yields 0% valid interleaved traces; after prompt-free SFT, it drafts by default on `95.6%` of raw questions (`76.4%` multi-draft, `0.0%` hallucinated `<file_sync>`, `1.0%` prompt-ref meta-talk vs `40.4%` with system prompt).
- **SFT plateaus ~22 pts below base:** All three SFT runs converge to `57.0–58.6%` at 16k (`-22.0` to `-23.6` pts vs base); doubling steps (`500` → `1k`) or budget (`8k` → `16k`) does not close the gap.
- **Preserving standard behavior** : When SFT-500 is evaluated in standard (non-drafting) mode at 8k, it still scores 73.8% (vs. 71.8% untouched base at 8k) — so **SFT didn't destroy base math ability**; the drop is specific to the interleaved rollout distribution.
- **Draft faithfulness baseline (`Qwen/Qwen3.8-27B` audit, cumulative CoT):** Across drafted 16k rollouts, trace-level faithfulness is `71.3–75.8%` (`83.5–87.7%` transition-level; `86.2–87.9%` on the final draft, vs. `96.5%` on teacher data). Re-audit after RL to check whether outcome RL improves or erodes draft-CoT faithfulness *(untrained `MiniCPM5-2B-SFT` is too noisy as a judge: `κ = 0.20`, `F1 = 0.31` vs. Qwen)*.
- **Bottleneck for RL:** Relative to base at 16k, SFT has 2.7× more budget timeouts (`26.6–27.2%` vs `10.0%`) and lower accuracy when finishing cleanly (`73.3–75.4%` vs `89.6%`), primarily from reasoning degradation under the shifted CoT/drafting distribution rather than formatting errors. **`SFT-no-sysprompt` is the cleanest cold-start for Stage-1 RL**.

#### Draft vs. Raw CoT Legibility 
Tested whether a 2B model parses its current reasoning state more accurately from synced drafts than from raw CoT prefixes via structured JSON State Card extraction (std_cot : Untouched MiniCPM5-2B-SFT in standard mode) :

| Reader | `sft_draft` Acc (Maj Err) | `std_cot` Acc (Maj Err) | `std_cot >=3000w` Acc | 
| :--- | :---: | :---: | ---: | 
| Untouched `MiniCPM5-2B-SFT` | **81.9%** (5.0%) | **66.0%** (15.8%) | 42.5% |
| `SFT-500` (self-reader) | **83.7%** (5.3%) | **57.7%** (26.1%) | 17.5% |
| `Qwen/Qwen3.8-27B` | **96.2%** (0.8%) | **97.2%** (0.8%) | 90.0% |

- **Small-model length cliff:** `Qwen/Qwen3.8-27B` parses both drafts and raw CoTs near ceiling, whereas untouched `MiniCPM5-2B-SFT` drops sharply on `std_cot` past `1500w` (`71.9–76.2%` at `200–1499w` → `57.5%` at `1500–2999w` → `42.5%` at `>=3000w` and `37.5%` on `hit_budget` loops), while staying flat on `sft_draft` (`~80–84%`, `4–5%` major error).
- **SFT long-context degradation:** `SFT-500` reads short drafts (`83.7%`) and `<500w` `std_cot` (`80.0–87.7%`) slightly better than untouched base with `<1%` `<draft>` leakage, but degrades steeply on `>=500w` `std_cot` (`60.4%` → `40.0%` → `17.5%`), frequently ignoring everything past the opening ~150 words. `sft_draft` vs. `std_cot` is the clean comparison.

#### Draft vs. Raw CoT Continuation Utility
Tested whether untouched `MiniCPM5-2B-SFT` solves held-out problems more accurately when continuing (`expts/eval/`, user-prompt handoff, `k=4`, `16k` new tok, `T=0.6`, `top_p=0.95`) from a faithful intermediate draft (`D_v`) vs. its preceding cumulative raw CoT (`C_{<=v}`), full interleaved prefix (`v2+`), or from scratch (`NoPrefix`), excluding final drafts and post-`v1` draft-ref transitions:

| Trace Source (Faithful Pairs) | `Draft` | `CoT` (`Δ D−C`) | `FullPref` (`v2+`) | `NoPref` | `v4+` (`D / C / NP`) | HitBudg (`D / C`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `SFT-no-sysprompt` (`n=659`) | **73.0%** | 66.2% (**+6.9**) | 54.7% *(D +10.8)* | 73.3% | **57.7%** / 42.3% / 58.0% | 10.9% / 17.2% |
| `Qwen/Qwen3.8-27B` (`n=896`) | **80.3%** | 75.6% (**+4.7**) | 71.9% *(D +5.2)* | 76.6% | **75.4%** / 54.0% / 65.9% | 8.3% / 11.9% |

- **Gains grow with depth/length and hold on clean teacher CoTs:** Even on short, 100%-passing Qwen 27B CoTs (`mean 248w`), `Draft` beats `CoT` (`+4.7` overall; `+19.4` at `500–1499w`; `+21.4` at `v4+`), `FullPref` (`+5.2` overall; `+12.7` at `v4+`), and `NoPref` (`+3.7` overall, `-23%` gen tok; `+9.5` at `v4+`), driven largely by slashing 16k timeouts (`8.3%` vs `11.9%`; `15.1%` vs `32.1%` at `v4+`) *(caveat: user-prompt framing and Qwen's terse CoT style may penalize cross-model raw CoT)*.
- **Good-vs-bad prefix split & Stage-2/3 signal:** On `SFT-no-sysprompt`, `Draft` ties `NoPref` overall because gains on good traces (`orig_pass`: `87.4%` vs `83.8%`, `-1.6k` gen tok) are offset by anchoring on flawed traces (`orig_fail_done`: `64.8%` vs `73.7%`), while still outperforming `CoT` even on unfaithful transitions (`67.4%` vs `56.5%`, where CoTs are 2× longer). Crucially, append-only `FullPref` degrades even untouched `MiniCPM5-2B-SFT` to `54.7%` (`28.7%` timeouts), directly motivating Stage 2/3 context pruning onto `D_t`.

#### Stage-1 Outcome RL (GRPO & PPO)
Trained 9 Stage-1 outcome-only RL runs (`expts/grpo/`, `expts/ppo/`; `500` steps, `8k` rollouts, `T=1.0`, `lr=1e-6`, `beta=0.0`, pure `math_verify` rewards `draft_only` / `draft_or_post`) from the three SFT checkpoints, evaluated on the same 500 held-out problems (`T=0.6`, `top_p=0.95`, `seed=42`):

| Model (SFT Init) | PASS @ 8k | PASS @ 16k (`Δ vs SFT`) | PASS \| Finish (16k) | Hit Budget (16k) | Any / Multi Draft (16k) | Faithful Trace / Trans (16k) |
| :--- | ---: | :---: | ---: | ---: | :---: | :---: |
| `GRPO-sft500-draft_only` (`SFT-500`) | 55.2% | 60.6% (`+2.6`) | 76.7% | 27.6% | 99.6% / 86.0% | — |
| `GRPO-sft500-draft_or_post` (`SFT-500`) | 55.8% | 58.2% (`+0.2`) | 77.5% | 30.4% | 99.6% / 84.4% | — |
| `PPO-sft500-draft_only` (`SFT-500`) | 53.6% | 58.4% (`+0.4`) | 76.2% | 26.2% | 97.8% / 82.6% | — |
| `PPO-sft500-draft_only-no-mask` (`SFT-500`) | 55.2% | 58.2% (`+0.2`) | 77.7% | 28.6% | 98.6% / 80.4% | — |
| `PPO-sft500-draft_or_post` (`SFT-500`) | 54.4% | 58.0% (`0.0`) | 78.2% | 29.0% | 97.8% / 81.2% | — |
| `GRPO-sft1k-draft_only` (`SFT-1k`) | 56.4% | 60.6% (`+3.6`) | 76.6% | 27.0% | 99.8% / 90.8% | — |
| **`PPO-sft1k-draft_only`** (`SFT-1k`) | **60.8%** | **64.6% (`+7.6`, `p=0.002`)** | **80.4%** | **22.2%** | 99.4% / 88.8% | **76.5% / 87.2%** |
| `GRPO-nosys-draft_only` (`SFT-no-sysprompt`) | 52.4% | 54.8% (`-3.8`) | 73.2% | 29.6% | 96.6% / 77.8% | — |
| `PPO-nosys-draft_only` (`SFT-no-sysprompt`) | 53.6% | 58.2% (`-0.4`) | 75.8% | 29.0% | 97.8% / 79.6% | — |

- **No drafting collapse (even under `draft_or_post`):** Multi-draft rates (`77.8–90.8%`), median pre-`v1` CoT (`232–242` tok sys / `324–328` nosys), substantive revisions (`95.1–98.0%`), and hygiene stayed intact across all 9 runs (`math_pass_on_post <= 0.2%`). Caveat: `lr=1e-6` over 500 steps moved policies modestly, so non-collapse may not hold under stronger RL.
- **Accuracy mostly flat; still far behind base:** Only `PPO-sft1k-draft_only` gained significantly (`+6.0` @ 8k, `+7.6` @ 16k, McNemar `p=0.002`), while still trailing untouched base by `-16.0` pts (`64.6%` vs `80.6%`). The other 8 runs were statistically flat or slightly negative at 16k (`p >= 0.16`). In training logs (`T=1.0`), unmasked GRPO and `PPO-no-mask` (`mask_truncated_completions=False`) drifted down in reward and up in entropy/timeouts, whereas masked PPO trended up cleanly.
- **Faithfulness preserved on `PPO-sft1k-draft_only`:** Re-auditing with `Qwen/Qwen3.8-27B` (`16k`, cumulative CoT) gives `76.5%` trace / `87.2%` transition / `88.1%` final-draft faithfulness (vs `75.7% / 87.7% / 87.9%` for `SFT-1k`; `Faithful-PASS` rose `+5.0` pts from `46.2%` to `51.2%`), confirming the gain did not come from solve-ahead gaming.

### Stage 2 — Collapse Superseded Drafts (CoT Untouched)
- **Behavior:** Same interleaved `<think>` / `<draft>` loop, but once `D_{t+1}` is written, the body of `D_t` in context is replaced with a short stub (e.g., `<draft_t superseded/>`), leaving only the active `response.txt` in full while keeping prior CoT intact.
- **Goal:** Reduce draft tokens and version interference without triggering reasoning amnesia or oscillation.

### Stage 3 — CoT Pruning + Efficient Edit Primitives
- **Behavior:** Introduce CoT pruning across turns — either deterministic chunk resets with compact carryover state (Delethink-style) or model-triggered context editing with budget hints and FLOPs-aware RL (CLM-style) — enabling bounded-context refinement loops and clean Markovian state checkpoints for turn-level RL.
- **Extensions:** Once full-overwrite iterative behavior works, ablate localized edit interfaces (stable block IDs, `hashline`, `str_replace`) against full overwrite for token efficiency and lower regression rates.

---

## Separate Drafter

Here we model the drafts as states and the intermediate CoTs as actions. This is also possible for the `self draft` setup but then we would need separate policies for CoT and draft generations. Here the policy is only concerned with CoT generation. A separate drafter handles state transitions by reading the previous state (draft in `response.txt`) and the following CoT and constructing the next state.

### Stage 1 — Drafter SFT Training

- **Behavior:** We want the drafter to be semantically faithful to the previous state $s_{t-1}$ and action $a_{t-1}$. It should not infer attributes of $s_t$ that are not present in $s_{t-1}$ or $a_{t-1}$. We will create synthetic data to SFT-train a small drafter to this end.
- **Goal:** If the drafter is faithful and reliable, the actions of the model need to be semantically meaningful to drive meaningful changes to the state.
- **Avoid clean-only SFT:** With training solely on clean, verified teacher traces, the drafter might learn to fix math errors and solve ahead. 
- **Contrastive preference alignment (DPO/CPO):** Might be an option after SFT.
- **Reward hacking:** When training a policy via turn-level PPO against a frozen neural drafter, the drafter acts as a learned world model and is vulnerable to policy exploitation, especially *solve-ahead hacking*, where the policy emits vague hints to offload reasoning onto the drafter.

We will later also look at RL training of the drafter and perhaps jointly training the drafter and the model after drafter pre-training.

---

## Closest Related Work

- **Context Language Models** (Shao et al., 2026, `arXiv:2609.37725`) — model-edited context file + Suffix Cache Reuse + success-gated FLOPs RL.
- **Plantain** (Liang et al., Google DeepMind, `arXiv:2512.03176`) & **Interleaved Reasoning via RL** (Xie et al., `arXiv:2505.19640`) — short CoT interleaved with early plans/partial outputs (append-only).
- **PEER** (Schick et al., Meta AI, ICLR 2023, `arXiv:2208.11663`) & **AgentCPM-Report** (Li et al., `arXiv:2602.06540`) — building and revising a mutable draft/outline incrementally from scratch.
- **The Markovian Thinker / Delethink** (Aghajohari et al., `arXiv:2510.06557`) — chunked RL with CoT resets and learned textual carryover on small (1.5B) models.
- **ReSum / ReSumTool** (Wu et al., `arXiv:2509.13313`), **InftyThink / InftyThink+** (Yan et al., ICLR 2026, `arXiv:2503.06692`, `arXiv:2602.06960`), **IterResearch** (`arXiv:2511.07327`), and **MemAgent** (Yu et al., ICLR 2026 Oral, `arXiv:2507.02259`) — Markovian iterative reasoning and dedicated/learned state summarizers that overwrite a compact workspace state between turns.
- **Context-Folding / FoldGRPO** (Sun et al., `arXiv:2510.11967`), **SUPO** (Lu et al., `arXiv:2510.06727`), and **ActiveContext** (Li et al., `arXiv:2604.11462`) — decoupling context curation/summarization from reasoning and optimizing both via RL.
- **SCoRe** (Kumar et al., ICLR 2025, `arXiv:2409.12917`), **PAG** (Jiang et al., `arXiv:2506.10406`), **MRT** (Qu et al., ICML 2025, `arXiv:2503.07572`), and **AnytimeReasoner / BRPO** (`arXiv:2505.13438`) — RL training recipes for multi-turn revision, selective stopping, and dense intermediate progress credit.
- **Context-DPO** (Bi et al., ACL 2025 Findings, `arXiv:2412.15280`), **CPO for Factual Summarization** (Feng et al., EMNLP 2024 Findings, `arXiv:2310.19347`), and **Context-Aware Decoding (CAD)** (Shi et al., NAACL 2024, `arXiv:2305.14739`) — enforcing strict context-faithfulness and suppressing parametric override / unsupported inferences via contrastive preference alignment and decoding.
- **DreamGym** (`arXiv:2511.03773`), **WMA** (Chae et al., ICLR 2025, `arXiv:2410.13232`), and **WebDreamer** (Gu et al., NeurIPS 2024, `arXiv:2411.06559`) — text-based LLM world models for state transitions, transition-focused state diffs, and mitigating policy exploitation of frozen neural simulators during RL.
