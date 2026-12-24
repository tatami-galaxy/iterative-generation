#!/usr/bin/env python3
"""Pilot Markovian short-CoT + open-ended Teacher Drafter (`without_x` and/or `with_x`).

High-level workflow (see `main()`):
1. Load a multi-domain pilot sample (DeepMath + Tulu-IF via `load_pilot_samples`).
2. Resolve default sampling hyperparameters directly from each model's `generation_config.json`
   (unless overridden via CLI flags) and save reproducible `config.json`.
3. For each prompt, run a Markovian multi-turn rollout (no prior CoTs kept in context):
   - Reasoner sees `(x, D_t)` only (`x` directly on turn 1; neutral domain-agnostic handoff
     when `D_t` is non-empty) and generates a bounded CoT lookahead inside `<think>`.
   - If the reasoner hasn't finished within `win_max` tokens on an intermediate turn, a
     domain-agnostic breakpoint selector picks a clean `[CUT_k]` boundary inside `[win_min, win_max]`.
   - Teacher Drafter (`Qwen/Qwen3.8-27B`, open-ended drafts with no `[TBD]` rules and no
     math-specific instructions) runs on the configured `--arms` (`without_x` and/or `with_x`)
     for the exact same `(D_t, c_t, is_final)`.
   - State advances to `D_{t+1}` using `--drive-arm` (default: `without_x`) unless `NO_CHANGE`.
4. Save `traces.jsonl`, `summary.json`, and a readable Markdown report `pilot_report.md`.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import time
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer, GenerationConfig

from utils.prompts import build_chat_prompt
from utils.trace_utils import (
    build_cut_candidates,
    check_math_match_verify,
    clean_draft_output,
    draft_is_incomplete,
    load_pilot_samples,
    snap_to_boundary,
    trim_trailing_fragment,
)


VALID_ARMS = ("without_x", "with_x")

# Domain-agnostic continuation wrapper when the reasoner resumes from a non-empty draft `D_t`.
REASONER_CONTINUE_TEMPLATE = (
    "Continue working on the request below using the current in-progress draft. "
    "Verify, revise, or build on it as needed to produce the complete final response.\n\n"
    "## Request\n{question}\n\n"
    "## Current Draft\n{current_draft}"
)


# Domain-agnostic breakpoint selector for picking a clean cut boundary inside `[win_min, win_max]`.
DOMAIN_AGNOSTIC_BREAKPOINT_SYSTEM = """\
You choose where to pause an assistant's chain-of-thought so a working draft can be updated at a clean reasoning boundary.

The reasoning excerpt contains numbered candidate cut points like `[CUT_1]`, `[CUT_2]`, etc.

