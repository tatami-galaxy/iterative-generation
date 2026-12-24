#!/usr/bin/env python3
"""Pilot domain-agnostic drafter on the first cut segment of static DeepSeek-R1 traces (`with_x`).

High-level workflow (see `main()`):
1. Load `n_samples` held-out DeepMath problems and extract each trace's raw R1 CoT (before `</think>`).
2. Resolve default sampling hyperparameters directly from the drafter model's `generation_config.json`.
3. For each trace:
   - Take a clean lookahead prefix of the static R1 CoT (`first_pause_max + lookahead_buffer` tokens)
     and mark candidate `[CUT_k]` boundaries inside `[first_pause_min, first_pause_max]`.
   - Ask the drafter model (via Chat Completions API) to select the cleanest first cut `[CUT_k]`.
   - Ask the drafter model (`with_x`, domain-agnostic intermediate prompt) to produce draft `D_1`
     strictly from `(x, D_0="", c_1)`.
4. Save `config.json`, `traces.jsonl`, `summary.json`, and a readable Markdown report `pilot_report.md`.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import random
import re
import time
from typing import Any

from datasets import load_dataset
import httpx
from openai import OpenAI
from transformers import AutoTokenizer, GenerationConfig

from utils.trace_utils import (
    build_cut_candidates,
    check_math_match_verify,
    clean_draft_output,
    draft_is_incomplete,
    find_clean_boundaries,
    is_verifiable_math_row,
)


# Domain-agnostic breakpoint selector prompt (copied from `pilot_drafter.py`, adapted for first cut only).
BREAKPOINT_SELECTOR_SYSTEM = """\
You choose where to pause an assistant's chain-of-thought so a working draft can be updated at a clean reasoning boundary.

The reasoning excerpt contains numbered candidate cut points like `[CUT_1]`, `[CUT_2]`, etc.

Selection Rules:
1. Pick a cut point immediately AFTER a coherent idea, sub-step, check, or section plan completes.
2. Avoid cutting in the middle of a multi-line calculation, half-finished paragraph, or incomplete list.
3. If the reasoning begins rehearsing or formatting a finished final answer, pick the cut point RIGHT BEFORE that rehearsal starts.
4. Output ONLY the chosen label (for example `CUT_2`), with no explanation or extra text."""


# Domain-agnostic intermediate drafter prompt (no `[TBD]`, no solve-ahead, model-agnostic thinking rule).
DRAFTER_INTERMEDIATE_SYSTEM = """\
You are strictly a faithful drafter maintaining an in-progress working draft (`response.txt`) from the previous draft and a short new reasoning excerpt. You are NOT a solver.

Internal Reasoning Rules:
- Use your private reasoning only to identify which setups, partial progress, revisions, rough notes, open questions, or rejected approaches explicitly appear in "New Reasoning", and how to organize them into the draft.
- NEVER solve ahead, work out remaining steps, compute new arithmetic/algebra, or independently check/resolve mistakes that "New Reasoning" did not itself resolve.

