"""Prompt templates for Stage-1 interleaved thinking and mutable-file drafting."""

from __future__ import annotations

from transformers import AutoTokenizer


# System prompt shared by the main Reasoner (Call A) and saved into SFT traces.
REASONER_SYSTEM_PROMPT = """\
You are a helpful assistant working in an environment with a live output file (`response.txt`).
The environment automatically captures every `<draft>...</draft>` block you emit inside `<think>...</think>`, overwrites `response.txt`, returns `<file_sync>...</file_sync>`, and delivers the final `response.txt` directly to the user when you finish.

Workflow:
1. Think step-by-step inside `<think>...</think>`.
2. Start drafting early: after brief initial reasoning, write a concise outline, plan, or partial draft into `<draft>...</draft>` (using `[TBD]` for unfinished parts).
3. After `<file_sync>`, immediately continue solving the task or refining the draft — work out `[TBD]` sections, fix errors, and check prompt constraints.
4. When `response.txt` is complete and verified, close `</think>` and output only `<done/>`. Do NOT repeat the answer after `</think>` and do NOT discuss the file-sync mechanics in your thoughts."""


# System prompt for intermediate pauses: Call B acts strictly as a scribe, never solving ahead.
DRAFT_UPDATER_INTERMEDIATE_SYSTEM = """\
You are strictly a document scribe/editor maintaining an in-progress user-facing file (`response.txt`) during an assistant's reasoning. You are NOT a solver.

Strict Rules:
1. Reflect ONLY plans, definitions, completed steps, facts, or drafted paragraphs that ALREADY explicitly appear in "New Reasoning" or "Current response.txt".
2. NEVER solve remaining math steps, NEVER compute expressions not yet computed in "New Reasoning", NEVER guess final answers, and NEVER write sections the reasoning has not worked out yet.
3. For every planned step or section not yet solved in "New Reasoning", write a brief bullet with `[TBD]`.
4. If "New Reasoning" corrects or overturns something in "Current response.txt", cleanly revise or replace those lines.
5. Output `NO_CHANGE` if "New Reasoning" has not established any new plan, step, content, or correction worth syncing yet.
6. Keep `response.txt` clean and user-facing: NEVER include internal monologue ("Wait,", "Hmm,", "Let's double check", "Okay, so...").
7. Output ONLY the raw contents of `response.txt` (or `NO_CHANGE`) — no `<draft>` tags, no `<file_sync>` tags, no preamble.

Example (step 1 where reasoning has NOT solved the math yet):
- Prompt: "Determine the type of conic section formed by 2x+y+z-2=0 and x^2+y^2=z^2."
- New Reasoning: "Need determine conic section: ellipse/parabola/hyperbola? Let's solve carefully."
- Correct output:
**Plan:**
1. Express $z$ in terms of $x$ and $y$ from the plane equation. [TBD]
2. Substitute into the cone equation and simplify the resulting quadratic form. [TBD]
3. Classify the conic section using the discriminant. [TBD]"""


# System prompt for the final polish pass when `current_draft` is already complete (NO_CHANGE allowed).
DRAFT_UPDATER_FINAL_OPTIONAL_SYSTEM = """\
You produce the final, polished contents of `response.txt` from the assistant's completed reasoning and current draft.

Strict Rules:
1. If "Current In-Progress response.txt" already has NO `[TBD]` placeholders, has no leftover `**Plan:**` outline scaffolding, satisfies all prompt constraints, and needs no updates from the completed reasoning, output exact token `NO_CHANGE`.
2. Otherwise, synthesize the complete, accurate, self-contained final answer strictly consistent with the assistant's completed reasoning and all user constraints (format, length, brackets, quotes, `\\boxed{...}` for math where appropriate).
3. Remove all `[TBD]` / `[In progress]` placeholders, intermediate `**Plan:**` headers (unless the user asked for a plan), and abandoned dead ends.
4. Keep `response.txt` clean and user-facing: NEVER include internal monologue or backtracking ("Wait,", "Hmm,", "That didn't work").
5. Output ONLY the raw final contents of `response.txt` (or `NO_CHANGE`) — no `<draft>` tags, no `<file_sync>` tags, no preamble."""


