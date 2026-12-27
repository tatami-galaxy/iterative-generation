#!/usr/bin/env python3
"""Generate Stage-1 interleaved thinking + mutable-file drafting traces via local vLLM.

High-level loop (see `main()`):
1. Main Reasoner (Call A) generates a generous `<think>` lookahead chunk inside a single open
   `<think>` block (without closing `</think>` on intermediate pauses).
2. Breakpoint Selector (Call B1, thinking disabled) picks a clean sentence/paragraph milestone
   marker `[CUT_k]` inside the target token window so thinking never stops mid-sentence.
3. Draft Updater (Call B2, thinking enabled) sees ONLY the kept prefix up to `[CUT_k]`, audits
   settled reasoning in its private `<think>`, and updates `response.txt` as a clean partial
   user-facing solution without solving ahead.
4. Each update overwrites `response.txt` on disk and is spliced into Call A's `<think>` stream
   with a `<file_sync>` confirmation before Call A resumes.
5. Once Call A finishes thinking (or hits `max_steps`), Call B2 runs a final polish pass to
   resolve any remaining `[TBD]` sections, and the trace closes with `</think>\\n<done/>`.

Example:
    uv run python -m expts.sft_data.generate_interleaved \\
        --model Qwen/Qwen3.8-27B \\
        --deepmath-n 5 --tulu-n 0 \\
        --seed 123 \\
        --out-dir /data/ujan/iterative-generation/outputs/deepmath_v6
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import difflib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer, GenerationConfig

from utils.prompts import (
    REASONER_SYSTEM_PROMPT,
    REASONER_SYSTEM_PROMPT_CHANNEL,
    build_breakpoint_selector_prompt,
    build_chat_prompt,
    build_final_updater_prompt,
    build_intermediate_updater_prompt,
)
from utils.trace_utils import (
    DraftRecord,
    TraceResult,
    build_cut_candidates,
    check_math_match_verify,
    clean_draft_output,
    draft_is_incomplete,
    evaluate_sft_validity,
    has_meta_confusion,
    has_plan_scaffolding,
    has_scratchpad_leak,
    is_substantive_revision,
    load_pilot_samples,
    measure_meta_talk,
    render_markdown_report,
    snap_to_boundary,
    sync_response_file,
    trim_trailing_fragment,
)


@dataclass
class RolloutConfig:
    """All experimental settings for a trace generation run (saved to `out_dir/config.json`)."""

    base_url: str = "http://127.0.0.1:8000/v1"
    api_key: str = "EMPTY"
    model: str = "Qwen/Qwen3.8-27B"
    deepmath_n: int = 5
    tulu_n: int = 0
    diff_min: float = 3.5
    diff_max: float = 5.5
    max_steps: int = 5
    first_pause_min: int = 130
    first_pause_max: int = 260
    later_pause_min: int = 250
    later_pause_max: int = 550
    lookahead_buffer: int = 300
    final_think_budget: int = 8192
    drafter_think_budget: int = 768
    drafter_max_tokens: int = 8192
    # None -> resolve from `generation_config.json` (falling back to think-tag defaults).
    reasoner_temp: float | None = None
    updater_temp: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    reasoner_effort: str | None = None
    drafter_effort: str | None = None
    workers: int = 4
    save_files: bool = True
    md_limit: int = 50
    resume: bool = False
    seed: int = 123
    out_dir: str = "/data/ujan/iterative-generation/outputs/deepmath_v6"
    only_sample_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ModelFormat:
    """Model-specific reasoning/channel delimiters for `/v1/completions` rollouts."""

    name: str  # "think_tags" (Qwen-style) or "channel" (Muse-Glimmer-style)
    uses_think_tags: bool
    supports_reasoning_effort: bool
    reasoner_system_prompt: str
    think_prefix: str
    answer_prefix: str
    think_stop: tuple[str, ...]
    answer_stop: tuple[str, ...]
    close_think_token: str
    close_think_to_answer: str
    close_think_id: int | None
    think_stop_token_ids: tuple[int, ...]
    answer_stop_token_ids: tuple[int, ...]
    incomplete_ban_ids: tuple[int, ...]
    post_sync_tag_ban_ids: tuple[int, ...]


@dataclass
class DraftOutput:
    """Parsed output of a thinking-enabled Call-B2 draft update."""

    text: str
    think: str = ""
    think_tokens: int = 0
    think_capped: bool = False
    truncated: bool = False


@dataclass
class RolloutState:
    """Mutable trajectory state updated across steps of a single sample rollout."""

    base_prompt: str
    model_trace: str = "<think>\n"
    assistant_trace: str = "<think>\n"
    system_prompt: str = REASONER_SYSTEM_PROMPT
    current_draft: str = ""
    draft_version: int = 0
    new_thoughts: str = ""
    all_thoughts: list[str] = field(default_factory=list)
    drafts: list[DraftRecord] = field(default_factory=list)
    pause_budgets: list[int] = field(default_factory=list)
    segments: list[dict[str, Any]] = field(default_factory=list)
    initial_cot_tokens: int = 0
    total_cot_tokens: int = 0
    num_no_change: int = 0
    finished_thinking: bool = False
    hit_max_steps: bool = False
    any_draft_truncated: bool = False
    just_synced: bool = False
    just_synced_incomplete: bool = False
    started_at: float = field(default_factory=time.time)


def parse_args() -> RolloutConfig:
    """Parse CLI arguments into a reproducible `RolloutConfig`."""
    parser = argparse.ArgumentParser(description="Run Stage-1 interleaved rollout generation.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--deepmath-n", type=int, default=5)
    parser.add_argument("--tulu-n", type=int, default=0)
    parser.add_argument("--diff-min", type=float, default=3.5)
    parser.add_argument("--diff-max", type=float, default=5.5)
    parser.add_argument("--max-steps", type=int, default=5)
    parser.add_argument("--first-pause-min", type=int, default=130)
    parser.add_argument("--first-pause-max", type=int, default=260)
    parser.add_argument("--later-pause-min", type=int, default=250)
    parser.add_argument("--later-pause-max", type=int, default=550)
    parser.add_argument("--lookahead-buffer", type=int, default=300)
    parser.add_argument("--final-think-budget", type=int, default=8192)
    parser.add_argument("--drafter-think-budget", type=int, default=768)
    parser.add_argument("--drafter-max-tokens", type=int, default=8192)
    parser.add_argument("--reasoner-temp", type=float, default=None)
    parser.add_argument("--updater-temp", type=float, default=None)
    parser.add_argument("--top-p", type=float, default=None)
    parser.add_argument("--top-k", type=int, default=None)
    parser.add_argument(
        "--reasoner-effort",
        default=None,
        help="Optional reasoning_effort for Call A on supported templates (e.g. low/medium/high/xhigh).",
    )
    parser.add_argument(
        "--drafter-effort",
        default=None,
        help="Optional reasoning_effort for Call B2 on supported templates (e.g. low/medium/high/xhigh).",
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--no-save-files", dest="save_files", action="store_false", help="Skip writing per-sample response_v*.txt files.")
    parser.add_argument("--md-limit", type=int, default=50, help="Max traces to render into traces.md at end (0 disables).")
    parser.add_argument("--resume", action="store_true", help="Resume from existing out_dir/traces.jsonl, skipping completed sample_ids.")
    parser.add_argument("--seed", type=int, default=123)
    parser.add_argument("--out-dir", default="/data/ujan/iterative-generation/outputs/deepmath_v6")
    parser.add_argument(
        "--only-sample-ids",
        nargs="*",
        default=[],
        help="Optional subset of sample IDs (e.g. deepmath_00008) to run from the sampled pool.",
    )
    ns = parser.parse_args()
    return RolloutConfig(**vars(ns))


def get_stop_reason(choice: Any) -> str | int | None:
    """Extract vLLM's matched stop string or stop token ID from an OpenAI completion choice."""
    reason = getattr(choice, "stop_reason", None)
    if reason is None and hasattr(choice, "model_extra") and choice.model_extra:
        reason = choice.model_extra.get("stop_reason")
    return reason