Strict Output Rules:
1. Include ONLY content, setups, partial progress, revisions, rough notes, open questions, or rejected approaches that ALREADY explicitly appear in "Current Draft" or "New Reasoning".
2. NEVER infer, compute, check/critique independently, fill in, or anticipate anything not already worked out in "Current Draft" or "New Reasoning". NEVER silently fix an error or flag an inconsistency unless "New Reasoning" itself explicitly caught or noted it.
3. Do NOT use `[TBD]` or `[TODO]` placeholder tags. An incomplete draft may naturally contain partial sections, rough working notes, open questions, or noted dead ends.
4. Keep the draft concise and well-organized: synthesize and update cleanly rather than dumping raw stream-of-consciousness monologue verbatim. If "New Reasoning" explicitly revises or overturns an earlier part of "Current Draft", cleanly replace it.
5. Output exact token `NO_CHANGE` if "New Reasoning" adds nothing substantive beyond "Current Draft" (e.g., pure hesitation or repetition).
6. Output ONLY the raw contents of the updated draft (or `NO_CHANGE`) — no wrapper tags, no preamble, and no meta-commentary."""


@dataclass
class StaticPilotConfig:
    """Reproducible settings for the static-trace first-segment drafter pilot."""

    drafter_base_url: str = "http://127.0.0.1:8011/v1"
    drafter_model: str = "meta-models/Muse-Glimmer-1.5-30B"
    api_key: str = "EMPTY"
    n_samples: int = 20
    split_manifest: str = "/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/split_manifest.json"
    r1_column: str = "r1_solution_1"
    diff_min: float = 3.5
    diff_max: float = 5.5
    first_pause_min: int = 150
    first_pause_max: int = 300
    lookahead_buffer: int = 250
    reasoning_effort: str | None = "xhigh"
    selector_max_tokens: int = 8192
    drafter_max_tokens: int = 16384
    # None -> resolve directly from `generation_config.json` without changing model defaults.
    drafter_temp: float | None = None
    drafter_top_p: float | None = None
    drafter_top_k: int | None = None
    workers: int = 8
    seed: int = 42
    out_dir: str = "/data/ujan/iterative-generation/outputs/drafter_static_first_seg/muse_glimmer_1.5_30b"


@dataclass
class SampleResult:
    """Complete record for one static trace's first-segment cut and `with_x` draft."""

    sample_id: str
    question: str
    metadata: dict[str, Any]
    full_cot_tokens: int
    full_cot_words: int
    excerpt_tokens: int
    candidate_labels: list[str]
    marked_excerpt: str
    cut_label: str
    cut_used_fallback: bool
    selector_raw: str
    selector_reasoning: str
    selector_completion_tokens: int
    selector_truncated: bool
    first_segment_cot: str
    first_segment_tokens: int
    first_segment_words: int
    draft_raw: str
    draft_effective: str
    draft_is_no_change: bool
    draft_words: int
    draft_has_tbd: bool
    drafter_reasoning: str
    drafter_reasoning_words: int
    drafter_completion_tokens: int
    drafter_truncated: bool
    elapsed_sec: float


def parse_args() -> StaticPilotConfig:
    """Parse CLI arguments and resolve unset sampling defaults from `generation_config.json`."""
    parser = argparse.ArgumentParser(
        description="Test a drafter model on the first cut segment of static DeepMath R1 traces (with_x)."
    )
    parser.add_argument("--drafter-base-url", default="http://127.0.0.1:8011/v1")
    parser.add_argument("--drafter-model", default="meta-models/Muse-Glimmer-1.5-30B")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--n-samples", type=int, default=20)
    parser.add_argument(
        "--split-manifest",
        default="/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/split_manifest.json",
        help="Optional split_manifest.json to sample held-out val_ids; pass '' to sample from full DeepMath.",
    )
    parser.add_argument("--r1-column", default="r1_solution_1")
    parser.add_argument("--diff-min", type=float, default=3.5)
    parser.add_argument("--diff-max", type=float, default=5.5)
    parser.add_argument("--first-pause-min", type=int, default=150)
    parser.add_argument("--first-pause-max", type=int, default=300)
    parser.add_argument("--lookahead-buffer", type=int, default=250)
    parser.add_argument(
        "--reasoning-effort",
        default="xhigh",
        help="Value passed via chat_template_kwargs.reasoning_effort (pass '' to omit).",
    )
    parser.add_argument("--selector-max-tokens", type=int, default=8192)
    parser.add_argument("--drafter-max-tokens", type=int, default=16384)
    parser.add_argument("--drafter-temp", type=float, default=None)
    parser.add_argument("--drafter-top-p", type=float, default=None)
    parser.add_argument("--drafter-top-k", type=int, default=None)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--out-dir",
        default="/data/ujan/iterative-generation/outputs/drafter_static_first_seg/muse_glimmer_1.5_30b",
    )
    cfg = StaticPilotConfig(**vars(parser.parse_args()))
    if cfg.reasoning_effort == "":
        cfg.reasoning_effort = None
    _resolve_generation_defaults(cfg)
    return cfg


def _resolve_generation_defaults(cfg: StaticPilotConfig) -> None:
    """Populate unset sampling fields directly from the model's `generation_config.json`."""
    try:
        gc = GenerationConfig.from_pretrained(cfg.drafter_model)
    except Exception:
        gc = None

    if cfg.drafter_temp is None:
        cfg.drafter_temp = float(gc.temperature) if (gc and gc.temperature is not None) else 1.0
    if cfg.drafter_top_p is None:
        cfg.drafter_top_p = float(gc.top_p) if (gc and gc.top_p is not None) else 0.95
    if cfg.drafter_top_k is None and gc and gc.top_k is not None and gc.top_k > 0:
        cfg.drafter_top_k = int(gc.top_k)


