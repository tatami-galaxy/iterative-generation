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

`MiniCPM5-2B-SFT-Drafting` is the current model we are working with after SFT-ing on Qwen3.8-27B draft interleaved traces and then PPO-ed with outcome rewards on Deepmath.



### Stage 2 — Collapse Superseded Drafts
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
