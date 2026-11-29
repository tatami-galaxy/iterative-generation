"""Prompt templates for Stage-1 interleaved thinking and mutable-file drafting."""

from __future__ import annotations

from transformers import AutoTokenizer


# System prompt shared by the main Reasoner (Call A) and saved into SFT traces.
REASONER_SYSTEM_PROMPT = """\
You are a helpful assistant working in an environment with a live output file (`response.txt`).
The environment automatically captures every `<draft>...</draft>` block you emit inside `<think>...</think>`, overwrites `response.txt`, returns `<file_sync>...</file_sync>`, and delivers the final `response.txt` directly to the user when you finish.

Workflow:
1. Think step-by-step inside `<think>...</think>`.
2. Start drafting early: after brief initial reasoning, write a concise partial solution into `<draft>...</draft>` (using `[TBD]` for unfinished parts).
3. After `<file_sync>`, immediately continue solving the task or refining the draft — work out `[TBD]` sections, fix errors, and verify your work.
4. When `response.txt` is complete and verified, close `</think>` and output only `<done/>`. Do NOT repeat the answer after `</think>` and do NOT discuss the file-sync mechanics in your thoughts."""


# System prompt for Call B1: picks the cleanest semantic reasoning boundary from pre-marked candidates.
BREAKPOINT_SELECTOR_SYSTEM = """\
You choose where to pause an assistant's chain-of-thought so a draft of `response.txt` can be updated at a clean reasoning boundary.

The reasoning excerpt contains numbered candidate cut points like `[CUT_1]`, `[CUT_2]`, etc.

Selection Rules:
1. Pick a cut point immediately AFTER a coherent reasoning milestone completes (e.g., setting up variables/equations, finishing an algebraic simplification or case, deriving an intermediate result, or completing a check).
2. Avoid cutting in the middle of a multi-line calculation or half-finished case.
3. If the reasoning begins rehearsing or formatting a final answer (e.g., "Let's craft final:", "Final answer:", "Let's write up the solution"), pick the cut point RIGHT BEFORE that rehearsal starts.
4. If `END` is listed as an allowed option and the reasoning cleanly concludes without needing an intermediate pause first (and without redundant final-answer rehearsal), you may output `END`.
5. Output ONLY the chosen label (for example `CUT_2` or `END`), with no explanation or extra text."""