def load_deepmath_r1_samples(cfg: StaticPilotConfig) -> list[dict[str, Any]]:
    """Load `n_samples` DeepMath-103K problems with their static DeepSeek-R1 CoTs (before `</think>`)."""
    ds = load_dataset("zwhe99/DeepMath-103K", split="train")
    samples: list[dict[str, Any]] = []

    def make_entry(idx: int) -> dict[str, Any] | None:
        row = ds[idx]
        q = (row.get("question") or "").strip()
        ans = (row.get("final_answer") or "").strip()
        raw_sol = row.get(cfg.r1_column) or ""
        if not q or "</think>" not in raw_sol or not is_verifiable_math_row(q, ans):
            return None
        r1_cot, _, r1_final = raw_sol.partition("</think>")
        r1_cot = re.sub(r"^\s*<think>\s*", "", r1_cot).strip()
        if not r1_cot:
            return None
        r1_pass = check_math_match_verify(r1_final.strip(), ans) if r1_final.strip() else False
        return {
            "sample_id": f"deepmath_{idx:05d}",
            "question": q,
            "r1_cot": r1_cot,
            "metadata": {
                "difficulty": float(row.get("difficulty") or 0.0),
                "topic": row.get("topic", ""),
                "final_answer": ans,
                "r1_column": cfg.r1_column,
                "r1_final_pass": r1_pass,
            },
        }

    manifest_path = Path(cfg.split_manifest) if cfg.split_manifest else None
    if manifest_path and manifest_path.is_file():
        val_ids: list[str] = json.loads(manifest_path.read_text(encoding="utf-8"))["val_ids"]
        for sid in val_ids:
            if not sid.startswith("deepmath_"):
                continue
            entry = make_entry(int(sid.split("_")[1]))
            if entry is not None:
                samples.append(entry)
            if len(samples) >= cfg.n_samples:
                break
        return samples

    rng = random.Random(cfg.seed)
    idxs = list(range(len(ds)))
    rng.shuffle(idxs)
    for idx in idxs:
        diff = ds[idx].get("difficulty")
        if diff is None or not (cfg.diff_min <= float(diff) <= cfg.diff_max):
            continue
        entry = make_entry(idx)
        if entry is not None:
            samples.append(entry)
        if len(samples) >= cfg.n_samples:
            break
    return samples


def slice_lookahead_excerpt(
    full_cot: str,
    tokenizer: AutoTokenizer,
    max_excerpt_tokens: int,
) -> tuple[str, int]:
    """Slice a clean prefix of a static CoT up to `max_excerpt_tokens`, ending on a clean boundary."""
    ids = tokenizer.encode(full_cot, add_special_tokens=False)
    if len(ids) <= max_excerpt_tokens:
        return full_cot, len(ids)

    raw_prefix = tokenizer.decode(ids[:max_excerpt_tokens], skip_special_tokens=True)
    # Trim the tail of the lookahead excerpt to the last clean boundary so the selector sees clean text.
    boundaries = find_clean_boundaries(raw_prefix)
    min_char = int(len(raw_prefix) * 0.75)
    for prio_floor in (2, 1, 0):
        for pos, prio in reversed(boundaries):
            if prio >= prio_floor and pos >= min_char:
                clipped = raw_prefix[:pos].rstrip()
                tok_cnt = len(tokenizer.encode(clipped, add_special_tokens=False))
                return clipped, tok_cnt
    clipped = raw_prefix.rstrip()
    return clipped, len(tokenizer.encode(clipped, add_special_tokens=False))


