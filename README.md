# Iterative Response Generation

Exploring how to train small LLMs to construct a response iteratively as a mutable text file, instead of producing a long CoT followed by the final answer.

## Motivation

- **Separate thinking from the constructed response:** Allow CoT to be as free-form as needed while progressively building and revising `response.txt`.
- **Cleaner RL credit assignment:** Evaluate and assign credit on structured intermediate response states `D_1 → D_2 → ... → D_T` instead of grading long, messy CoTs directly.
- **Live output constraints:** Apply arbitrary verifiable constraints (word limits, formatting, linters, tests, structural checks) to `response.txt` during generation (and potentiall training) so the model can iteratively converge on them.

---

## Experimental Stages

We start with **full-draft overwrites** (`<draft>...</draft>`) to test whether small models can reliably learn the iterative drafting behavior before introducing localized edit primitives (`str_replace`, `hashline`, or stable block IDs).

### Stage 1 — Append-Only CoT + Synced Full-Draft Overwrites
- **Behavior:** The model alternates short `<think>` blocks and `<draft> D_t </draft>` updates in an append-only stream until emitting `<done/>`. Each `D_t` overwrites `response.txt` (optionally returning live deterministic constraint diagnostics).
- **Context:** Full history preserved (`Prompt`, all prior `CoT_k` and `D_k`).
- **Goal:** Establish a lossless baseline for small models — verify whether they learn progressive drafting (outline/partial draft → expand/revise) and live constraint satisfaction, and measure whether superseded drafts cause version-copying interference.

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
- **Draft faithfulness baseline (`Qwen/Qwen3.8-27B` audit, cumulative CoT):** Across drafted 16k rollouts, trace-level faithfulness is `71.3–75.8%` (`83.5–87.7%` transition-level; `86.2–87.9%` on the final draft, vs. `96.5%` on teacher data). The dominant failure is `contradicts_thoughts` (`9.9–14.4%` of transitions vs. `3.1–4.3%` major solve-ahead), concentrated in multi-draft revisions and `hit_budget` timeouts (`53.5–62.5%` faithful vs. `77.0–81.0%` on clean finishes). Re-audit after RL to check whether outcome RL improves or erodes draft-CoT faithfulness *(untrained `MiniCPM5-2B-SFT` is too noisy as a judge: `κ = 0.20`, `F1 = 0.31` vs. Qwen)*.
- **Bottleneck for RL:** Relative to base at 16k, SFT has 2.7× more budget timeouts (`26.6–27.2%` vs `10.0%`) and lower accuracy when finishing cleanly (`73.3–75.4%` vs `89.6%`), primarily from reasoning degradation under the shifted CoT/drafting distribution rather than formatting errors. `SFT-no-sysprompt` is the cleanest cold-start for Stage-1 RL.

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
Tested whether untouched `MiniCPM5-2B-SFT` solves held-out problems more accurately when continuing (`expts/continuation_eval/`, user-prompt handoff, `k=4`, `16k` new tok, `T=0.6`, `top_p=0.95`) from a faithful intermediate draft (`D_v`) vs. its preceding cumulative raw CoT (`C_{<=v}`), full interleaved prefix (`v2+`), or from scratch (`NoPrefix`), excluding final drafts and post-`v1` draft-ref transitions:

| Trace Source (Faithful Pairs) | `Draft` | `CoT` (`Δ D−C`) | `FullPref` (`v2+`) | `NoPref` | `v4+` (`D / C / NP`) | HitBudg (`D / C`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `SFT-no-sysprompt` (`n=659`) | **73.0%** | 66.2% (**+6.9**) | 54.7% *(D +10.8)* | 73.3% | **57.7%** / 42.3% / 58.0% | 10.9% / 17.2% |
| `Qwen/Qwen3.8-27B` (`n=896`) | **80.3%** | 75.6% (**+4.7**) | 71.9% *(D +5.2)* | 76.6% | **75.4%** / 54.0% / 65.9% | 8.3% / 11.9% |

- **Gains grow with depth/length and hold on clean teacher CoTs:** Even on short, 100%-passing Qwen 27B CoTs (`mean 248w`), `Draft` beats `CoT` (`+4.7` overall; `+19.4` at `500–1499w`; `+21.4` at `v4+`), `FullPref` (`+5.2` overall; `+12.7` at `v4+`), and `NoPref` (`+3.7` overall, `-23%` gen tok; `+9.5` at `v4+`), driven largely by slashing 16k timeouts (`8.3%` vs `11.9%`; `15.1%` vs `32.1%` at `v4+`) *(caveat: user-prompt framing and Qwen's terse CoT style may penalize cross-model raw CoT)*.
- **Good-vs-bad prefix split & Stage-2/3 signal:** On `SFT-no-sysprompt`, `Draft` ties `NoPref` overall because gains on good traces (`orig_pass`: `87.4%` vs `83.8%`, `-1.6k` gen tok) are offset by anchoring on flawed traces (`orig_fail_done`: `64.8%` vs `73.7%`), while still outperforming `CoT` even on unfaithful transitions (`67.4%` vs `56.5%`, where CoTs are 2× longer). Crucially, append-only `FullPref` degrades even untouched `MiniCPM5-2B-SFT` to `54.7%` (`28.7%` timeouts), directly motivating Stage 2/3 context pruning onto `D_t`.

### Stage 2 — Collapse Superseded Drafts (CoT Untouched)
- **Behavior:** Same interleaved `<think>` / `<draft>` loop, but once `D_{t+1}` is written, the body of `D_t` in context is replaced with a short stub (e.g., `<draft_t superseded/>`), leaving only the active `response.txt` in full while keeping prior CoT intact.
- **Goal:** Reduce draft tokens and version interference without triggering reasoning amnesia or oscillation.

### Stage 3 — CoT Pruning + Efficient Edit Primitives
- **Behavior:** Introduce CoT pruning across turns — either deterministic chunk resets with compact carryover state (Delethink-style) or model-triggered context editing with budget hints and FLOPs-aware RL (CLM-style) — enabling bounded-context refinement loops and clean Markovian state checkpoints for turn-level RL.
- **Extensions:** Once full-overwrite iterative behavior works, ablate localized edit interfaces (stable block IDs, `hashline`, `str_replace`) against full overwrite for token efficiency and lower regression rates.

---

## Key Diagnostics & Pitfalls to Track

- **Collapse to think-then-write:** Model delays writing `D_1` until the end of a long CoT instead of drafting early.
- **Stopping failure:** Premature `<done/>` corresponding to fluent early drafts vs. endless lateral paraphrasing.
- **Constraint regression rate:** Fixing one constraint via full overwrite accidentally breaking an already-satisfied constraint.
- **Amnesia & oscillation (Stage 3):** Pruning/editing CoT erasing rejected hypotheses or epistemic uncertainty, or causing CoT notes to leak into `response.txt`.

## Closest Related Work

- **Context Language Models** (Shao et al., 2026, `arXiv:2609.37725`) — model-edited context file + Suffix Cache Reuse + success-gated FLOPs RL.
- **Plantain** (Liang et al., Google DeepMind, `arXiv:2512.03176`) & **Interleaved Reasoning via RL** (Xie et al., `arXiv:2505.19640`) — short CoT interleaved with early plans/partial outputs (append-only).
- **PEER** (Schick et al., Meta AI, ICLR 2023, `arXiv:2208.11663`) & **AgentCPM-Report** (Li et al., `arXiv:2602.06540`) — building and revising a mutable draft/outline incrementally from scratch.
- **The Markovian Thinker / Delethink** (Aghajohari et al., `arXiv:2510.06557`) — chunked RL with CoT resets and learned textual carryover on small (1.5B) models.
- **SCoRe** (Kumar et al., ICLR 2025, `arXiv:2409.12917`), **PAG** (Jiang et al., `arXiv:2506.10406`), **MRT** (Qu et al., ICML 2025, `arXiv:2503.07572`), and **AnytimeReasoner / BRPO** (`arXiv:2505.13438`) — RL training recipes for multi-turn revision, selective stopping, and dense intermediate progress credit.