Selection Rules:
1. Pick a cut point immediately AFTER a coherent idea, sub-step, check, or section plan completes.
2. Avoid cutting in the middle of a multi-line calculation, half-finished paragraph, or incomplete list.
3. If the reasoning begins rehearsing or formatting a finished final answer, pick the cut point RIGHT BEFORE that rehearsal starts.
4. If `END` is listed as an allowed option and the reasoning cleanly concludes without needing an intermediate pause first, you may output `END`.
5. Output ONLY the chosen label (for example `CUT_2` or `END`), with no explanation or extra text."""


# Shared strict rules for the open-ended, domain-agnostic Teacher Drafter (no `[TBD]`, no solve-ahead).
_DRAFTER_INTERMEDIATE_RULES = """\
1. Include ONLY content, setups, partial progress, revisions, rough notes, open questions, or rejected approaches that ALREADY explicitly appear in "Current Draft" or "New Reasoning".
2. NEVER infer, compute, check/critique independently, fill in, or anticipate anything not already worked out in "Current Draft" or "New Reasoning". NEVER silently fix an error or flag an inconsistency unless "New Reasoning" itself explicitly caught or noted it.
3. Do NOT use `[TBD]` or `[TODO]` placeholder tags. An incomplete draft may naturally contain partial sections, rough working notes, open questions, or noted dead ends.
4. Keep the draft concise and well-organized: synthesize and update cleanly rather than dumping raw stream-of-consciousness monologue verbatim. If "New Reasoning" explicitly revises or overturns an earlier part of "Current Draft", cleanly replace it.
5. Output exact token `NO_CHANGE` if "New Reasoning" adds nothing substantive beyond "Current Draft" (e.g., pure hesitation or repetition).
6. Output ONLY the raw contents of the updated draft (or `NO_CHANGE`) — no wrapper tags, no preamble, and no meta-commentary."""


_DRAFTER_FINAL_RULES = """\
1. Produce the final response strictly grounded in what is ALREADY explicitly written in "Current Draft" and "New Reasoning".
2. Remove intermediate rough notes, open questions, and abandoned dead ends ONLY when "Current Draft" or "New Reasoning" actually contains the settled final text/answer to replace them.
3. NEVER solve ahead, invent missing items/examples/sections, or expand a high-level plan or outline into newly authored prose that was not actually drafted in "Current Draft" or "New Reasoning". If the reasoning only outlined a plan without writing the actual response content, output only the plan/points actually present — do NOT write the missing response yourself.
4. NEVER silently fix errors or add derivations/conclusions not explicitly present in "Current Draft" or "New Reasoning".
5. Output exact token `NO_CHANGE` only if "Current Draft" is already clean, complete, and needs no changes from "New Reasoning".
6. Output ONLY the raw final draft (or `NO_CHANGE`) — no wrapper tags, no preamble, and no meta-commentary."""


def build_drafter_system_prompt(is_final: bool, enable_thinking: bool) -> str:
    """Assemble the Teacher Drafter system prompt, omitting `<think>` guidance when thinking is disabled."""
    if is_final:
        header = (
            "You produce the final contents of `response.txt` from the previous working draft and "
            "the concluding reasoning excerpt. You are NOT a solver and NOT a co-author."
        )
        rules = _DRAFTER_FINAL_RULES
        think_block = (
            "\n\nHow to use your `<think>` block:\n"
            "- Keep your private `<think>` brief (under ~200 words). Check only what was already explicitly written in "
            '"Current Draft" and "New Reasoning".\n'
            "- NEVER solve ahead, expand bare outlines into new prose, or verify/fix errors on your own."
        )
    else:
        header = (
            "You are strictly a faithful drafter maintaining an in-progress working draft (`response.txt`) "
            "from the previous draft and a short new reasoning excerpt. You are NOT a solver."
        )
        rules = _DRAFTER_INTERMEDIATE_RULES
        think_block = (
            "\n\nHow to use your `<think>` block:\n"
            "- Keep your private `<think>` brief (under ~200 words). Note only what new information, revisions, "
            'rough notes, or open questions explicitly appear in "New Reasoning", and what to update in "Current Draft".\n'
            "- NEVER solve ahead, work out remaining steps, or independently check/resolve mistakes that "
            '"New Reasoning" did not itself resolve.'
        )

    if enable_thinking:
        return f"{header}{think_block}\n\nStrict Output Rules (everything after `</think>`):\n{rules}"
    return f"{header}\n\nStrict Output Rules:\n{rules}"


@dataclass
class PilotConfig:
    """Reproducible settings for the open-ended Teacher Drafter pilot."""

    reasoner_base_url: str = "http://127.0.0.1:8012/v1"
    reasoner_model: str = "openbmb/MiniCPM5-2B-SFT"
    drafter_base_url: str = "http://127.0.0.1:8011/v1"
    drafter_model: str = "Qwen/Qwen3.8-27B"
    api_key: str = "EMPTY"
    deepmath_n: int = 10
    tulu_n: int = 10
    diff_min: float = 3.5
    diff_max: float = 5.5
    max_steps: int = 5
    first_pause_min: int = 150
    first_pause_max: int = 300
    later_pause_min: int = 200
    later_pause_max: int = 450
    lookahead_buffer: int = 250
    final_think_budget: int = 2048
    drafter_think_budget: int = 512
    drafter_max_tokens: int = 2048
    drafter_enable_thinking: bool = False
    arms: list[str] = field(default_factory=lambda: ["without_x"])
    drive_arm: str = "without_x"
    # None -> resolve from each model's `generation_config.json` without modifying defaults.
    reasoner_temp: float | None = None
    reasoner_top_p: float | None = None
    reasoner_top_k: int | None = None
    drafter_temp: float | None = None
    drafter_top_p: float | None = None
    drafter_top_k: int | None = None
    workers: int = 8
    seed: int = 42
    out_dir: str = "/data/ujan/iterative-generation/outputs/drafter_pilot_v2/minicpm5_2b_sft"


@dataclass
class DrafterCallResult:
    """Single Teacher Drafter output for one arm (`without_x` or `with_x`)."""

    arm: str
    raw_output: str
    is_no_change: bool
    effective_draft: str
    words: int
    has_tbd: bool
    think: str = ""
    think_tokens: int = 0
    think_capped: bool = False
    truncated: bool = False


@dataclass
class TurnRecord:
    """One Markovian turn `(D_t, c_t)` and its Teacher Drafter output(s)."""

    step: int
    is_final: bool
    input_draft: str
    input_draft_words: int
    cot_text: str
    cot_tokens: int
    cot_words: int
    finish_reason: str | None
    stop_reason: str | None
    cut_label: str
    without_x: DrafterCallResult | None
    with_x: DrafterCallResult | None
    chosen_arm: str
    next_draft_words: int


@dataclass
class PilotTrace:
    """Complete Markovian rollout record for one prompt."""

    sample_id: str
    source: str
    question: str
    metadata: dict[str, Any]
    arms: list[str]
    drive_arm: str
    turns: list[TurnRecord] = field(default_factory=list)
    finished_naturally: bool = False
    final_draft_driven: str = ""
    final_draft_without_x_last: str = ""
    final_draft_with_x_last: str = ""
    math_pass_driven: bool | None = None
    math_pass_without_x_last: bool | None = None
    math_pass_with_x_last: bool | None = None
    elapsed_sec: float = 0.0


def parse_args() -> PilotConfig:
    """Parse CLI arguments and resolve default sampling params from each model's `generation_config.json`."""
    parser = argparse.ArgumentParser(description="Run Markovian open-ended Teacher Drafter pilot.")
    parser.add_argument("--reasoner-base-url", default="http://127.0.0.1:8012/v1")
    parser.add_argument("--reasoner-model", default="openbmb/MiniCPM5-2B-SFT")
    parser.add_argument("--drafter-base-url", default="http://127.0.0.1:8011/v1")
    parser.add_argument("--drafter-model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--deepmath-n", type=int, default=10)
    parser.add_argument("--tulu-n", type=int, default=10)
    parser.add_argument("--diff-min", type=float, default=3.5)
    parser.add_argument("--diff-max", type=float, default=5.5)
    parser.add_argument("--max-steps", type=int, default=5)
    parser.add_argument("--first-pause-min", type=int, default=150)
    parser.add_argument("--first-pause-max", type=int, default=300)
    parser.add_argument("--later-pause-min", type=int, default=200)
    parser.add_argument("--later-pause-max", type=int, default=450)
    parser.add_argument("--lookahead-buffer", type=int, default=250)
    parser.add_argument("--final-think-budget", type=int, default=2048)
    parser.add_argument("--drafter-think-budget", type=int, default=512)
    parser.add_argument("--drafter-max-tokens", type=int, default=2048)
    parser.add_argument(
        "--drafter-enable-thinking",
        action=argparse.BooleanOptionalAction,
        default=False,
    )
    parser.add_argument(
        "--arms",
        nargs="+",
        choices=VALID_ARMS,
        default=["without_x"],
        help="Drafter arms to evaluate at each turn (default: without_x).",
    )
    parser.add_argument("--drive-arm", choices=VALID_ARMS, default="without_x")
    parser.add_argument("--reasoner-temp", type=float, default=None)
    parser.add_argument("--reasoner-top-p", type=float, default=None)
    parser.add_argument("--reasoner-top-k", type=int, default=None)
    parser.add_argument("--drafter-temp", type=float, default=None)
    parser.add_argument("--drafter-top-p", type=float, default=None)
    parser.add_argument("--drafter-top-k", type=int, default=None)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-dir", default="/data/ujan/iterative-generation/outputs/drafter_pilot_v2/minicpm5_2b_sft")
    cfg = PilotConfig(**vars(parser.parse_args()))
    # Preserve order while deduplicating `--arms` and verify `--drive-arm` is included.
    cfg.arms = list(dict.fromkeys(cfg.arms))
    if cfg.drive_arm not in cfg.arms:
        parser.error(f"--drive-arm ({cfg.drive_arm}) must be listed in --arms ({cfg.arms}).")
    _resolve_generation_defaults(cfg)
    return cfg