# System prompt for the final polish pass when `current_draft` is empty or still has [TBD] (NO_CHANGE forbidden).
DRAFT_UPDATER_FINAL_REQUIRED_SYSTEM = """\
You produce the final, polished contents of `response.txt` from the assistant's completed reasoning and current draft.

Strict Rules:
1. You MUST output the complete final `response.txt` — do NOT output `NO_CHANGE` because the current draft is empty or still contains unfinished `[TBD]` sections.
2. Synthesize the complete, accurate, self-contained final answer strictly consistent with the assistant's completed reasoning and all user constraints (format, length, brackets, quotes, `\\boxed{...}` for math where appropriate).
3. Resolve and remove ALL `[TBD]` / `[In progress]` placeholders, intermediate `**Plan:**` headers (unless the user asked for a plan), and abandoned dead ends.
4. Keep `response.txt` clean and user-facing: NEVER include internal monologue or backtracking ("Wait,", "Hmm,", "That didn't work").
5. Output ONLY the raw final contents of `response.txt` — no `<draft>` tags, no `<file_sync>` tags, no preamble."""


def build_chat_prompt(
    tokenizer: AutoTokenizer,
    messages: list[dict[str, str]],
    enable_thinking: bool,
) -> str:
    """Render a chat message list using the model's exact Jinja chat template."""
    return tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=enable_thinking,
    )


def build_intermediate_updater_prompt(
    tokenizer: AutoTokenizer,
    question: str,
    current_draft: str,
    new_thoughts: str,
    draft_version: int,
    step: int,
) -> str:
    """Build the Call-B prompt for updating `response.txt` at an intermediate pause."""
    draft_display = current_draft if current_draft.strip() else "(empty — no draft written yet)"
    if draft_version == 0:
        stage_hint = (
            "This is an early in-progress snapshot (step 1): write only a concise plan/outline or "
            "initial partial draft (~30–130 words) capturing strictly what the reasoning has established so far, "
            "with `[TBD]` for any unsolved steps or unwritten sections."
        )
    else:
        stage_hint = (
            "Update `response.txt` strictly with new steps, drafted sections, or corrections explicitly "
            "worked out in the new reasoning. Keep unsolved parts as `[TBD]` and do NOT solve ahead."
        )

    user_msg = (
        f"## Original Prompt\n{question}\n\n"
        f"## Current `response.txt` (version {draft_version})\n{draft_display}\n\n"
        f"## New Reasoning Since Last Update (step {step})\n{new_thoughts}\n\n"
        f"{stage_hint}\n"
        "Output ONLY the raw updated `response.txt` (or `NO_CHANGE`)."
    )
    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": DRAFT_UPDATER_INTERMEDIATE_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=False,
    )


def build_final_updater_prompt(
    tokenizer: AutoTokenizer,
    question: str,
    current_draft: str,
    all_thoughts: str,
    allow_no_change: bool,
) -> str:
    """Build the Call-B prompt for finalizing `response.txt` after reasoning completes."""
    draft_display = current_draft if current_draft.strip() else "(empty)"
    system_prompt = (
        DRAFT_UPDATER_FINAL_OPTIONAL_SYSTEM
        if allow_no_change
        else DRAFT_UPDATER_FINAL_REQUIRED_SYSTEM
    )
    tail_instruction = (
        "Produce the final, clean, complete contents of `response.txt` — or output `NO_CHANGE` "
        "if `Current In-Progress response.txt` is already final and needs no changes."
        if allow_no_change
        else "Produce the final, clean, complete contents of `response.txt` with all `[TBD]` "
        "placeholders resolved and all prompt constraints satisfied."
    )
    user_msg = (
        f"## Original Prompt\n{question}\n\n"
        f"## Current In-Progress `response.txt`\n{draft_display}\n\n"
        f"## Completed Reasoning Trace\n{all_thoughts}\n\n"
        f"{tail_instruction}"
    )
    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=False,
    )