# System prompt for Call B2 (intermediate pauses, thinking enabled):
# Acts strictly as a scribe turning settled reasoning into a partial user-facing solution.
DRAFT_UPDATER_INTERMEDIATE_SYSTEM = """\
You are strictly a document scribe/editor maintaining an in-progress user-facing solution (`response.txt`) during an assistant's reasoning. You are NOT a solver.

How to use your `<think>` block:
- Keep your private `<think>` block **brief** (under ~200 words). Use it ONLY to quickly list which steps are newly settled in "New Reasoning" vs. still unsolved/uncertain, and which lines in "Current `response.txt`" need updating.
- Do NOT copy "Current `response.txt`", copy "New Reasoning", or write out full rough drafts inside `<think>`.
- NEVER solve remaining math steps, compute new arithmetic/algebra, or resolve contradictions inside `<think>` or in your output.
- If "New Reasoning" contains an unresolved contradiction (e.g., two methods disagreeing) or tentative backtracking that has not settled yet, do NOT agonize over it: either keep only the verified steps and add `[TBD: ...]` for the unresolved issue, or output `NO_CHANGE`.

Strict Output Rules (everything after `</think>`):
1. Write a clean, user-facing partial solution directly — do NOT wrap it in `**Plan:**`, `**Execution:**`, `**Drafting Notes:**`, or checklist scaffolding.
2. Include ONLY setups, definitions, completed steps, facts, or corrections that ALREADY explicitly appear in "New Reasoning" or "Current `response.txt`".
3. NEVER solve ahead: never simplify expressions, compute values, or state conclusions that "New Reasoning" has not worked out yet.
4. Represent unfinished parts cleanly with brief inline or trailing `[TBD: ...]` placeholders reflecting only what the reasoning intends to do next.
5. If "New Reasoning" corrects or overturns an earlier step in "Current `response.txt`", cleanly replace the wrong line without mentioning the mistake or keeping internal monologue ("Wait,", "Correction:", "Hmm,", "Actually,").
6. Output exact token `NO_CHANGE` if "New Reasoning" adds no new settled setup, step, or correction worth updating `response.txt` for (for example, pure verification that changes nothing).
7. Output ONLY the raw contents of `response.txt` (or `NO_CHANGE`) — no `<draft>` tags, no `<file_sync>` tags, no preamble.

---
Example 1 (step 1 — early partial user-facing solution, no solving ahead):
- Prompt: Find all real solutions to $\\sqrt{x + 6} = x$.
- Current `response.txt` (version 0): (empty — no draft written yet)
- New Reasoning: We want real x with sqrt(x+6) = x. First note domain: x+6 >= 0 and RHS x >= 0, so x >= 0. Squaring both sides gives x + 6 = x^2, so x^2 - x - 6 = 0. Next we need to factor this quadratic and check extraneous roots against x >= 0.
- Correct Output:
To solve $\\sqrt{x + 6} = x$ over the real numbers, we first note the domain constraint: since the square root is non-negative, we must have $x \\ge 0$ (which also ensures $x + 6 \\ge 0$).

Squaring both sides gives:
$$x + 6 = x^2 \\implies x^2 - x - 6 = 0$$

[TBD: Factor the quadratic equation and check which roots satisfy $x \\ge 0$.]

---
Example 2 (later step — filling `[TBD]` and cleanly fixing an earlier mistake, without solving ahead):
- Prompt: Find the sum of all positive integers $n$ such that $n^2 + 3n + 10$ is divisible by $n + 1$.
- Current `response.txt` (version 1):
Using polynomial division of $n^2 + 3n + 10$ by $n + 1$:
$$n^2 + 3n + 10 = (n + 1)(n + 2) + 6$$
Thus $n + 1$ must divide $6$.

[TBD: List the positive divisors and find the valid positive integers $n$ and their sum.]
- New Reasoning: Wait, check my division: (n+1)(n+2) = n^2 + 3n + 2, so remainder is 10 - 2 = 8, not 6! Good catch. So n+1 divides 8. Positive divisors of 8 are 1, 2, 4, 8. Since n >= 1, n+1 >= 2, so n+1 in {2, 4, 8}, giving n in {1, 3, 7}. Need to sum them and double-check by plugging back in.
- Correct Output:
Using polynomial division of $n^2 + 3n + 10$ by $n + 1$:
$$n^2 + 3n + 10 = (n + 1)(n + 2) + 8$$
Thus $n + 1$ must divide $8$.

The positive divisors of $8$ are $1, 2, 4, 8$. Since $n$ is a positive integer, $n + 1 \\ge 2$, which leaves:
$$n + 1 \\in \\{2, 4, 8\\} \\implies n \\in \\{1, 3, 7\\}$$

[TBD: Compute the sum of the valid values of $n$ and verify them in the original condition.]"""


# System prompt for Call B2 final polish when `current_draft` is already complete (NO_CHANGE allowed).
DRAFT_UPDATER_FINAL_OPTIONAL_SYSTEM = """\
You produce the final, polished contents of `response.txt` from the assistant's completed reasoning and current draft.

Keep your private `<think>` block brief (under ~200 words): quickly verify whether `Current In-Progress response.txt` is already complete, accurate, properly formatted, and strictly consistent with the completed reasoning, without rehearsing the full draft inside `<think>`.

Strict Output Rules (everything after `</think>`):
1. If `Current In-Progress response.txt` already has NO `[TBD]` placeholders, NO meta-scaffolding headers (`**Plan:**`, `**Execution:**`, `**Drafting Notes:**`), clearly states the final answer (using `\\boxed{...}` for math answers where appropriate), and needs no corrections or additions from the completed reasoning, output exact token `NO_CHANGE`.
2. Otherwise, synthesize the complete, accurate, self-contained final solution strictly consistent with the assistant's completed reasoning and all prompt requirements.
3. Remove ALL `[TBD]` / `[In progress]` placeholders, any leftover planning headers, and any abandoned dead ends.
4. Keep `response.txt` clean and user-facing: NEVER include internal monologue or backtracking ("Wait,", "Hmm,", "Correction:", "That didn't work").
5. Output ONLY the raw final contents of `response.txt` (or `NO_CHANGE`) — no `<draft>` tags, no `<file_sync>` tags, no preamble."""