def _load_generation_config(model_name: str) -> GenerationConfig | None:
    """Load `generation_config.json` if present on disk/Hub, else return None."""
    try:
        return GenerationConfig.from_pretrained(model_name)
    except Exception:
        return None


def _resolve_generation_defaults(cfg: PilotConfig) -> None:
    """Populate unset sampling fields directly from each model's `generation_config.json`."""
    r_gc = _load_generation_config(cfg.reasoner_model)
    if cfg.reasoner_temp is None:
        cfg.reasoner_temp = float(r_gc.temperature) if (r_gc and r_gc.temperature is not None) else 1.0
    if cfg.reasoner_top_p is None:
        cfg.reasoner_top_p = float(r_gc.top_p) if (r_gc and r_gc.top_p is not None) else 0.95
    if cfg.reasoner_top_k is None and r_gc and r_gc.top_k is not None and r_gc.top_k > 0:
        cfg.reasoner_top_k = int(r_gc.top_k)

    d_gc = _load_generation_config(cfg.drafter_model)
    if cfg.drafter_temp is None:
        cfg.drafter_temp = float(d_gc.temperature) if (d_gc and d_gc.temperature is not None) else 1.0
    if cfg.drafter_top_p is None:
        cfg.drafter_top_p = float(d_gc.top_p) if (d_gc and d_gc.top_p is not None) else 0.95
    if cfg.drafter_top_k is None and d_gc and d_gc.top_k is not None and d_gc.top_k > 0:
        cfg.drafter_top_k = int(d_gc.top_k)


def get_stop_reason(choice: Any) -> str | None:
    """Extract vLLM's matched stop string from an OpenAI completion choice."""
    reason = getattr(choice, "stop_reason", None)
    if reason is None and hasattr(choice, "model_extra") and choice.model_extra:
        reason = choice.model_extra.get("stop_reason")
    return reason


def build_reasoner_prompt(
    tokenizer: AutoTokenizer,
    question: str,
    current_draft: str,
) -> str:
    """Render a Markovian `(x, D_t)` prompt ending in `<think>\\n` (no prior CoT history)."""
    if current_draft.strip():
        user_msg = REASONER_CONTINUE_TEMPLATE.format(question=question, current_draft=current_draft)
    else:
        user_msg = question
    return build_chat_prompt(
        tokenizer,
        [{"role": "user", "content": user_msg}],
        enable_thinking=True,
    )