def _single_token_id(tokenizer: AutoTokenizer, text: str) -> int | None:
    """Return the token ID if `text` encodes to exactly one token, else None."""
    ids = tokenizer.encode(text, add_special_tokens=False)
    return ids[0] if len(ids) == 1 else None


def get_post_sync_tag_ban_ids(tokenizer: AutoTokenizer, close_think_id: int | None) -> list[int]:
    """Find first-token IDs of stray XML/punctuation/whitespace starts to suppress on token 0 after `<file_sync>`."""
    candidates = [
        "<", "</", " <", " </", " ", "\t", "\n", "\n\n", "\n<", "\n</",
        "<draft>", "</draft>", "<file_sync>", "</file_sync>", "<done/>", "</done>",
        "<|start|>", "...", " ...", "```", " ```",
    ]
    ban = {ids[0] for s in candidates if (ids := tokenizer.encode(s, add_special_tokens=False))}
    if close_think_id is not None:
        ban.discard(close_think_id)
    return sorted(ban)


def detect_model_format(tokenizer: AutoTokenizer) -> ModelFormat:
    """Detect Qwen-style `<think>` tags vs. Muse-Glimmer `to=self`/`to=user` channels from chat template."""
    probe = build_chat_prompt(tokenizer, [{"role": "user", "content": "hi"}], enable_thinking=True)

    if probe.endswith("<think>\n"):
        close_tok = "</think>"
        think_stop = ("</think>", "<|im_end|>")
        answer_stop = ("<|im_end|>",)
        close_id = _single_token_id(tokenizer, close_tok)
        return ModelFormat(
            name="think_tags",
            uses_think_tags=True,
            supports_reasoning_effort=False,
            reasoner_system_prompt=REASONER_SYSTEM_PROMPT,
            think_prefix="",
            answer_prefix="",
            think_stop=think_stop,
            answer_stop=answer_stop,
            close_think_token=close_tok,
            close_think_to_answer="\n</think>\n\n",
            close_think_id=close_id,
            think_stop_token_ids=tuple(tid for s in think_stop if (tid := _single_token_id(tokenizer, s)) is not None),
            answer_stop_token_ids=tuple(tid for s in answer_stop if (tid := _single_token_id(tokenizer, s)) is not None),
            incomplete_ban_ids=(close_id,) if close_id is not None else (),
            post_sync_tag_ban_ids=tuple(get_post_sync_tag_ban_ids(tokenizer, close_id)),
        )

    if probe.endswith("<|start|>assistant"):
        close_tok = "<|eom|>"
        think_stop = ("<|eom|>", "<|eot|>", "<|end_of_text|>")
        answer_stop = ("<|eot|>", "<|end_of_text|>")
        close_id = _single_token_id(tokenizer, close_tok)
        incomp = tuple(
            tid for s in ("<|eom|>", "<|eot|>", "<|end_of_text|>") if (tid := _single_token_id(tokenizer, s)) is not None
        )
        return ModelFormat(
            name="channel",
            uses_think_tags=False,
            supports_reasoning_effort=True,
            reasoner_system_prompt=REASONER_SYSTEM_PROMPT_CHANNEL,
            think_prefix=" to=self<|message|>",
            answer_prefix=" to=user<|message|>",
            think_stop=think_stop,
            answer_stop=answer_stop,
            close_think_token=close_tok,
            close_think_to_answer="<|eom|><|start|>assistant to=user<|message|>",
            close_think_id=close_id,
            think_stop_token_ids=tuple(tid for s in think_stop if (tid := _single_token_id(tokenizer, s)) is not None),
            answer_stop_token_ids=tuple(tid for s in answer_stop if (tid := _single_token_id(tokenizer, s)) is not None),
            incomplete_ban_ids=incomp,
            post_sync_tag_ban_ids=tuple(get_post_sync_tag_ban_ids(tokenizer, close_id)),
        )

    raise ValueError(f"Unsupported chat template suffix: {probe[-80:]!r}")


