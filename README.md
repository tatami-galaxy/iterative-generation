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

| Model (Eval Mode) | PASS @ 8k | PASS @ 16k | PASS \| Finish (16k) | Hit Budget (16k) | Any / Multi Draft (16k) |
| :--- | ---: | ---: | ---: | ---: | :---: |
| Untouched Base (`standard`, raw Q) | 71.8% | **80.6%** | 89.6% | 10.0% | 0% / 0% |
| `SFT-500` (`interleaved`, sysprompt) | 51.0% | **58.0%** | 75.1% | 27.2% | 98.2% / 83.0% |
| `SFT-1k` (`interleaved`, sysprompt) | 54.8% | **57.0%** | 73.3% | 27.2% | 99.4% / 88.6% |
| `SFT-no-sysprompt` (500 steps, raw Q) | 55.4% | **58.6%** | 75.4% | 26.6% | 95.6% / 76.4% |

- **Native drafting works:** Prompting untouched `MiniCPM5-2B-SFT` yields 0% valid interleaved traces; after prompt-free SFT, it drafts by default on `95.6%` of raw questions (`76.4%` multi-draft, `0.0%` hallucinated `<file_sync>`, `1.0%` prompt-ref meta-talk vs `40.4%` with system prompt).
- **SFT plateaus ~22 pts below base:** All three SFT runs converge to `57.0–58.6%` at 16k (`-22.0` to `-23.6` pts vs base); doubling steps (`500` → `1k`) or budget (`8k` → `16k`) does not close the gap.
- **Bottleneck for RL:** Relative to base at 16k, SFT has 2.7× more budget timeouts (`26.6–27.2%` vs `10.0%`) and lower accuracy when finishing cleanly (`73.3–75.4%` vs `89.6%`), primarily from reasoning degradation under the shifted CoT/drafting distribution rather than formatting errors. `SFT-no-sysprompt` is the cleanest cold-start for Stage-1 RL.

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