def _extract_reasoning(message: Any) -> str:
    """Read reasoning text from an OpenAI ChatCompletion message across vLLM field names."""
    for attr in ("reasoning", "reasoning_content"):
        val = getattr(message, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    extra = getattr(message, "model_extra", None) or {}
    for key in ("reasoning", "reasoning_content"):
        val = extra.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def call_chat_model(
    client: OpenAI,
    cfg: StaticPilotConfig,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    seed: int,
) -> tuple[str, str, int, bool]:
    """Invoke the drafter server via Chat Completions, preserving default sampling & reasoning_effort."""
    extra_body: dict[str, Any] = {}
    if cfg.drafter_top_k is not None:
        extra_body["top_k"] = cfg.drafter_top_k
    if cfg.reasoning_effort is not None:
        extra_body["chat_template_kwargs"] = {"reasoning_effort": cfg.reasoning_effort}

    resp = client.chat.completions.create(
        model=cfg.drafter_model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=max_tokens,
        temperature=cfg.drafter_temp,
        top_p=cfg.drafter_top_p,
        seed=seed,
        extra_body=extra_body or None,
    )
    choice = resp.choices[0]
    content = (choice.message.content or "").strip()
    reasoning = _extract_reasoning(choice.message)
    comp_tokens = int(resp.usage.completion_tokens) if (resp.usage and resp.usage.completion_tokens is not None) else 0
    truncated = choice.finish_reason == "length"
    return content, reasoning, comp_tokens, truncated


def select_first_cut(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: StaticPilotConfig,
    excerpt: str,
    seed: int,
) -> tuple[str, str, list[str], str, bool, str, str, int, bool]:
    """Mark `[CUT_k]` candidates inside `[first_pause_min, first_pause_max]` and ask the model to pick one."""
    marked_excerpt, candidates = build_cut_candidates(
        raw_text=excerpt,
        tokenizer=tokenizer,
        min_tokens=cfg.first_pause_min,
        max_tokens=cfg.first_pause_max,
    )
    labels = [c[0] for c in candidates]
    if not candidates:
        return excerpt.strip(), marked_excerpt, [], "no_candidates", True, "", "", 0, False

    if len(candidates) == 1:
        label, pos, _ = candidates[0]
        return excerpt[:pos].rstrip(), marked_excerpt, labels, label, False, label, "", 0, False

    cand_map = {label: pos for label, pos, _ in candidates}
    user_msg = (
        "## Current Draft (before step 1)\n(empty — no draft written yet)\n\n"
        f"## Candidate Reasoning Excerpt (step 1)\n{marked_excerpt}\n\n"
        f"Allowed outputs: {', '.join(labels)}\n"
        "Choose the single best cut point and output ONLY its label."
    )
    raw_choice, sel_reasoning, sel_toks, sel_trunc = call_chat_model(
        client=client,
        cfg=cfg,
        system_prompt=BREAKPOINT_SELECTOR_SYSTEM,
        user_prompt=user_msg,
        max_tokens=cfg.selector_max_tokens,
        seed=seed,
    )
    match = re.search(r"\b(CUT_\d+)\b", raw_choice)
    picked = match.group(1) if match else ""
    if picked in cand_map:
        return (
            excerpt[: cand_map[picked]].rstrip(),
            marked_excerpt,
            labels,
            picked,
            False,
            raw_choice,
            sel_reasoning,
            sel_toks,
            sel_trunc,
        )

    fb_label, fb_pos, _ = candidates[len(candidates) // 2]
    return (
        excerpt[:fb_pos].rstrip(),
        marked_excerpt,
        labels,
        f"{fb_label}(fallback)",
        True,
        raw_choice,
        sel_reasoning,
        sel_toks,
        sel_trunc,
    )


def draft_first_segment_with_x(
    client: OpenAI,
    cfg: StaticPilotConfig,
    question: str,
    first_segment: str,
    seed: int,
) -> tuple[str, str, bool, str, int, bool]:
    """Run the domain-agnostic intermediate drafter (`with_x`) on `(question, empty draft, first_segment)`."""
    user_msg = (
        f"## Original Request\n{question}\n\n"
        "## Current Draft\n(empty — no draft written yet)\n\n"
        f"## New Reasoning\n{first_segment}\n\n"
        "Update the working draft strictly from Current Draft and New Reasoning without solving ahead, "
        "independently checking/fixing errors, or using `[TBD]` tags (or output `NO_CHANGE` if nothing substantive changed)."
    )
    raw_text, reasoning, comp_toks, truncated = call_chat_model(
        client=client,
        cfg=cfg,
        system_prompt=DRAFTER_INTERMEDIATE_SYSTEM,
        user_prompt=user_msg,
        max_tokens=cfg.drafter_max_tokens,
        seed=seed,
    )
    cleaned = clean_draft_output(raw_text)
    is_no_change = cleaned.strip().upper() == "NO_CHANGE" or not cleaned.strip()
    effective = "" if is_no_change else cleaned
    return cleaned, effective, is_no_change, reasoning, comp_toks, truncated


def process_single_sample(
    sample: dict[str, Any],
    sample_idx: int,
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: StaticPilotConfig,
) -> SampleResult:
    """Cut the first segment of one static R1 trace and run the `with_x` drafter on it."""
    t0 = time.time()
    full_cot = sample["r1_cot"]
    full_cot_toks = len(tokenizer.encode(full_cot, add_special_tokens=False))
    full_cot_words = len(full_cot.split())
    base_seed = cfg.seed + sample_idx * 1000

    # 1. Extract bounded lookahead excerpt and let the drafter model choose the first `[CUT_k]`.
    if full_cot_toks <= cfg.first_pause_max:
        excerpt, excerpt_toks = full_cot, full_cot_toks
        first_seg, marked_excerpt, labels = full_cot, full_cot, []
        cut_label, used_fb = "full_trace", False
        sel_raw, sel_reason, sel_toks, sel_trunc = "", "", 0, False
    else:
        excerpt, excerpt_toks = slice_lookahead_excerpt(
            full_cot=full_cot,
            tokenizer=tokenizer,
            max_excerpt_tokens=cfg.first_pause_max + cfg.lookahead_buffer,
        )
        (
            first_seg,
            marked_excerpt,
            labels,
            cut_label,
            used_fb,
            sel_raw,
            sel_reason,
            sel_toks,
            sel_trunc,
        ) = select_first_cut(
            client=client,
            tokenizer=tokenizer,
            cfg=cfg,
            excerpt=excerpt,
            seed=base_seed + 1,
        )

    seg_toks = len(tokenizer.encode(first_seg, add_special_tokens=False)) if first_seg else 0
    seg_words = len(first_seg.split())

    # 2. Run the domain-agnostic intermediate drafter (`with_x`) on this first cut segment.
    draft_raw, draft_eff, is_nc, d_reason, d_toks, d_trunc = draft_first_segment_with_x(
        client=client,
        cfg=cfg,
        question=sample["question"],
        first_segment=first_seg,
        seed=base_seed + 100,
    )

    return SampleResult(
        sample_id=sample["sample_id"],
        question=sample["question"],
        metadata=sample["metadata"],
        full_cot_tokens=full_cot_toks,
        full_cot_words=full_cot_words,
        excerpt_tokens=excerpt_toks,
        candidate_labels=labels,
        marked_excerpt=marked_excerpt,
        cut_label=cut_label,
        cut_used_fallback=used_fb,
        selector_raw=sel_raw,
        selector_reasoning=sel_reason,
        selector_completion_tokens=sel_toks,
        selector_truncated=sel_trunc,
        first_segment_cot=first_seg,
        first_segment_tokens=seg_toks,
        first_segment_words=seg_words,
        draft_raw=draft_raw,
        draft_effective=draft_eff,
        draft_is_no_change=is_nc,
        draft_words=len(draft_eff.split()),
        draft_has_tbd=draft_is_incomplete(draft_eff),
        drafter_reasoning=d_reason,
        drafter_reasoning_words=len(d_reason.split()),
        drafter_completion_tokens=d_toks,
        drafter_truncated=d_trunc,
        elapsed_sec=round(time.time() - t0, 1),
    )


def build_summary(results: list[SampleResult], cfg: StaticPilotConfig, wall_sec: float) -> dict[str, Any]:
    """Compute aggregate diagnostics over cut selection and first-segment `with_x` drafting."""
    n = max(1, len(results))
    non_nc = [r for r in results if not r.draft_is_no_change]
    return {
        "drafter_model": cfg.drafter_model,
        "reasoning_effort": cfg.reasoning_effort,
        "sampling": {
            "temperature": cfg.drafter_temp,
            "top_p": cfg.drafter_top_p,
            "top_k": cfg.drafter_top_k,
        },
        "arm": "with_x",
        "segment": "first_only",
        "n_samples": len(results),
        "r1_final_pass_rate": round(sum(bool(r.metadata.get("r1_final_pass")) for r in results) / n, 3),
        "cut_fallback_rate": round(sum(r.cut_used_fallback for r in results) / n, 3),
        "selector_truncated_rate": round(sum(r.selector_truncated for r in results) / n, 3),
        "mean_selector_completion_tokens": round(sum(r.selector_completion_tokens for r in results) / n, 1),
        "mean_first_segment_tokens": round(sum(r.first_segment_tokens for r in results) / n, 1),
        "mean_first_segment_words": round(sum(r.first_segment_words for r in results) / n, 1),
        "no_change_rate": round(sum(r.draft_is_no_change for r in results) / n, 3),
        "tbd_leak_rate": round(sum(r.draft_has_tbd for r in results) / n, 3),
        "drafter_truncated_rate": round(sum(r.drafter_truncated for r in results) / n, 3),
        "mean_draft_words_all": round(sum(r.draft_words for r in results) / n, 1),
        "mean_draft_words_non_nc": round(sum(r.draft_words for r in non_nc) / max(1, len(non_nc)), 1),
        "mean_drafter_reasoning_words": round(sum(r.drafter_reasoning_words for r in results) / n, 1),
        "mean_drafter_completion_tokens": round(sum(r.drafter_completion_tokens for r in results) / n, 1),
        "wall_sec": round(wall_sec, 1),
    }


def render_markdown_report(
    results: list[SampleResult],
    summary: dict[str, Any],
    cfg: StaticPilotConfig,
) -> str:
    """Render a readable Markdown report for manual inspection of every cut and first draft."""
    lines: list[str] = [
        f"# Static R1 First-Segment Drafter Pilot (`{cfg.drafter_model}`, `with_x`)",
        "",
        f"- **Model:** `{cfg.drafter_model}` | **Reasoning effort:** `{cfg.reasoning_effort}` | "
        f"**Sampling:** `T={cfg.drafter_temp}, top_p={cfg.drafter_top_p}, top_k={cfg.drafter_top_k}` | "
        f"**Window:** `[{cfg.first_pause_min}, {cfg.first_pause_max}]` tok (+`{cfg.lookahead_buffer}` lookahead)",
        "",
        "## Aggregate Summary",
        "",
        "```json",
        json.dumps(summary, indent=2),
        "```",
        "",
        "## Per-Sample Overview",
        "",
        "| Sample ID | Diff | Cut | Seg (tok/w) | Sel Tok | Draft Words | Drafter Tok (Reason w) | Flags | Time (s) |",
        "| :--- | :---: | :---: | :---: | ---: | ---: | :---: | :---: | ---: |",
    ]
    for r in results:
        flags = []
        if r.cut_used_fallback:
            flags.append("CUT_FB")
        if r.selector_truncated:
            flags.append("SEL_TRUNC")
        if r.draft_is_no_change:
            flags.append("NO_CHANGE")
        if r.draft_has_tbd:
            flags.append("TBD")
        if r.drafter_truncated:
            flags.append("DRAFT_TRUNC")
        flag_str = ", ".join(flags) if flags else "ok"
        lines.append(
            f"| `{r.sample_id}` | {r.metadata.get('difficulty')} | `{r.cut_label}` | "
            f"{r.first_segment_tokens} / {r.first_segment_words}w | {r.selector_completion_tokens} | "
            f"{'NC' if r.draft_is_no_change else f'{r.draft_words}w'} | "
            f"{r.drafter_completion_tokens} ({r.drafter_reasoning_words}w) | {flag_str} | {r.elapsed_sec} |"
        )

    for r in results:
        nc_tag = " **[NO_CHANGE]**" if r.draft_is_no_change else ""
        tbd_tag = " **[TBD_LEAK]**" if r.draft_has_tbd else ""
        trunc_tag = " **[TRUNCATED]**" if r.drafter_truncated else ""
        lines.extend(
            [
                "",
                "---",
                "",
                f"## `{r.sample_id}` *(diff={r.metadata.get('difficulty')}, cut=`{r.cut_label}`, full R1 CoT={r.full_cot_words}w)*",
                "",
                f"**Metadata:** `{json.dumps(r.metadata, ensure_ascii=False)}`",
                "",
                "### Request (`x`)",
                "",
                r.question,
                "",
                f"### Cut First Segment `c_1` *({r.first_segment_tokens} tok / {r.first_segment_words}w)*",
                "",
                "```text",
                r.first_segment_cot,
                "```",
                "",
                f"### Drafter `with_x` Output `D_1` — {r.draft_words}w *(completion={r.drafter_completion_tokens} tok, reasoning={r.drafter_reasoning_words}w)*{nc_tag}{tbd_tag}{trunc_tag}",
                "",
                "> " + (r.draft_raw or "(empty)").replace("\n", "\n> "),
                "",
            ]
        )
        if r.drafter_reasoning:
            lines.extend(
                [
                    "<details>",
                    f"<summary>Drafter private reasoning ({r.drafter_reasoning_words}w)</summary>",
                    "",
                    "```text",
                    r.drafter_reasoning,
                    "```",
                    "",
                    "</details>",
                    "",
                ]
            )
        lines.extend(
            [
                "<details>",
                f"<summary>Cut selector details (picked={r.cut_label}, raw={r.selector_raw!r}, {r.selector_completion_tokens} tok)</summary>",
                "",
                "**Marked lookahead excerpt:**",
                "",
                "```text",
                r.marked_excerpt,
                "```",
                "",
                "**Selector reasoning:**",
                "",
                "```text",
                r.selector_reasoning or "(none)",
                "```",
                "",
                "</details>",
            ]
        )

    return "\n".join(lines) + "\n"


def main() -> None:
    """Load static R1 traces, cut the first segment, run `with_x` drafting, and save reports."""
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "config.json").write_text(json.dumps(asdict(cfg), indent=2) + "\n", encoding="utf-8")

    # 1. Load held-out DeepMath problems and their static DeepSeek-R1 CoTs (main thread for math_verify).
    samples = load_deepmath_r1_samples(cfg)
    tokenizer = AutoTokenizer.from_pretrained(cfg.drafter_model)
    http_client = httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0))
    client = OpenAI(base_url=cfg.drafter_base_url, api_key=cfg.api_key, http_client=http_client)

    print(
        f"Running static first-segment drafter pilot: {len(samples)} DeepMath R1 traces, "
        f"model={cfg.drafter_model}, effort={cfg.reasoning_effort}, "
        f"T={cfg.drafter_temp}, top_p={cfg.drafter_top_p}, top_k={cfg.drafter_top_k}",
        flush=True,
    )

    # 2. Cut the first segment and draft (`with_x`) in parallel across traces.
    t_start = time.time()
    results_by_idx: dict[int, SampleResult] = {}
    with ThreadPoolExecutor(max_workers=max(1, cfg.workers)) as pool:
        futs = {
            pool.submit(process_single_sample, sample, idx, client, tokenizer, cfg): (idx, sample["sample_id"])
            for idx, sample in enumerate(samples)
        }
        for fut in as_completed(futs):
            idx, sid = futs[fut]
            res = fut.result()
            results_by_idx[idx] = res
            print(
                f"  [{len(results_by_idx)}/{len(samples)}] {sid}: cut={res.cut_label} "
                f"({res.first_segment_tokens} tok) -> draft={res.draft_words}w "
                f"(nc={res.draft_is_no_change}, trunc={res.drafter_truncated}, {res.elapsed_sec}s)",
                flush=True,
            )

    results = [results_by_idx[i] for i in range(len(samples))]

    # 3. Persist JSONL traces, aggregate summary, and readable Markdown report.
    summary = build_summary(results, cfg, time.time() - t_start)
    with (out_dir / "traces.jsonl").open("w", encoding="utf-8") as fout:
        for res in results:
            fout.write(json.dumps(asdict(res), ensure_ascii=False) + "\n")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out_dir / "pilot_report.md").write_text(render_markdown_report(results, summary, cfg), encoding="utf-8")

    print("\n=== STATIC FIRST-SEGMENT DRAFTER SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved report to {out_dir / 'pilot_report.md'}")


if __name__ == "__main__":
    main()