def resolve_sampling_defaults(cfg: RolloutConfig, fmt: ModelFormat) -> None:
    """Populate unset sampling parameters from `generation_config.json` and model format defaults."""
    try:
        gc = GenerationConfig.from_pretrained(cfg.model)
    except Exception:
        gc = None

    if cfg.top_p is None:
        cfg.top_p = float(gc.top_p) if (gc and gc.top_p is not None) else 0.95
    if cfg.top_k is None and gc and gc.top_k is not None and gc.top_k > 0:
        cfg.top_k = int(gc.top_k)

    if fmt.uses_think_tags:
        if cfg.reasoner_temp is None:
            cfg.reasoner_temp = 0.6
        if cfg.updater_temp is None:
            cfg.updater_temp = 0.2
    else:
        default_temp = float(gc.temperature) if (gc and gc.temperature is not None) else 1.0
        if cfg.reasoner_temp is None:
            cfg.reasoner_temp = default_temp
        if cfg.updater_temp is None:
            cfg.updater_temp = default_temp
        if fmt.supports_reasoning_effort:
            if cfg.reasoner_effort is None:
                cfg.reasoner_effort = "xhigh"
            if cfg.drafter_effort is None:
                cfg.drafter_effort = "medium"


def build_extra_body(
    cfg: RolloutConfig,
    stop_token_ids: tuple[int, ...] = (),
    include_top_k: bool = True,
) -> dict[str, Any]:
    """Build vLLM `extra_body` with `add_special_tokens=False` (avoids double-BOS) and optional `top_k`/`stop_token_ids`."""
    body: dict[str, Any] = {"add_special_tokens": False}
    if include_top_k and cfg.top_k is not None:
        body["top_k"] = cfg.top_k
    if stop_token_ids:
        body["stop_token_ids"] = list(stop_token_ids)
    return body


def strip_control_tokens(text: str, fmt: ModelFormat) -> str:
    """Strip any stray trailing channel/EOS control tokens from a generated chunk."""
    cleaned = text
    for tok in (*fmt.think_stop, *fmt.answer_stop):
        if tok in cleaned:
            cleaned = cleaned.replace(tok, "")
    return cleaned


def init_rollout_state(
    tokenizer: AutoTokenizer,
    question: str,
    cfg: RolloutConfig,
    fmt: ModelFormat,
) -> RolloutState:
    """Render the Reasoner chat prefix up to private reasoning and initialize empty rollout state."""
    effort = cfg.reasoner_effort if fmt.supports_reasoning_effort else None
    full_prefix = build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": fmt.reasoner_system_prompt},
            {"role": "user", "content": question},
        ],
        enable_thinking=True,
        reasoning_effort=effort,
    )
    if fmt.uses_think_tags:
        think_open = "<think>\n"
        if not full_prefix.endswith(think_open):
            raise ValueError(f"Unexpected chat template suffix: {full_prefix[-80:]!r}")
        return RolloutState(
            base_prompt=full_prefix[: -len(think_open)],
            model_trace=think_open,
            assistant_trace=think_open,
            system_prompt=fmt.reasoner_system_prompt,
        )
    return RolloutState(
        base_prompt=full_prefix,
        model_trace=fmt.think_prefix,
        assistant_trace="<think>\n",
        system_prompt=fmt.reasoner_system_prompt,
    )


def get_step_budgets(step: int, cfg: RolloutConfig) -> tuple[int, int, int]:
    """Return `(win_min, win_max, gen_budget)` for `step`.

    Intermediate steps generate `win_max + lookahead_buffer` tokens so Call B1 can choose a
    clean reasoning boundary inside `[win_min, win_max]`. The final step gets `final_think_budget`.
    """
    if step == cfg.max_steps:
        return cfg.later_pause_min, cfg.later_pause_max, cfg.final_think_budget
    if step == 1:
        return cfg.first_pause_min, cfg.first_pause_max, cfg.first_pause_max + cfg.lookahead_buffer
    return cfg.later_pause_min, cfg.later_pause_max, cfg.later_pause_max + cfg.lookahead_buffer


def generate_think_chunk(
    client: OpenAI,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    state: RolloutState,
    budget: int,
) -> tuple[str, str | None, str | int | None]:
    """Call A: generate the next private-reasoning lookahead chunk from the paused trajectory.

    Right after `<file_sync>`, suppresses stray tag/ellipsis starts on token 0, and if the synced
    draft still has `[TBD]`, suppresses thinking-close tokens for a short prefix (32 tokens) so
    the model actually continues reasoning instead of stopping after a single filler token.
    """
    prompt = state.base_prompt + state.model_trace
    stop_strs = list(fmt.think_stop) + ["<draft>"]
    extra_body = build_extra_body(cfg, fmt.think_stop_token_ids)
    prefix_text = ""
    remaining = budget

    if state.just_synced and budget > 1:
        ban0 = list(fmt.post_sync_tag_ban_ids)
        if state.just_synced_incomplete:
            ban0.extend(fmt.incomplete_ban_ids)
        if ban0:
            r0 = client.completions.create(
                model=cfg.model,
                prompt=prompt,
                max_tokens=1,
                temperature=cfg.reasoner_temp,
                top_p=cfg.top_p,
                stop=stop_strs,
                logit_bias={str(tid): -100 for tid in sorted(set(ban0))},
                extra_body=extra_body,
            )
            c0 = r0.choices[0]
            prefix_text += c0.text or ""
            if c0.finish_reason != "length":
                return prefix_text, c0.finish_reason, get_stop_reason(c0)
            remaining = max(1, remaining - 1)

        if state.just_synced_incomplete and fmt.incomplete_ban_ids and remaining > 1:
            guard_toks = min(31, remaining - 1)
            rg = client.completions.create(
                model=cfg.model,
                prompt=prompt + prefix_text,
                max_tokens=guard_toks,
                temperature=cfg.reasoner_temp,
                top_p=cfg.top_p,
                stop=stop_strs,
                logit_bias={str(tid): -100 for tid in sorted(set(fmt.incomplete_ban_ids))},
                extra_body=extra_body,
            )
            cg = rg.choices[0]
            prefix_text += cg.text or ""
            if cg.finish_reason != "length":
                return prefix_text, cg.finish_reason, get_stop_reason(cg)
            remaining = max(1, remaining - guard_toks)

    r1 = client.completions.create(
        model=cfg.model,
        prompt=prompt + prefix_text,
        max_tokens=remaining,
        temperature=cfg.reasoner_temp,
        top_p=cfg.top_p,
        stop=stop_strs,
        extra_body=extra_body,
    )
    c1 = r1.choices[0]
    return prefix_text + (c1.text or ""), c1.finish_reason, get_stop_reason(c1)