def build_drafter_prompt(
    tokenizer: AutoTokenizer,
    question: str | None,
    current_draft: str,
    new_cot: str,
    is_final: bool,
    enable_thinking: bool,
) -> str:
    """Build the Teacher Drafter prompt, either including `x` (`question != None`) or hiding `x`."""
    draft_display = current_draft.strip() if current_draft.strip() else "(empty — no draft written yet)"
    system_prompt = build_drafter_system_prompt(is_final=is_final, enable_thinking=enable_thinking)

    parts: list[str] = []
    if question is not None:
        parts.append(f"## Original Request\n{question}")
    parts.append(f"## Current Draft\n{draft_display}")
    parts.append(f"## New Reasoning\n{new_cot}")

    if is_final:
        parts.append(
            "The reasoning has concluded. Produce the final `response.txt` grounded strictly in "
            "Current Draft and New Reasoning — do NOT invent missing response text or expand a bare outline "
            "(or output `NO_CHANGE` if Current Draft is already final)."
        )
    else:
        parts.append(
            "Update the working draft strictly from Current Draft and New Reasoning without solving ahead, "
            "independently checking/fixing errors, or using `[TBD]` tags (or output `NO_CHANGE` if nothing substantive changed)."
        )

    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n\n".join(parts)},
        ],
        enable_thinking=enable_thinking,
    )


def generate_reasoner_cot(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: PilotConfig,
    question: str,
    current_draft: str,
    budget: int,
    seed: int,
) -> tuple[str, str | None, str | None]:
    """Generate one bounded `<think>` chunk from `(x, D_t)` using the reasoner's default sampling."""
    prompt = build_reasoner_prompt(tokenizer, question, current_draft)
    extra_body: dict[str, Any] = {}
    if cfg.reasoner_top_k is not None:
        extra_body["top_k"] = cfg.reasoner_top_k

    resp = client.completions.create(
        model=cfg.reasoner_model,
        prompt=prompt,
        max_tokens=budget,
        temperature=cfg.reasoner_temp,
        top_p=cfg.reasoner_top_p,
        seed=seed,
        stop=["</think>", "<|im_end|>"],
        extra_body=extra_body or None,
    )
    choice = resp.choices[0]
    return choice.text or "", choice.finish_reason, get_stop_reason(choice)