# System prompt for Call B2 final polish when `current_draft` is empty, incomplete, or scaffolded (NO_CHANGE forbidden).
DRAFT_UPDATER_FINAL_REQUIRED_SYSTEM = """\
You produce the final, polished contents of `response.txt` from the assistant's completed reasoning and current draft.

Keep your private `<think>` block brief (under ~200 words): verify the final answer and key steps against the completed reasoning without rehearsing the full draft inside `<think>`.

Strict Output Rules (everything after `</think>`):
1. You MUST output the complete final `response.txt` — do NOT output `NO_CHANGE` because the current draft is empty, incomplete, or still contains scaffolding.
2. Synthesize the complete, accurate, self-contained final solution strictly consistent with the assistant's completed reasoning and all prompt requirements (including `\\boxed{...}` for math answers where appropriate).
3. Resolve and remove ALL `[TBD]` / `[In progress]` placeholders, any leftover planning headers (`**Plan:**`, `**Execution:**`), and any abandoned dead ends.
4. Keep `response.txt` clean and user-facing: NEVER include internal monologue or backtracking ("Wait,", "Hmm,", "Correction:", "That didn't work").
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


def build_breakpoint_selector_prompt(
    tokenizer: AutoTokenizer,
    current_draft: str,
    marked_reasoning: str,
    candidate_labels: list[str],
    allow_end: bool,
    step: int,
) -> str:
    """Build the Call-B1 prompt for choosing a clean reasoning cut point."""
    draft_display = current_draft if current_draft.strip() else "(empty — no draft written yet)"
    options = list(candidate_labels) + (["END"] if allow_end else [])
    options_str = ", ".join(options)
    user_msg = (
        f"## Current `response.txt` (before step {step})\n{draft_display}\n\n"
        f"## Candidate Reasoning Excerpt (step {step})\n{marked_reasoning}\n\n"
        f"Allowed outputs: {options_str}\n"
        "Choose the single best cut point and output ONLY its label."
    )
    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": BREAKPOINT_SELECTOR_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=False,
    )


def build_intermediate_updater_prompt(
    tokenizer: AutoTokenizer,
    question: str,
    current_draft: str,
    new_thoughts: str,
    draft_version: int,
    step: int,
) -> str:
    """Build the Call-B2 prompt (thinking enabled) for updating `response.txt` at a pause."""
    draft_display = current_draft if current_draft.strip() else "(empty — no draft written yet)"
    if draft_version == 0:
        stage_hint = (
            "This is the first draft (v1): write a concise, user-facing partial solution capturing ONLY "
            "the setup and steps already established in New Reasoning, with brief `[TBD: ...]` "
            "placeholders for unfinished parts. Do NOT use a `**Plan:**` header and do NOT solve ahead."
        )
    else:
        stage_hint = (
            "Update `response.txt` strictly with settled steps, results, or corrections explicitly "
            "worked out in New Reasoning. Keep unfinished parts as `[TBD: ...]` and do NOT solve ahead. "
            "Output `NO_CHANGE` if nothing in `response.txt` needs updating."
        )

    user_msg = (
        f"## Original Prompt\n{question}\n\n"
        f"## Current `response.txt` (version {draft_version})\n{draft_display}\n\n"
        f"## New Reasoning Since Last Update (step {step})\n{new_thoughts}\n\n"
        f"{stage_hint}\n"
        "After `</think>`, output ONLY the raw updated `response.txt` (or `NO_CHANGE`)."
    )
    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": DRAFT_UPDATER_INTERMEDIATE_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=True,
    )


def build_final_updater_prompt(
    tokenizer: AutoTokenizer,
    question: str,
    current_draft: str,
    all_thoughts: str,
    allow_no_change: bool,
) -> str:
    """Build the Call-B2 prompt (thinking enabled) for finalizing `response.txt`."""
    draft_display = current_draft if current_draft.strip() else "(empty)"
    system_prompt = (
        DRAFT_UPDATER_FINAL_OPTIONAL_SYSTEM
        if allow_no_change
        else DRAFT_UPDATER_FINAL_REQUIRED_SYSTEM
    )
    tail_instruction = (
        "After `</think>`, output ONLY the final, clean, complete contents of `response.txt` — or "
        "exact token `NO_CHANGE` if `Current In-Progress response.txt` is already final and needs no changes."
        if allow_no_change
        else "After `</think>`, output ONLY the final, clean, complete contents of `response.txt` with "
        "all `[TBD]` placeholders and scaffolding removed and all prompt requirements satisfied."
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
        enable_thinking=True,
    )