def select_breakpoint(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    state: RolloutState,
    raw_chunk: str,
    win_min: int,
    win_max: int,
    allow_end: bool,
    step: int,
) -> tuple[str, str, bool]:
    """Call B1: choose a clean `[CUT_k]` reasoning boundary inside `[win_min, win_max]` (or `END`).

    Returns `(kept_chunk, cut_label, chose_end)`.
    """
    marked_text, candidates = build_cut_candidates(raw_chunk, tokenizer, win_min, win_max)
    if not candidates:
        if allow_end:
            return trim_trailing_fragment(raw_chunk), "END", True
        return snap_to_boundary(raw_chunk), "fallback_snap", False

    # Skip the selector call when there is only one legal choice.
    if len(candidates) == 1 and not allow_end:
        label, pos, _ = candidates[0]
        return raw_chunk[:pos].rstrip(), label, False

    cand_map = {label: pos for label, pos, _ in candidates}
    prompt = build_breakpoint_selector_prompt(
        tokenizer=tokenizer,
        current_draft=state.current_draft,
        marked_reasoning=marked_text,
        candidate_labels=[c[0] for c in candidates],
        allow_end=allow_end,
        step=step,
        reasoning_effort=("low" if fmt.supports_reasoning_effort else None),
    ) + fmt.answer_prefix
    resp = client.completions.create(
        model=cfg.model,
        prompt=prompt,
        max_tokens=16,
        # Deterministic single-label selection (`CUT_k` or `END`).
        temperature=0.0,
        stop=list(fmt.answer_stop),
        extra_body=build_extra_body(cfg, fmt.answer_stop_token_ids, include_top_k=False),
    )
    raw_choice = (resp.choices[0].text or "").strip()
    match = re.search(r"\b(CUT_\d+|END)\b", raw_choice)
    picked = match.group(1) if match else ""

    if picked == "END" and allow_end:
        return trim_trailing_fragment(raw_chunk), "END", True
    if picked in cand_map:
        return raw_chunk[: cand_map[picked]].rstrip(), picked, False

    # Deterministic fallback if the selector returned an invalid label.
    fallback_label, fallback_pos, _ = candidates[len(candidates) // 2]
    return raw_chunk[:fallback_pos].rstrip(), f"{fallback_label}(fallback)", False


def resolve_think_step(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    state: RolloutState,
    raw_chunk: str,
    finish_reason: str | None,
    stop_reason: str | int | None,
    win_min: int,
    win_max: int,
    step: int,
) -> tuple[str, str, bool, bool]:
    """Turn Call A's raw lookahead into a clean kept segment plus loop-control flags.

    Returns `(kept_chunk, cut_label, stopped_thinking, hit_max_steps)`.
    """
    is_last_step = step == cfg.max_steps
    raw_chunk = strip_control_tokens(raw_chunk, fmt)

    # Case 1: Call A voluntarily stopped at `<draft>`.
    if stop_reason == "<draft>":
        kept = trim_trailing_fragment(raw_chunk)
        toks = len(tokenizer.encode(kept, add_special_tokens=False)) if kept else 0
        # If Call A solved past `win_max` on step 1 before emitting `<draft>`, splice an earlier milestone.
        if not is_last_step and state.draft_version == 0 and toks > win_max:
            kept, cut_label, _ = select_breakpoint(
                client, tokenizer, cfg, fmt, state, kept, win_min=win_min, win_max=win_max, allow_end=False, step=step
            )
            return kept, cut_label, False, False
        # On the final step, proceed cleanly into finalization without flagging `hit_max_steps`.
        return kept, "voluntary_draft", is_last_step, False

    # Case 2: Call A closed private reasoning or hit EOS naturally.
    natural_stop = (
        stop_reason in fmt.think_stop
        or stop_reason in fmt.think_stop_token_ids
        or finish_reason == "stop"
    )
    if natural_stop:
        trimmed = trim_trailing_fragment(raw_chunk)
        toks = len(tokenizer.encode(trimmed, add_special_tokens=False)) if trimmed else 0
        # Keep concise completions directly; if Call A ran past `win_max` on an earlier step,
        # let Call B1 splice an earlier milestone (forcing a cut on step 1 if no draft exists yet).
        if is_last_step or toks <= win_max:
            return trimmed, "natural_end", True, False
        kept, cut_label, chose_end = select_breakpoint(
            client,
            tokenizer,
            cfg,
            fmt,
            state,
            trimmed,
            win_min=win_min,
            win_max=win_max,
            allow_end=(state.draft_version >= 1),
            step=step,
        )
        return kept, cut_label, chose_end, False

    # Case 3: Call A hit `finish_reason == "length"`.
    if is_last_step:
        return snap_to_boundary(raw_chunk), "max_budget_snap", False, True

    kept, cut_label, _ = select_breakpoint(
        client,
        tokenizer,
        cfg,
        fmt,
        state,
        raw_chunk,
        win_min=win_min,
        win_max=win_max,
        allow_end=False,
        step=step,
    )
    return kept, cut_label, False, False


def append_thought_chunk(
    state: RolloutState,
    tokenizer: AutoTokenizer,
    step: int,
    budget: int,
    kept_chunk: str,
    finish_reason: str | None,
    stop_reason: str | int | None,
    cut_label: str,
) -> None:
    """Normalize leading whitespace on a selected `<think>` chunk and append it to rollout state."""
    chunk = kept_chunk.lstrip(" \t").rstrip()
    chunk_toks = len(tokenizer.encode(chunk, add_special_tokens=False)) if chunk else 0

    if step == 1:
        state.initial_cot_tokens = chunk_toks
    state.total_cot_tokens += chunk_toks

    if chunk:
        state.model_trace += chunk
        state.assistant_trace += chunk
        state.new_thoughts += ("\n" if state.new_thoughts else "") + chunk
        state.all_thoughts.append(chunk)
        state.segments.append(
            {
                "type": "think",
                "step": step,
                "budget": budget,
                "tokens": chunk_toks,
                "stop_reason": stop_reason,
                "finish_reason": finish_reason,
                "cut_label": cut_label,
                "text": chunk,
            }
        )


def call_drafter(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    prompt: str,
) -> DraftOutput:
    """Call B2 (thinking enabled, two-phase): bound private reasoning, then emit full draft.

    Phase 1 caps private reasoning at `cfg.drafter_think_budget` so contradictions cannot cause
    multi-thousand-token spirals; Phase 2 gives the draft itself up to `cfg.drafter_max_tokens`.
    """
    # Phase 1: generate bounded private thinking inside the model's native reasoning delimiter.
    think_prompt = prompt + fmt.think_prefix
    r_think = client.completions.create(
        model=cfg.model,
        prompt=think_prompt,
        max_tokens=cfg.drafter_think_budget,
        temperature=cfg.updater_temp,
        top_p=cfg.top_p,
        stop=list(fmt.think_stop),
        extra_body=build_extra_body(cfg, fmt.think_stop_token_ids),
    )
    c_think = r_think.choices[0]
    think_raw = strip_control_tokens(c_think.text or "", fmt)
    think_stop = get_stop_reason(c_think)
    think_capped = c_think.finish_reason == "length"
    closed_think_cleanly = think_stop in (fmt.close_think_token, fmt.close_think_id)

    # If the model ended with EOS without closing its reasoning block, flag truncated.
    if not think_capped and not closed_think_cleanly:
        think_text = think_raw.strip()
        think_toks = len(tokenizer.encode(think_text, add_special_tokens=False)) if think_text else 0
        return DraftOutput(text="", think=think_text, think_tokens=think_toks, truncated=True)

    if think_capped:
        think_text = snap_to_boundary(think_raw)
        close_suffix = "\nDone auditing. I will now output the concise updated response.txt." + fmt.close_think_to_answer
    else:
        think_text = think_raw.rstrip()
        close_suffix = fmt.close_think_to_answer
    think_toks = len(tokenizer.encode(think_text, add_special_tokens=False)) if think_text else 0

    # Phase 2: generate the clean draft output in the user-facing channel (vLLM prefix-caches Phase 1).
    r_draft = client.completions.create(
        model=cfg.model,
        prompt=think_prompt + think_text + close_suffix,
        max_tokens=cfg.drafter_max_tokens,
        temperature=cfg.updater_temp,
        top_p=cfg.top_p,
        stop=list(fmt.answer_stop),
        extra_body=build_extra_body(cfg, fmt.answer_stop_token_ids),
    )
    c_draft = r_draft.choices[0]
    draft_raw = c_draft.text or ""
    if "</think>" in draft_raw:
        _, _, draft_raw = draft_raw.rpartition("</think>")
    draft_raw = strip_control_tokens(draft_raw, fmt)

    if c_draft.finish_reason == "length":
        return DraftOutput(
            text="",
            think=think_text,
            think_tokens=think_toks,
            think_capped=think_capped,
            truncated=True,
        )
    return DraftOutput(
        text=clean_draft_output(draft_raw),
        think=think_text,
        think_tokens=think_toks,
        think_capped=think_capped,
        truncated=False,
    )


def generate_intermediate_draft(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    question: str,
    state: RolloutState,
    step: int,
) -> DraftOutput:
    """Call B2 (scribe mode): update `response.txt` strictly from reasoning established so far."""
    prompt = build_intermediate_updater_prompt(
        tokenizer=tokenizer,
        question=question,
        current_draft=state.current_draft,
        new_thoughts=state.new_thoughts,
        draft_version=state.draft_version,
        step=step,
        uses_think_tags=fmt.uses_think_tags,
        reasoning_effort=(cfg.drafter_effort if fmt.supports_reasoning_effort else None),
    )
    return call_drafter(client, tokenizer, cfg, fmt, prompt)


def generate_final_draft(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    question: str,
    state: RolloutState,
) -> DraftOutput:
    """Call B2 (final mode): polish `response.txt`; forbids `NO_CHANGE` if `[TBD]` or scaffolding remains."""
    has_clean_complete_draft = (
        bool(state.current_draft.strip())
        and not draft_is_incomplete(state.current_draft)
        and not has_plan_scaffolding(state.current_draft)
    )
    # Skip final updater only if the draft is already clean, complete, and followed by no new reasoning.
    if has_clean_complete_draft and not state.new_thoughts.strip():
        return DraftOutput(text="NO_CHANGE")

    prompt = build_final_updater_prompt(
        tokenizer=tokenizer,
        question=question,
        current_draft=state.current_draft,
        all_thoughts="\n\n".join(state.all_thoughts),
        allow_no_change=has_clean_complete_draft,
        uses_think_tags=fmt.uses_think_tags,
        reasoning_effort=(cfg.drafter_effort if fmt.supports_reasoning_effort else None),
    )
    return call_drafter(client, tokenizer, cfg, fmt, prompt)


def should_apply_draft(draft_out: DraftOutput, current_draft: str) -> bool:
    """Check whether a non-truncated candidate draft is non-empty, not `NO_CHANGE`, and distinct."""
    if draft_out.truncated:
        return False
    candidate = draft_out.text
    if not candidate or candidate.upper() == "NO_CHANGE":
        return False
    return candidate.strip() != current_draft.strip()


def apply_and_sync_draft(
    state: RolloutState,
    sample_dir: Path | None,
    draft_out: DraftOutput,
    step: int,
    trigger: str,
    cut_label: str = "",
    close_trace: bool = False,
) -> None:
    """Write `draft_out.text` to `response.txt`, splice `<draft>` + `<file_sync>` into trace, and log metrics."""
    content = draft_out.text
    sim = difflib.SequenceMatcher(None, state.current_draft, content).ratio() if state.current_draft else 0.0
    revised = is_substantive_revision(state.current_draft, content)
    leak = has_scratchpad_leak(content)

    state.draft_version += 1
    words, sync_tag = sync_response_file(sample_dir, state.draft_version, content)

    suffix = "\n</think>\n<done/>" if close_trace else "\n"
    draft_block = f"\n<draft>\n{content}\n</draft>\n{sync_tag}"
    state.model_trace += draft_block + "\n"
    state.assistant_trace += draft_block + suffix

    state.drafts.append(
        DraftRecord(
            version=state.draft_version,
            step=step,
            trigger=trigger,
            word_count=words,
            similarity_to_prev=round(sim, 3),
            is_revision=revised,
            has_scratchpad_leak=leak,
            content=content,
            cut_label=cut_label,
            drafter_think=draft_out.think,
            drafter_think_tokens=draft_out.think_tokens,
            drafter_think_capped=draft_out.think_capped,
            truncated=draft_out.truncated,
        )
    )
    state.segments.append(
        {
            "type": "draft",
            "version": state.draft_version,
            "step": step,
            "trigger": trigger,
            "words": words,
            "is_revision": revised,
            "has_scratchpad_leak": leak,
            "sync_tag": sync_tag,
            "cut_label": cut_label,
            "drafter_think": draft_out.think,
            "drafter_think_tokens": draft_out.think_tokens,
            "drafter_think_capped": draft_out.think_capped,
            "text": content,
        }
    )
    state.current_draft = content
    state.new_thoughts = ""
    state.just_synced = True
    state.just_synced_incomplete = draft_is_incomplete(content)


def build_trace_result(sample: dict[str, Any], state: RolloutState) -> TraceResult:
    """Package rollout state, meta-talk measurements, `math_verify`, and SFT validity into `TraceResult`."""
    all_thoughts_text = "\n\n".join(state.all_thoughts)
    draft_aware_hits, harness_hits, harness_matches = measure_meta_talk(all_thoughts_text)

    answer_match: bool | None = None
    if sample["source"] == "deepmath" and sample["metadata"].get("final_answer"):
        answer_match = check_math_match_verify(state.current_draft, sample["metadata"]["final_answer"])

    res = TraceResult(
        sample_id=sample["sample_id"],
        source=sample["source"],
        question=sample["question"],
        metadata=sample["metadata"],
        system_prompt=state.system_prompt,
        assistant_trace=state.assistant_trace,
        final_response=state.current_draft,
        drafts=state.drafts,
        pause_budgets=state.pause_budgets,
        initial_cot_tokens=state.initial_cot_tokens,
        total_cot_tokens=state.total_cot_tokens,
        total_steps=len(state.pause_budgets),
        num_drafts=len(state.drafts),
        num_no_change=state.num_no_change,
        hit_max_steps=state.hit_max_steps,
        any_draft_truncated=state.any_draft_truncated,
        has_non_trivial_revision=any(d.is_revision for d in state.drafts),
        clean_drafts=not any(d.has_scratchpad_leak for d in state.drafts),
        has_meta_confusion=has_meta_confusion(all_thoughts_text),
        draft_awareness_hits=draft_aware_hits,
        harness_meta_talk_hits=harness_hits,
        harness_meta_talk_matches=harness_matches,
        final_has_tbd=draft_is_incomplete(state.current_draft),
        has_plan_scaffolding_final=has_plan_scaffolding(state.current_draft),
        answer_match=answer_match,
        elapsed_sec=round(time.time() - state.started_at, 2),
        segments=state.segments,
    )
    res.sft_valid, res.reject_reasons = evaluate_sft_validity(res)
    return res


def rollout_sample(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    sample: dict[str, Any],
    files_root: Path | None,
) -> RolloutState:
    """Run one complete Stage-1 interleaved rollout for a single prompt (thread-safe).

    Returns raw `RolloutState` so `build_trace_result` (which uses `math_verify`'s SIGALRM
    timeout) always runs on the main thread.
    """
    sample_dir = (files_root / sample["sample_id"]) if files_root is not None else None
    state = init_rollout_state(tokenizer, sample["question"], cfg, fmt)

    # --- Interleaved think -> B1 cut-point -> B2 thinking-scribe -> file_sync loop ---
    for step in range(1, cfg.max_steps + 1):
        win_min, win_max, gen_budget = get_step_budgets(step, cfg)
        state.pause_budgets.append(gen_budget)

        # Call A: generate a generous lookahead chunk inside the open private-reasoning block.
        raw_chunk, finish_reason, stop_reason = generate_think_chunk(client, cfg, fmt, state, gen_budget)
        state.just_synced = False
        state.just_synced_incomplete = False

        # Call B1 (when needed): select a clean semantic boundary inside `[win_min, win_max]`.
        kept_chunk, cut_label, stopped_thinking, hit_max = resolve_think_step(
            client, tokenizer, cfg, fmt, state, raw_chunk, finish_reason, stop_reason, win_min, win_max, step
        )
        append_thought_chunk(state, tokenizer, step, gen_budget, kept_chunk, finish_reason, stop_reason, cut_label)

        if stopped_thinking:
            state.finished_thinking = True
            break
        if hit_max:
            state.hit_max_steps = True
            break

        # Call B2 (scribe mode, bounded thinking): update `response.txt` strictly from kept reasoning.
        trigger = "voluntary_draft" if stop_reason == "<draft>" else "pause"
        draft_out = generate_intermediate_draft(client, tokenizer, cfg, fmt, sample["question"], state, step)
        if draft_out.truncated:
            state.any_draft_truncated = True
            if not state.assistant_trace.endswith("\n"):
                state.model_trace += "\n"
                state.assistant_trace += "\n"
        elif should_apply_draft(draft_out, state.current_draft):
            apply_and_sync_draft(state, sample_dir, draft_out, step, trigger=trigger, cut_label=cut_label)
        else:
            state.num_no_change += 1
            if not state.assistant_trace.endswith("\n"):
                state.model_trace += "\n"
                state.assistant_trace += "\n"

    # --- Final polish pass (Call B2): resolve any [TBD] and close `</think><done/>` ---
    final_out = generate_final_draft(client, tokenizer, cfg, fmt, sample["question"], state)
    if final_out.truncated:
        state.any_draft_truncated = True
        state.assistant_trace += "\n</think>\n<done/>"
    elif should_apply_draft(final_out, state.current_draft):
        final_trigger = "final" if state.finished_thinking else "forced_final"
        apply_and_sync_draft(
            state,
            sample_dir,
            final_out,
            step=len(state.pause_budgets),
            trigger=final_trigger,
            cut_label="final",
            close_trace=True,
        )
    else:
        state.assistant_trace += "\n</think>\n<done/>"

    return state


def load_completed_sample_ids(jsonl_path: Path) -> set[str]:
    """Read already-completed `sample_id` values from an existing JSONL file for `--resume`."""
    if not jsonl_path.exists():
        return set()
    done: set[str] = set()
    with jsonl_path.open("r", encoding="utf-8") as fin:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if sid := rec.get("sample_id"):
                    done.add(sid)
            except json.JSONDecodeError:
                continue
    return done


def build_run_summary(
    cfg: RolloutConfig,
    completed: list[TraceResult],
    completion_times: list[float],
    wall_sec: float,
    error_count: int,
    jsonl_path: Path,
) -> dict[str, Any]:
    """Compute throughput, yield, token, and 20k extrapolation metrics for `summary.json`."""
    n = len(completed)
    valid_cnt = sum(1 for r in completed if r.sft_valid)
    math_pass = sum(1 for r in completed if r.answer_match is True)
    math_total = sum(1 for r in completed if r.answer_match is not None)
    reject_counts = Counter(reason for r in completed for reason in r.reject_reasons)

    all_drafts = [d for r in completed for d in r.drafts]
    total_cot = sum(r.total_cot_tokens for r in completed)
    total_b2_think = sum(d.drafter_think_tokens for d in all_drafts)
    b2_caps = sum(1 for d in all_drafts if d.drafter_think_capped)

    wall_rate = (n / wall_sec) if wall_sec > 0 and n > 0 else 0.0
    # Steady-state throughput between 25% and 75% of completions (reduces ramp-up/straggler distortion).
    steady_rate = wall_rate
    if len(completion_times) >= 8:
        i0, i1 = len(completion_times) // 4, (3 * len(completion_times)) // 4
        dt = completion_times[i1] - completion_times[i0]
        if dt > 0:
            steady_rate = (i1 - i0) / dt

    jsonl_bytes = jsonl_path.stat().st_size if jsonl_path.exists() else 0
    avg_bytes_per_sample = (jsonl_bytes / n) if n > 0 else 0.0

    return {
        "completed": n,
        "errors": error_count,
        "workers": cfg.workers,
        "wall_sec": round(wall_sec, 2),
        "wall_samples_per_sec": round(wall_rate, 4),
        "steady_samples_per_sec": round(steady_rate, 4),
        "est_hours_20k_wall": round(20000 / wall_rate / 3600, 2) if wall_rate > 0 else None,
        "est_hours_20k_steady": round(20000 / steady_rate / 3600, 2) if steady_rate > 0 else None,
        "sft_valid": valid_cnt,
        "sft_valid_rate": round(valid_cnt / n, 4) if n > 0 else 0.0,
        "math_pass": math_pass,
        "math_pass_rate": round(math_pass / math_total, 4) if math_total > 0 else None,
        "reject_counts": dict(reject_counts),
        "mean_cot_tokens": round(total_cot / n, 1) if n > 0 else 0.0,
        "mean_b2_think_tokens_per_draft": round(total_b2_think / len(all_drafts), 1) if all_drafts else 0.0,
        "b2_think_capped_drafts": f"{b2_caps}/{len(all_drafts)}",
        "est_jsonl_gb_20k": round(avg_bytes_per_sample * 20000 / (1024**3), 3),
    }


def write_outputs(results: list[TraceResult], jsonl_path: Path, md_path: Path, model: str) -> None:
    """Persist ordered `TraceResult` records to JSONL and regenerate the Markdown viewer."""
    with jsonl_path.open("w", encoding="utf-8") as fout:
        for res in results:
            fout.write(json.dumps(asdict(res), ensure_ascii=False) + "\n")
    md_path.write_text(render_markdown_report(results, model), encoding="utf-8")


def main() -> None:
    """Run Stage-1 interleaved rollout generation across sampled prompts."""
    # 1. Parse CLI args, detect model chat format, resolve sampling defaults, and save config.json.
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files_root: Path | None = (out_dir / "files") if cfg.save_files else None
    if files_root is not None:
        files_root.mkdir(parents=True, exist_ok=True)

    # 2. Load tokenizer, detect model delimiters/format, resolve sampling defaults, and load prompts.
    print(f"Loading tokenizer for {cfg.model}...", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(cfg.model)
    fmt = detect_model_format(tokenizer)
    resolve_sampling_defaults(cfg, fmt)
    (out_dir / "config.json").write_text(json.dumps(asdict(cfg), indent=2), encoding="utf-8")
    print(
        f"Format={fmt.name} | close_think={fmt.close_think_token!r} (id={fmt.close_think_id}) | "
        f"sampling: reasoner_T={cfg.reasoner_temp}, updater_T={cfg.updater_temp}, top_p={cfg.top_p}, top_k={cfg.top_k} | "
        f"effort: reasoner={cfg.reasoner_effort}, drafter={cfg.drafter_effort}",
        flush=True,
    )

    print(
        f"Sampling {cfg.deepmath_n} DeepMath [{cfg.diff_min}, {cfg.diff_max}] + {cfg.tulu_n} Tulu-IF prompts (seed={cfg.seed})...",
        flush=True,
    )
    samples = load_pilot_samples(cfg.deepmath_n, cfg.tulu_n, cfg.seed, cfg.diff_min, cfg.diff_max)
    if cfg.only_sample_ids:
        wanted = set(cfg.only_sample_ids)
        samples = [s for s in samples if s["sample_id"] in wanted]

    jsonl_path = out_dir / "traces.jsonl"
    errors_path = out_dir / "errors.jsonl"
    md_path = out_dir / "traces.md"

    if cfg.resume:
        already_done = load_completed_sample_ids(jsonl_path)
        if already_done:
            samples = [s for s in samples if s["sample_id"] not in already_done]
            print(f"Resuming: skipping {len(already_done)} already-completed sample(s).", flush=True)

    workers = max(1, min(cfg.workers, len(samples))) if samples else 1
    http_client = httpx.Client(
        limits=httpx.Limits(
            max_connections=max(128, workers * 2),
            max_keepalive_connections=max(64, workers),
        ),
        timeout=600.0,
    )
    client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key, http_client=http_client, max_retries=3)
    print(
        f"Running {len(samples)} prompts with {workers} worker(s) "
        f"(save_files={cfg.save_files}, md_limit={cfg.md_limit}, resume={cfg.resume}).",
        flush=True,
    )

    # 3. Execute rollouts concurrently, appending each completed trace in O(1) to `traces.jsonl`.
    completed: list[TraceResult] = []
    completion_times: list[float] = []
    preview_results: list[TraceResult] = []
    error_count = 0
    valid_count = 0
    wall_start = time.time()

    jsonl_mode = "a" if (cfg.resume and jsonl_path.exists()) else "w"
    with jsonl_path.open(jsonl_mode, encoding="utf-8") as fout:

        def record_completion(sample: dict[str, Any], state: RolloutState) -> None:
            nonlocal valid_count
            # Score on main thread because `math_verify` relies on signal.SIGALRM.
            res = build_trace_result(sample, state)
            fout.write(json.dumps(asdict(res), ensure_ascii=False) + "\n")
            fout.flush()

            completed.append(res)
            completion_times.append(time.time())
            if res.sft_valid:
                valid_count += 1
            if cfg.md_limit > 0 and len(preview_results) < cfg.md_limit:
                preview_results.append(res)

            elapsed_wall = time.time() - wall_start
            rate_min = (len(completed) / elapsed_wall * 60) if elapsed_wall > 0 else 0.0
            word_traj = "->".join(f"{d.word_count}w" for d in res.drafts)
            b2_toks = sum(d.drafter_think_tokens for d in res.drafts)
            b2_caps = sum(1 for d in res.drafts if d.drafter_think_capped)
            print(
                f"[{len(completed)}/{len(samples)} | {rate_min:.1f}/min | valid={valid_count}] "
                f"{res.sample_id} ({res.elapsed_sec}s) | cot={res.initial_cot_tokens}/{res.total_cot_tokens}tok | "
                f"b2={b2_toks}tok(caps={b2_caps}) | drafts={res.num_drafts} ({word_traj}) | "
                f"math={res.answer_match} | valid={res.sft_valid} {res.reject_reasons or ''}",
                flush=True,
            )

        def record_error(sample: dict[str, Any], exc: Exception) -> None:
            nonlocal error_count
            error_count += 1
            err_rec = {"sample_id": sample["sample_id"], "error": f"{type(exc).__name__}: {exc}"}
            with errors_path.open("a", encoding="utf-8") as ferr:
                ferr.write(json.dumps(err_rec, ensure_ascii=False) + "\n")
            print(f"[ERROR] {sample['sample_id']}: {err_rec['error']}", flush=True)

        if workers == 1:
            for sample in samples:
                try:
                    state = rollout_sample(client, tokenizer, cfg, fmt, sample, files_root)
                    record_completion(sample, state)
                except Exception as exc:
                    record_error(sample, exc)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_to_sample = {
                    pool.submit(rollout_sample, client, tokenizer, cfg, fmt, sample, files_root): sample
                    for sample in samples
                }
                for fut in as_completed(future_to_sample):
                    sample = future_to_sample[fut]
                    try:
                        state = fut.result()
                    except Exception as exc:
                        record_error(sample, exc)
                        continue
                    record_completion(sample, state)

    # 4. Write bounded Markdown preview (once) and throughput/yield summary.json.
    wall_sec = time.time() - wall_start
    if cfg.md_limit > 0 and preview_results:
        md_path.write_text(render_markdown_report(preview_results, cfg.model), encoding="utf-8")

    summary = build_run_summary(cfg, completed, completion_times, wall_sec, error_count, jsonl_path)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    http_client.close()

    print("\n=== RUN SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved JSONL to {jsonl_path}")
    if cfg.md_limit > 0 and preview_results:
        print(f"Saved Markdown preview ({len(preview_results)} traces) to {md_path}")


if __name__ == "__main__":
    main()