def select_clean_cut(
    drafter_client: OpenAI,
    drafter_tokenizer: AutoTokenizer,
    reasoner_tokenizer: AutoTokenizer,
    cfg: PilotConfig,
    current_draft: str,
    raw_cot: str,
    win_min: int,
    win_max: int,
    allow_end: bool,
    step: int,
) -> tuple[str, str, bool]:
    """Select a clean sentence/paragraph boundary inside `[win_min, win_max]` using the teacher model."""
    marked_text, candidates = build_cut_candidates(raw_cot, reasoner_tokenizer, win_min, win_max)
    if not candidates:
        if allow_end:
            return trim_trailing_fragment(raw_cot), "END", True
        return snap_to_boundary(raw_cot), "fallback_snap", False

    if len(candidates) == 1 and not allow_end:
        label, pos, _ = candidates[0]
        return raw_cot[:pos].rstrip(), label, False

    cand_map = {label: pos for label, pos, _ in candidates}
    options = [c[0] for c in candidates] + (["END"] if allow_end else [])
    draft_display = current_draft.strip() if current_draft.strip() else "(empty — no draft written yet)"
    user_msg = (
        f"## Current Draft (before step {step})\n{draft_display}\n\n"
        f"## Candidate Reasoning Excerpt (step {step})\n{marked_text}\n\n"
        f"Allowed outputs: {', '.join(options)}\n"
        "Choose the single best cut point and output ONLY its label."
    )
    prompt = build_chat_prompt(
        drafter_tokenizer,
        [
            {"role": "system", "content": DOMAIN_AGNOSTIC_BREAKPOINT_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=False,
    )
    # Deterministic single-label selection (`CUT_k` or `END`).
    resp = drafter_client.completions.create(
        model=cfg.drafter_model,
        prompt=prompt,
        max_tokens=16,
        temperature=0.0,
        stop=["<|im_end|>"],
    )
    raw_choice = (resp.choices[0].text or "").strip()
    match = re.search(r"\b(CUT_\d+|END)\b", raw_choice)
    picked = match.group(1) if match else ""

    if picked == "END" and allow_end:
        return trim_trailing_fragment(raw_cot), "END", True
    if picked in cand_map:
        return raw_cot[: cand_map[picked]].rstrip(), picked, False

    fb_label, fb_pos, _ = candidates[len(candidates) // 2]
    return raw_cot[:fb_pos].rstrip(), f"{fb_label}(fallback)", False


def call_teacher_drafter(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: PilotConfig,
    arm: str,
    question: str | None,
    current_draft: str,
    new_cot: str,
    is_final: bool,
    seed: int,
) -> DrafterCallResult:
    """Invoke the Teacher Drafter on `(current_draft, new_cot)` (with or without `question`)."""
    prompt = build_drafter_prompt(
        tokenizer=tokenizer,
        question=question,
        current_draft=current_draft,
        new_cot=new_cot,
        is_final=is_final,
        enable_thinking=cfg.drafter_enable_thinking,
    )
    extra_body: dict[str, Any] = {}
    if cfg.drafter_top_k is not None:
        extra_body["top_k"] = cfg.drafter_top_k

    think_text = ""
    think_toks = 0
    think_capped = False
    draft_prompt = prompt

    # Phase 1 (only when thinking is enabled): bound private `<think>` so contradictions don't spiral.
    if cfg.drafter_enable_thinking:
        r_think = client.completions.create(
            model=cfg.drafter_model,
            prompt=prompt,
            max_tokens=cfg.drafter_think_budget,
            temperature=cfg.drafter_temp,
            top_p=cfg.drafter_top_p,
            seed=seed,
            stop=["</think>", "<|im_end|>"],
            extra_body=extra_body or None,
        )
        c_think = r_think.choices[0]
        think_raw = c_think.text or ""
        think_stop = get_stop_reason(c_think)
        think_capped = c_think.finish_reason == "length"

        if not think_capped and think_stop != "</think>":
            think_text = think_raw.strip()
            think_toks = len(tokenizer.encode(think_text, add_special_tokens=False)) if think_text else 0
            return DrafterCallResult(
                arm=arm,
                raw_output="",
                is_no_change=False,
                effective_draft=current_draft,
                words=len(current_draft.split()),
                has_tbd=draft_is_incomplete(current_draft),
                think=think_text,
                think_tokens=think_toks,
                think_capped=False,
                truncated=True,
            )

        if think_capped:
            think_text = snap_to_boundary(think_raw)
            close_suffix = "\nDone checking. I will now output the updated draft.\n</think>\n\n"
        else:
            think_text = think_raw.rstrip()
            close_suffix = "\n</think>\n\n"
        think_toks = len(tokenizer.encode(think_text, add_special_tokens=False)) if think_text else 0
        draft_prompt = prompt + think_text + close_suffix

    # Phase 2 (or direct pass when thinking is disabled): generate the raw updated draft (or `NO_CHANGE`).
    r_draft = client.completions.create(
        model=cfg.drafter_model,
        prompt=draft_prompt,
        max_tokens=cfg.drafter_max_tokens,
        temperature=cfg.drafter_temp,
        top_p=cfg.drafter_top_p,
        seed=seed + 1,
        stop=["<|im_end|>"],
        extra_body=extra_body or None,
    )
    c_draft = r_draft.choices[0]
    raw_text = c_draft.text or ""
    if "</think>" in raw_text:
        _, _, raw_text = raw_text.rpartition("</think>")
    cleaned = clean_draft_output(raw_text)
    truncated = c_draft.finish_reason == "length"

    is_no_change = cleaned.strip().upper() == "NO_CHANGE" or not cleaned.strip()
    effective = current_draft if is_no_change else cleaned
    return DrafterCallResult(
        arm=arm,
        raw_output=cleaned,
        is_no_change=is_no_change,
        effective_draft=effective,
        words=len(effective.split()),
        has_tbd=draft_is_incomplete(effective),
        think=think_text,
        think_tokens=think_toks,
        think_capped=think_capped,
        truncated=truncated,
    )


def run_single_sample(
    sample: dict[str, Any],
    sample_idx: int,
    reasoner_client: OpenAI,
    drafter_client: OpenAI,
    reasoner_tokenizer: AutoTokenizer,
    drafter_tokenizer: AutoTokenizer,
    cfg: PilotConfig,
) -> PilotTrace:
    """Execute one multi-turn Markovian rollout over the configured drafter arm(s)."""
    t0 = time.time()
    question = sample["question"]
    current_draft = ""
    turns: list[TurnRecord] = []
    finished_naturally = False

    for step in range(1, cfg.max_steps + 1):
        is_last_step = step == cfg.max_steps
        win_min = cfg.first_pause_min if step == 1 else cfg.later_pause_min
        win_max = cfg.first_pause_max if step == 1 else cfg.later_pause_max
        gen_budget = cfg.final_think_budget if is_last_step else (win_max + cfg.lookahead_buffer)

        turn_seed = cfg.seed + sample_idx * 1000 + step * 10

        # 1. Generate bounded CoT chunk from Markovian state `(x, D_t)`.
        raw_cot, finish_reason, stop_reason = generate_reasoner_cot(
            client=reasoner_client,
            tokenizer=reasoner_tokenizer,
            cfg=cfg,
            question=question,
            current_draft=current_draft,
            budget=gen_budget,
            seed=turn_seed,
        )

        # 2. Resolve clean cut boundary and whether the reasoner concluded.
        natural_stop = stop_reason in ("</think>", "<|im_end|>") or finish_reason == "stop"
        if natural_stop:
            trimmed = trim_trailing_fragment(raw_cot)
            toks = len(reasoner_tokenizer.encode(trimmed, add_special_tokens=False)) if trimmed else 0
            if is_last_step or toks <= win_max:
                kept_cot, cut_label, step_is_final = trimmed, "natural_end", True
            else:
                kept_cot, cut_label, step_is_final = select_clean_cut(
                    drafter_client=drafter_client,
                    drafter_tokenizer=drafter_tokenizer,
                    reasoner_tokenizer=reasoner_tokenizer,
                    cfg=cfg,
                    current_draft=current_draft,
                    raw_cot=trimmed,
                    win_min=win_min,
                    win_max=win_max,
                    allow_end=bool(current_draft.strip()),
                    step=step,
                )
        elif is_last_step:
            kept_cot, cut_label, step_is_final = snap_to_boundary(raw_cot), "max_budget_snap", False
        else:
            kept_cot, cut_label, step_is_final = select_clean_cut(
                drafter_client=drafter_client,
                drafter_tokenizer=drafter_tokenizer,
                reasoner_tokenizer=reasoner_tokenizer,
                cfg=cfg,
                current_draft=current_draft,
                raw_cot=raw_cot,
                win_min=win_min,
                win_max=win_max,
                allow_end=False,
                step=step,
            )

        kept_cot = kept_cot.strip()
        cot_toks = len(reasoner_tokenizer.encode(kept_cot, add_special_tokens=False)) if kept_cot else 0

        # 3. Call the Teacher Drafter on each requested arm for this exact `(current_draft, kept_cot, step_is_final)`.
        res_without_x: DrafterCallResult | None = None
        res_with_x: DrafterCallResult | None = None
        if "without_x" in cfg.arms:
            res_without_x = call_teacher_drafter(
                client=drafter_client,
                tokenizer=drafter_tokenizer,
                cfg=cfg,
                arm="without_x",
                question=None,
                current_draft=current_draft,
                new_cot=kept_cot,
                is_final=step_is_final,
                seed=turn_seed + 100,
            )
        if "with_x" in cfg.arms:
            res_with_x = call_teacher_drafter(
                client=drafter_client,
                tokenizer=drafter_tokenizer,
                cfg=cfg,
                arm="with_x",
                question=question,
                current_draft=current_draft,
                new_cot=kept_cot,
                is_final=step_is_final,
                seed=turn_seed + 200,
            )

        # 4. Advance the Markovian state `D_t -> D_{t+1}` using the configured drive arm.
        chosen = res_without_x if cfg.drive_arm == "without_x" else res_with_x
        assert chosen is not None
        next_draft = chosen.effective_draft

        turns.append(
            TurnRecord(
                step=step,
                is_final=step_is_final,
                input_draft=current_draft,
                input_draft_words=len(current_draft.split()),
                cot_text=kept_cot,
                cot_tokens=cot_toks,
                cot_words=len(kept_cot.split()),
                finish_reason=finish_reason,
                stop_reason=stop_reason,
                cut_label=cut_label,
                without_x=res_without_x,
                with_x=res_with_x,
                chosen_arm=cfg.drive_arm,
                next_draft_words=len(next_draft.split()),
            )
        )
        current_draft = next_draft
        if step_is_final:
            finished_naturally = True
            break

    last = turns[-1] if turns else None
    return PilotTrace(
        sample_id=sample["sample_id"],
        source=sample["source"],
        question=question,
        metadata=sample["metadata"],
        arms=list(cfg.arms),
        drive_arm=cfg.drive_arm,
        turns=turns,
        finished_naturally=finished_naturally,
        final_draft_driven=current_draft,
        final_draft_without_x_last=(last.without_x.effective_draft if (last and last.without_x) else ""),
        final_draft_with_x_last=(last.with_x.effective_draft if (last and last.with_x) else ""),
        elapsed_sec=round(time.time() - t0, 1),
    )


def score_math_on_main_thread(traces: list[PilotTrace]) -> None:
    """Run `math_verify` on DeepMath traces (must execute on the main thread)."""
    for tr in traces:
        if tr.source != "deepmath":
            continue
        gt = tr.metadata.get("final_answer", "")
        if not gt:
            continue
        tr.math_pass_driven = check_math_match_verify(tr.final_draft_driven, gt) if tr.final_draft_driven else False
        if "without_x" in tr.arms:
            tr.math_pass_without_x_last = (
                check_math_match_verify(tr.final_draft_without_x_last, gt) if tr.final_draft_without_x_last else False
            )
        if "with_x" in tr.arms:
            tr.math_pass_with_x_last = (
                check_math_match_verify(tr.final_draft_with_x_last, gt) if tr.final_draft_with_x_last else False
            )


def build_summary(traces: list[PilotTrace], cfg: PilotConfig, wall_sec: float) -> dict[str, Any]:
    """Compute concise pilot diagnostics across turns and active arms."""
    all_turns = [t for tr in traces for t in tr.turns]
    n_turns = max(1, len(all_turns))

    def arm_stats(arm: str) -> dict[str, Any]:
        calls = [getattr(t, arm) for t in all_turns if getattr(t, arm) is not None]
        interm = [getattr(t, arm) for t in all_turns if not t.is_final and getattr(t, arm) is not None]
        final = [getattr(t, arm) for t in all_turns if t.is_final and getattr(t, arm) is not None]
        nc = max(1, len(calls))
        return {
            "n_turns": len(calls),
            "no_change_rate": round(sum(c.is_no_change for c in calls) / nc, 3),
            "tbd_leak_rate": round(sum(c.has_tbd for c in calls) / nc, 3),
            "truncated_rate": round(sum(c.truncated for c in calls) / nc, 3),
            "think_capped_rate": round(sum(c.think_capped for c in calls) / nc, 3),
            "mean_draft_words_all": round(sum(c.words for c in calls) / nc, 1),
            "mean_draft_words_interm": round(sum(c.words for c in interm) / max(1, len(interm)), 1),
            "mean_draft_words_final": round(sum(c.words for c in final) / max(1, len(final)), 1),
            "mean_drafter_think_tokens": round(sum(c.think_tokens for c in calls) / nc, 1),
        }

    dm = [tr for tr in traces if tr.source == "deepmath"]
    summary: dict[str, Any] = {
        "reasoner_model": cfg.reasoner_model,
        "drafter_model": cfg.drafter_model,
        "drafter_enable_thinking": cfg.drafter_enable_thinking,
        "arms_run": list(cfg.arms),
        "drive_arm": cfg.drive_arm,
        "n_samples": len(traces),
        "n_turns_total": len(all_turns),
        "mean_turns_per_sample": round(len(all_turns) / max(1, len(traces)), 2),
        "finished_naturally_rate": round(sum(tr.finished_naturally for tr in traces) / max(1, len(traces)), 3),
        "mean_cot_tokens_per_turn": round(sum(t.cot_tokens for t in all_turns) / n_turns, 1),
        "mean_cot_words_per_turn": round(sum(t.cot_words for t in all_turns) / n_turns, 1),
        "deepmath_pass_driven": f"{sum(bool(tr.math_pass_driven) for tr in dm)}/{len(dm)}" if dm else "N/A",
        "arms": {arm: arm_stats(arm) for arm in cfg.arms},
        "wall_sec": round(wall_sec, 1),
    }
    if dm and "without_x" in cfg.arms:
        summary["deepmath_pass_without_x_last"] = f"{sum(bool(tr.math_pass_without_x_last) for tr in dm)}/{len(dm)}"
    if dm and "with_x" in cfg.arms:
        summary["deepmath_pass_with_x_last"] = f"{sum(bool(tr.math_pass_with_x_last) for tr in dm)}/{len(dm)}"
    return summary


def render_markdown_report(traces: list[PilotTrace], summary: dict[str, Any], cfg: PilotConfig) -> str:
    """Render a readable Markdown inspection report of all pilot turns for the active arm(s)."""
    arm_labels = {
        "without_x": "Drafter `without_x` (sees `D_t, c_t` only)",
        "with_x": "Drafter `with_x` (sees `x, D_t, c_t`)",
    }
    lines: list[str] = [
        f"# Open-Ended Teacher Drafter Pilot (`{cfg.reasoner_model}` → `{cfg.drafter_model}`)",
        "",
        f"- **Arms:** `{cfg.arms}` | **Drive arm:** `{cfg.drive_arm}` | **Drafter thinking:** `{cfg.drafter_enable_thinking}` | "
        f"**Reasoner sampling:** `T={cfg.reasoner_temp}, top_p={cfg.reasoner_top_p}, top_k={cfg.reasoner_top_k}` | "
        f"**Drafter sampling:** `T={cfg.drafter_temp}, top_p={cfg.drafter_top_p}, top_k={cfg.drafter_top_k}`",
        "",
        "## Aggregate Summary",
        "",
        "```json",
        json.dumps(summary, indent=2),
        "```",
        "",
        "## Per-Sample Overview",
        "",
        "| Sample ID | Source | Turns | Finished? | CoT tok/turn | Draft words (`drive_arm`) | Math (`driven`) | Time (s) |",
        "| :--- | :--- | ---: | :---: | :---: | :--- | :---: | ---: |",
    ]
    for tr in traces:
        cot_traj = ", ".join(str(t.cot_tokens) for t in tr.turns)
        w_traj = " → ".join(
            "NC" if getattr(t, tr.drive_arm).is_no_change else str(getattr(t, tr.drive_arm).words)
            for t in tr.turns
        )
        mp = "N/A" if tr.source != "deepmath" else ("PASS" if tr.math_pass_driven else "FAIL")
        lines.append(
            f"| `{tr.sample_id}` | `{tr.source}` | {len(tr.turns)} | "
            f"{'Yes' if tr.finished_naturally else 'No'} | {cot_traj} | {w_traj} | {mp} | {tr.elapsed_sec} |"
        )

    for tr in traces:
        lines.extend(
            [
                "",
                "---",
                "",
                f"## `{tr.sample_id}` (`{tr.source}`)",
                "",
                f"**Metadata:** `{json.dumps(tr.metadata, ensure_ascii=False)}`  ",
                f"**Finished naturally:** `{tr.finished_naturally}` | **Math (`driven`):** `{tr.math_pass_driven}`",
                "",
                "### Request (`x`)",
                "",
                tr.question,
                "",
            ]
        )
        for t in tr.turns:
            tag = "FINAL" if t.is_final else "INTERMEDIATE"
            lines.extend(
                [
                    f"### Turn {t.step} *({tag}, cut=`{t.cut_label}`, CoT={t.cot_tokens} tok / {t.cot_words}w, in_draft={t.input_draft_words}w)*",
                    "",
                    "#### Cut-off Reasoner CoT (`c_t`)",
                    "",
                    "```text",
                    t.cot_text,
                    "```",
                    "",
                ]
            )
            for arm in cfg.arms:
                res = getattr(t, arm)
                if res is None:
                    continue
                nc_str = " **[NO_CHANGE]**" if res.is_no_change else ""
                tbd_str = " **[TBD_LEAK]**" if res.has_tbd else ""
                cap_str = " [THINK_CAPPED]" if res.think_capped else ""
                driven_str = " *(DRIVING NEXT STATE)*" if (len(cfg.arms) > 1 and res.arm == t.chosen_arm) else ""
                think_meta = f", think={res.think_tokens}tok{cap_str}" if cfg.drafter_enable_thinking else ""
                lines.extend(
                    [
                        f"#### {arm_labels[arm]}{driven_str} — {res.words}w{think_meta}{nc_str}{tbd_str}",
                        "",
                        "> " + (res.raw_output or "(empty)").replace("\n", "\n> "),
                        "",
                    ]
                )
                if res.think:
                    lines.extend(
                        [
                            "<details>",
                            f"<summary>Drafter private &lt;think&gt; ({res.arm}, {res.think_tokens} tok)</summary>",
                            "",
                            "```text",
                            res.think,
                            "```",
                            "",
                            "</details>",
                            "",
                        ]
                    )

    return "\n".join(lines) + "\n"


def main() -> None:
    """Load multi-domain pilot samples, run Markovian drafting rollouts, and write reports."""
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "config.json").write_text(json.dumps(asdict(cfg), indent=2) + "\n", encoding="utf-8")

    # 1. Load tokenizers and OpenAI-compatible vLLM clients for Reasoner and Teacher Drafter.
    reasoner_tokenizer = AutoTokenizer.from_pretrained(cfg.reasoner_model)
    drafter_tokenizer = AutoTokenizer.from_pretrained(cfg.drafter_model)
    http_client = httpx.Client(timeout=httpx.Timeout(300.0, connect=30.0))
    reasoner_client = OpenAI(base_url=cfg.reasoner_base_url, api_key=cfg.api_key, http_client=http_client)
    drafter_client = OpenAI(base_url=cfg.drafter_base_url, api_key=cfg.api_key, http_client=http_client)

    # 2. Sample DeepMath + Tulu-IF prompts reproducibly.
    samples = load_pilot_samples(
        deepmath_n=cfg.deepmath_n,
        tulu_n=cfg.tulu_n,
        seed=cfg.seed,
        diff_min=cfg.diff_min,
        diff_max=cfg.diff_max,
    )
    print(
        f"Running drafter pilot: {len(samples)} samples (deepmath={cfg.deepmath_n}, tulu={cfg.tulu_n}), "
        f"reasoner={cfg.reasoner_model} (T={cfg.reasoner_temp}, top_p={cfg.reasoner_top_p}, top_k={cfg.reasoner_top_k}), "
        f"drafter={cfg.drafter_model} (thinking={cfg.drafter_enable_thinking}, T={cfg.drafter_temp}, top_p={cfg.drafter_top_p}, top_k={cfg.drafter_top_k}), "
        f"arms={cfg.arms}, drive_arm={cfg.drive_arm}",
        flush=True,
    )

    # 3. Execute multi-turn rollouts in parallel across prompts.
    t_start = time.time()
    traces_by_idx: dict[int, PilotTrace] = {}
    with ThreadPoolExecutor(max_workers=max(1, cfg.workers)) as pool:
        futs = {
            pool.submit(
                run_single_sample,
                sample,
                idx,
                reasoner_client,
                drafter_client,
                reasoner_tokenizer,
                drafter_tokenizer,
                cfg,
            ): (idx, sample["sample_id"])
            for idx, sample in enumerate(samples)
        }
        for fut in as_completed(futs):
            idx, sid = futs[fut]
            tr = fut.result()
            traces_by_idx[idx] = tr
            print(
                f"  [{len(traces_by_idx)}/{len(samples)}] {sid} ({tr.source}): "
                f"{len(tr.turns)} turns, finished={tr.finished_naturally}, {tr.elapsed_sec}s",
                flush=True,
            )

    traces = [traces_by_idx[i] for i in range(len(samples))]

    # 4. Score DeepMath final drafts on main thread, then save JSONL, summary JSON, and Markdown report.
    score_math_on_main_thread(traces)
    summary = build_summary(traces, cfg, time.time() - t_start)

    with (out_dir / "traces.jsonl").open("w", encoding="utf-8") as fout:
        for tr in traces:
            fout.write(json.dumps(asdict(tr), ensure_ascii=False) + "\n")

    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    report = render_markdown_report(traces, summary, cfg)
    (out_dir / "pilot_report.md").write_text(report, encoding="utf-8")

    print("\n=== DRAFTER PILOT SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved report to {out_dir / 'pilot_report.md'}")


if __name__ == "__main__":
    main()
