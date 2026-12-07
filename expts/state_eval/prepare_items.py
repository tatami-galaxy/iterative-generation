#!/usr/bin/env python3
"""Prepare paired draft and raw-CoT items for the State Card comprehension experiment.

High-level workflow (see `main()`):
1. Load the 500-problem 16k eval traces for untouched `MiniCPM5-2B-SFT` (`std`) and the
   3 SFT checkpoints (`sft_500`, `sft_1k`, `sft_nosys`), plus each SFT run's Qwen
   faithfulness audit.
2. Select `num_problems` (default 100) via proportional stratified sampling across
   `(std CoT length bucket, std outcome)` and save `selected_problems.json`.
3. Extract paired `(sft_draft, sft_cot)` milestone items from each SFT checkpoint using
   exact cumulative CoT prefixes up to each synced draft (attaching audit faithfulness flags).
4. Segment each selected `std` raw CoT into `K` progressive cumulative milestones (matching
   the problem's median SFT draft count) using `Qwen/Qwen3.8-27B` over clean paragraph/sentence
   boundaries (`find_clean_boundaries`).
5. Write `items.jsonl`, `std_segments.jsonl`, `prep_summary.json`, and `prep_preview.md`.

Example:
    uv run python -m expts.state_eval.prepare_items \
        --base-url http://127.0.0.1:8019/v1 \
        --model Qwen/Qwen3.8-27B \
        --num-problems 100 \
        --out-dir /data/ujan/iterative-generation/outputs/state_eval/pilot100
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import random
import re
from statistics import median
import time
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer

from utils.draft_faith.audit_faithfulness import extract_transitions
from utils.trace_utils import find_clean_boundaries

from .prompts import (
    _extract_json_dict,
    build_cot_segmenter_prompt,
    build_segmenter_json_schema,
)


DEFAULT_STD_TRACES = (
    "/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT/eval/"
    "MiniCPM5-2B-SFT_standard_val500_t16384_s42/eval_traces.jsonl"
)

DEFAULT_SFT_EVAL_DIRS: dict[str, str] = {
    "sft_500": "/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT/eval/final_val500_t16384_s42",
    "sft_1k": "/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-1k/eval/final_val500_t16384_s42",
    "sft_nosys": "/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-no-sysprompt/eval/final_nosys_val500_t16384_s42",
}


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for item preparation and standard-CoT segmentation."""
    parser = argparse.ArgumentParser(description="Build paired draft and raw-CoT items for state-card eval.")
    parser.add_argument("--std-traces", default=DEFAULT_STD_TRACES, help="Path to untouched standard-CoT eval_traces.jsonl.")
    parser.add_argument(
        "--sft-sources",
        nargs="+",
        default=list(DEFAULT_SFT_EVAL_DIRS.keys()),
        choices=list(DEFAULT_SFT_EVAL_DIRS.keys()),
        help="Which SFT checkpoints to include (default: all 3).",
    )
    parser.add_argument(
        "--out-dir",
        default="/data/ujan/iterative-generation/outputs/state_eval/pilot100",
        help="Output directory for items.jsonl, manifests, and preview report.",
    )
    parser.add_argument("--num-problems", type=int, default=100, help="Number of problems to sample (0 = all 500).")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--base-url", default="http://127.0.0.1:8019/v1")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--model", default="Qwen/Qwen3.8-27B", help="Model used to choose std CoT cut points.")
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--max-markers", type=int, default=24, help="Max [CUT_k] candidates shown to the segmenter.")
    parser.add_argument("--resume", action="store_true", help="Reuse completed rows in std_segments.jsonl.")
    parser.add_argument(
        "--skip-std-llm",
        action="store_true",
        help="Use quantile-snapped clean boundaries instead of LLM segmentation (for dry-run/testing).",
    )
    return parser.parse_args()


def load_traces_by_id(path: Path) -> dict[str, dict[str, Any]]:
    """Load an `eval_traces.jsonl` file indexed by `sample_id`."""
    out: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8") as fin:
        for line in fin:
            if line.strip():
                rec = json.loads(line)
                out[rec["sample_id"]] = rec
    return out


def load_audit_verdicts(audit_jsonl: Path) -> dict[tuple[str, int], dict[str, Any]]:
    """Load Qwen faithfulness audit verdicts indexed by `(sample_id, draft_version)`."""
    if not audit_jsonl.is_file():
        return {}
    out: dict[tuple[str, int], dict[str, Any]] = {}
    with audit_jsonl.open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("parse_ok") and rec.get("verdict") is not None:
                out[(rec["sample_id"], int(rec["draft_version"]))] = rec["verdict"]
    return out


def extract_std_cot_text(trace: dict[str, Any]) -> str:
    """Extract raw `<think>` body from a standard-CoT rollout (before `</think>` if closed)."""
    raw = trace.get("assistant_trace", "")
    body = raw.partition("</think>")[0] if "</think>" in raw else raw
    body = re.sub(r"^\s*<think>\s*", "", body)
    body = re.sub(r"<\|im_end\|>|</s>", "", body)
    return body.strip()


def cot_length_bucket(words: int) -> str:
    """Assign a CoT word count to one of 4 stratification buckets."""
    if words < 800:
        return "short(<800w)"
    if words < 2000:
        return "med(800-2000w)"
    if words < 4000:
        return "long(2000-4000w)"
    return "xlong(>=4000w)"


def std_outcome_label(trace: dict[str, Any]) -> str:
    """Classify a standard-CoT rollout outcome for balanced stratification."""
    if trace.get("math_on_post"):
        return "pass"
    return "fail_done" if trace.get("clean_done") else "timeout"


def stratified_select_problems(
    std_by_id: dict[str, dict[str, Any]],
    shared_ids: list[str],
    num_problems: int,
    seed: int,
) -> tuple[list[str], dict[str, int]]:
    """Select `num_problems` proportionally across `(std_cot_length_bucket, std_outcome)` strata."""
    if num_problems <= 0 or num_problems >= len(shared_ids):
        selected = sorted(shared_ids)
    else:
        rng = random.Random(seed)
        buckets: dict[tuple[str, str], list[str]] = defaultdict(list)
        for sid in sorted(shared_ids):
            tr = std_by_id[sid]
            w = len(extract_std_cot_text(tr).split())
            buckets[(cot_length_bucket(w), std_outcome_label(tr))].append(sid)

        total = len(shared_ids)
        alloc: dict[tuple[str, str], int] = {}
        for key, sids in buckets.items():
            rng.shuffle(sids)
            alloc[key] = max(1, round(num_problems * len(sids) / total))

        diff = sum(alloc.values()) - num_problems
        for key in sorted(buckets, key=lambda k: len(buckets[k]), reverse=True):
            if diff == 0:
                break
            if diff > 0 and alloc[key] > 1:
                alloc[key] -= 1
                diff -= 1
            elif diff < 0 and alloc[key] < len(buckets[key]):
                alloc[key] += 1
                diff += 1

        selected = []
        for key in sorted(buckets):
            selected.extend(buckets[key][: alloc[key]])
        selected.sort()

    strata_counts: Counter[str] = Counter()
    for sid in selected:
        tr = std_by_id[sid]
        w = len(extract_std_cot_text(tr).split())
        strata_counts[f"{cot_length_bucket(w)} | {std_outcome_label(tr)}"] += 1
    return selected, dict(sorted(strata_counts.items()))


def choose_target_milestones(
    sid: str,
    cot_words: int,
    sft_by_source: dict[str, dict[str, dict[str, Any]]],
) -> int:
    """Pick target cumulative milestone count `K` for a standard CoT, matching SFT draft granularity."""
    draft_counts = [
        int(traces[sid].get("num_drafts", len(traces[sid].get("drafts", []))))
        for traces in sft_by_source.values()
        if sid in traces and int(traces[sid].get("num_drafts", len(traces[sid].get("drafts", [])))) > 0
    ]
    k = round(median(draft_counts)) if draft_counts else 3
    k = max(2, min(5, k))
    if cot_words < 120:
        return 1
    if cot_words < 260:
        return min(k, 2)
    return k


def build_full_cot_cut_candidates(
    cot_text: str,
    max_markers: int = 24,
) -> tuple[str, list[tuple[str, int]]]:
    """Insert up to `max_markers` math-safe `[CUT_i]` markers across interior `[10%, 92%]` of `cot_text`."""
    n_chars = len(cot_text)
    if n_chars == 0:
        return cot_text, []

    boundaries = find_clean_boundaries(cot_text)
    lo, hi = int(n_chars * 0.08), int(n_chars * 0.93)
    interior = [(pos, prio) for pos, prio in boundaries if lo <= pos <= hi]
    if not interior:
        interior = [(pos, prio) for pos, prio in boundaries if 0 < pos < n_chars]
    if not interior:
        return cot_text, []

    # Prefer paragraph breaks when there are plenty, then line breaks, then sentences.
    for prio_floor in (2, 1, 0):
        subset = [b for b in interior if b[1] >= prio_floor]
        if len(subset) >= min(max_markers, 8):
            interior = subset
            break

    # Thin to at most `max_markers` evenly spaced positions, favoring higher priority inside each bin.
    if len(interior) > max_markers:
        bins = max_markers
        chosen: list[tuple[int, int]] = []
        for i in range(bins):
            start_i = int(i * len(interior) / bins)
            end_i = max(start_i + 1, int((i + 1) * len(interior) / bins))
            best = max(interior[start_i:end_i], key=lambda item: (item[1], -abs(item[0] - (lo + (hi - lo) * (i + 0.5) / bins))))
            if not chosen or best[0] > chosen[-1][0]:
                chosen.append(best)
        interior = chosen

    candidates = [(f"CUT_{i}", pos) for i, (pos, _) in enumerate(interior, 1)]
    marked = cot_text
    for label, pos in reversed(candidates):
        marked = f"{marked[:pos]} [{label}]{marked[pos:]}"
    return marked, candidates


def select_quantile_cuts(candidates: list[tuple[str, int]], num_cuts: int) -> list[str]:
    """Deterministic fallback: pick `num_cuts` evenly spaced candidate labels."""
    m = len(candidates)
    if num_cuts <= 0 or m == 0:
        return []
    if num_cuts >= m:
        return [label for label, _ in candidates]
    idxs = [round((i + 1) * (m - 1) / (num_cuts + 1)) for i in range(num_cuts)]
    # Guarantee strictly increasing indices.
    unique: list[int] = []
    for idx in idxs:
        val = max(idx, unique[-1] + 1) if unique else idx
        val = min(val, m - 1)
        if not unique or val > unique[-1]:
            unique.append(val)
    while len(unique) < num_cuts:
        for idx in range(m):
            if idx not in unique:
                unique.append(idx)
                unique.sort()
                break
    return [candidates[i][0] for i in unique[:num_cuts]]


def segment_one_std_cot(
    client: OpenAI | None,
    tokenizer: AutoTokenizer | None,
    model: str,
    trace: dict[str, Any],
    target_k: int,
    max_markers: int,
    max_model_len: int,
    skip_llm: bool,
    seed: int,
) -> dict[str, Any]:
    """Choose `target_k - 1` clean interior cut points for one standard CoT rollout."""
    sid = trace["sample_id"]
    cot_text = extract_std_cot_text(trace)
    marked_cot, candidates = build_full_cot_cut_candidates(cot_text, max_markers=max_markers)
    num_cuts = min(max(0, target_k - 1), len(candidates))

    if num_cuts == 0:
        return {
            "sample_id": sid,
            "target_k": target_k,
            "actual_k": 1,
            "cut_method": "single_milestone",
            "cut_labels": [],
            "cut_positions": [],
            "cot_words": len(cot_text.split()),
        }

    cand_map = dict(candidates)
    cand_order = {label: i for i, (label, _) in enumerate(candidates)}

    if skip_llm or client is None or tokenizer is None:
        labels = select_quantile_cuts(candidates, num_cuts)
        return {
            "sample_id": sid,
            "target_k": target_k,
            "actual_k": len(labels) + 1,
            "cut_method": "quantile_no_llm",
            "cut_labels": labels,
            "cut_positions": [cand_map[lb] for lb in labels],
            "cot_words": len(cot_text.split()),
        }

    valid_labels = [lb for lb, _ in candidates]
    prompt = build_cot_segmenter_prompt(tokenizer, trace["question"], marked_cot, valid_labels, num_cuts)
    prompt_ids = tokenizer.encode(prompt, add_special_tokens=False)

    # Fall back cleanly if an extreme CoT exceeds the vLLM server context limit.
    if len(prompt_ids) + 192 > max_model_len:
        labels = select_quantile_cuts(candidates, num_cuts)
        return {
            "sample_id": sid,
            "target_k": target_k,
            "actual_k": len(labels) + 1,
            "cut_method": "fallback_too_long",
            "cut_labels": labels,
            "cut_positions": [cand_map[lb] for lb in labels],
            "cot_words": len(cot_text.split()),
        }

    resp = client.completions.create(
        model=model,
        prompt=prompt_ids,
        max_tokens=128,
        temperature=0.0,
        stop=["<|im_end|>", "</s>"],
        seed=seed,
        extra_body={"structured_outputs": {"json": build_segmenter_json_schema(valid_labels, num_cuts)}},
    )
    raw = (resp.choices[0].text or "").strip()
    obj = _extract_json_dict(raw)
    raw_cuts = obj.get("cuts", []) if isinstance(obj, dict) else []

    cleaned = sorted({lb for lb in raw_cuts if lb in cand_map}, key=lambda lb: cand_order[lb])
    if len(cleaned) == num_cuts:
        method = "qwen"
        labels = cleaned
    elif cleaned:
        method = "qwen_repaired"
        fallback = select_quantile_cuts(candidates, num_cuts)
        for fb in fallback:
            if len(cleaned) >= num_cuts:
                break
            if fb not in cleaned:
                cleaned.append(fb)
        labels = sorted(cleaned, key=lambda lb: cand_order[lb])[:num_cuts]
    else:
        method = "fallback_parse"
        labels = select_quantile_cuts(candidates, num_cuts)

    return {
        "sample_id": sid,
        "target_k": target_k,
        "actual_k": len(labels) + 1,
        "cut_method": method,
        "cut_labels": labels,
        "cut_positions": [cand_map[lb] for lb in labels],
        "cot_words": len(cot_text.split()),
    }


def build_sft_items(
    selected_ids: list[str],
    sft_by_source: dict[str, dict[str, dict[str, Any]]],
    audits_by_source: dict[str, dict[tuple[str, int], dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Build paired `sft_draft` and `sft_cot` items from all selected SFT checkpoints."""
    items: list[dict[str, Any]] = []
    for source, traces in sft_by_source.items():
        audits = audits_by_source.get(source, {})
        for sid in selected_ids:
            trace = traces[sid]
            transitions = extract_transitions(trace, grounding_mode="cumulative")
            num_drafts = len(transitions)
            for tr in transitions:
                verdict = audits.get((sid, tr.draft_version))
                draft_faithful: bool | None = None
                draft_strict_faithful: bool | None = None
                if verdict is not None:
                    draft_faithful = (
                        verdict["solved_ahead"] != "major"
                        and not verdict["contradicts_thoughts"]
                        and not verdict["style_leak"]
                    )
                    draft_strict_faithful = (
                        verdict["solved_ahead"] == "none"
                        and not verdict["contradicts_thoughts"]
                        and not verdict["dropped_settled_work"]
                        and not verdict["style_leak"]
                    )

                shared_meta = {
                    "sample_id": sid,
                    "source": source,
                    "question": trace["question"],
                    "difficulty": trace.get("difficulty"),
                    "milestone_idx": tr.draft_version,
                    "num_milestones": num_drafts,
                    "is_final": tr.draft_version == num_drafts,
                    "trace_math_pass": bool(trace.get("math_on_draft", False)),
                    "trace_clean_done": bool(trace.get("clean_done", False)),
                    "trace_hit_budget": bool(trace.get("hit_budget", False)),
                    "draft_faithful": draft_faithful,
                    "draft_strict_faithful": draft_strict_faithful,
                    "audit_verdict": verdict,
                }

                # Arm 1: Synced draft D_v.
                draft_text = tr.new_draft.strip()
                items.append(
                    {
                        "item_id": f"{source}__draft__{sid}__v{tr.draft_version}",
                        "pair_id": f"{source}__{sid}__v{tr.draft_version}",
                        "arm": "sft_draft",
                        "text": draft_text,
                        "word_count": len(draft_text.split()),
                        **shared_meta,
                    }
                )

                # Arm 2: Same-trace stripped cumulative CoT prefix C_{<=v}.
                cot_text = tr.grounding_thoughts.strip()
                if cot_text:
                    items.append(
                        {
                            "item_id": f"{source}__cot__{sid}__v{tr.draft_version}",
                            "pair_id": f"{source}__{sid}__v{tr.draft_version}",
                            "arm": "sft_cot",
                            "text": cot_text,
                            "word_count": len(cot_text.split()),
                            **shared_meta,
                        }
                    )
    return items


def build_std_items(
    selected_ids: list[str],
    std_by_id: dict[str, dict[str, Any]],
    seg_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Expand segmented standard-CoT cut positions into cumulative `std_cot` milestone items."""
    items: list[dict[str, Any]] = []
    for sid in selected_ids:
        trace = std_by_id[sid]
        seg = seg_by_id[sid]
        cot_text = extract_std_cot_text(trace)
        positions: list[int] = list(seg["cut_positions"]) + [len(cot_text)]
        labels: list[str] = list(seg["cut_labels"]) + ["END"]
        num_milestones = len(positions)

        for idx, (pos, cut_label) in enumerate(zip(positions, labels, strict=True), 1):
            prefix = cot_text[:pos].rstrip()
            if not prefix:
                continue
            items.append(
                {
                    "item_id": f"std__cot__{sid}__v{idx}",
                    "pair_id": None,
                    "arm": "std_cot",
                    "source": "std",
                    "sample_id": sid,
                    "question": trace["question"],
                    "difficulty": trace.get("difficulty"),
                    "milestone_idx": idx,
                    "num_milestones": num_milestones,
                    "is_final": idx == num_milestones,
                    "cut_label": cut_label,
                    "cut_method": seg["cut_method"],
                    "frac_of_cot": round(len(prefix) / max(1, len(cot_text)), 3),
                    "trace_math_pass": bool(trace.get("math_on_post", False)),
                    "trace_clean_done": bool(trace.get("clean_done", False)),
                    "trace_hit_budget": bool(trace.get("hit_budget", False)),
                    "draft_faithful": None,
                    "draft_strict_faithful": None,
                    "audit_verdict": None,
                    "text": prefix,
                    "word_count": len(prefix.split()),
                }
            )
    return items


def summarize_items(
    items: list[dict[str, Any]],
    strata_counts: dict[str, int],
    seg_records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute item counts, word-length quantiles, and segmentation breakdown."""
    def quantiles(vals: list[int]) -> dict[str, float]:
        if not vals:
            return {}
        s = sorted(vals)
        n = len(s)
        return {
            "n": n,
            "mean": round(sum(s) / n, 1),
            "p25": s[n // 4],
            "p50": s[n // 2],
            "p75": s[(3 * n) // 4],
            "p90": s[int(n * 0.9)],
            "max": s[-1],
        }

    by_arm = {
        arm: quantiles([it["word_count"] for it in items if it["arm"] == arm])
        for arm in ("sft_draft", "sft_cot", "std_cot")
    }
    by_source_arm: dict[str, dict[str, float]] = {}
    for key in sorted({f"{it['source']}:{it['arm']}" for it in items}):
        src, arm = key.split(":")
        by_source_arm[key] = quantiles([it["word_count"] for it in items if it["source"] == src and it["arm"] == arm])

    return {
        "total_items": len(items),
        "selected_strata": strata_counts,
        "std_cut_methods": dict(sorted(Counter(r["cut_method"] for r in seg_records).items())),
        "std_actual_k_dist": dict(sorted(Counter(r["actual_k"] for r in seg_records).items())),
        "word_counts_by_arm": by_arm,
        "word_counts_by_source_arm": by_source_arm,
    }


def render_preview_markdown(
    selected_ids: list[str],
    items: list[dict[str, Any]],
    summary: dict[str, Any],
    preview_n: int = 8,
) -> str:
    """Render a compact Markdown preview to visually sanity-check segmented std CoTs vs drafts."""
    lines = [
        "# State-Card Pilot Dataset Preview",
        "",
        f"- **Selected problems:** {len(selected_ids)}",
        f"- **Total items:** {summary['total_items']}",
        f"- **Std CoT cut methods:** `{summary['std_cut_methods']}`",
        f"- **Std CoT milestone count dist:** `{summary['std_actual_k_dist']}`",
        "",
        "## Word Counts by Arm",
        "",
        "| Arm | N | Mean | p25 | p50 | p75 | p90 | Max |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm, st in summary["word_counts_by_arm"].items():
        if not st:
            continue
        lines.append(
            f"| `{arm}` | {st['n']} | {st['mean']} | {st['p25']} | {st['p50']} | {st['p75']} | {st['p90']} | {st['max']} |"
        )

    by_sid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        by_sid[it["sample_id"]].append(it)

    lines.extend(["", f"## Sampled Segmentation Previews (first {min(preview_n, len(selected_ids))})", ""])
    for sid in selected_ids[:preview_n]:
        std_its = [it for it in by_sid[sid] if it["arm"] == "std_cot"]
        nosys_drafts = [it for it in by_sid[sid] if it["source"] == "sft_nosys" and it["arm"] == "sft_draft"]
        q = std_its[0]["question"] if std_its else ""
        lines.extend([f"### `{sid}`", "", f"**Question:** {q[:400]}", ""])
        lines.append(
            f"- **std_cot milestones ({len(std_its)}):** "
            + " → ".join(f"v{it['milestone_idx']} ({it['word_count']}w, {int(it['frac_of_cot']*100)}%, {it['cut_label']})" for it in std_its)
        )
        lines.append(
            f"- **sft_nosys drafts ({len(nosys_drafts)}):** "
            + " → ".join(f"v{it['milestone_idx']} ({it['word_count']}w)" for it in nosys_drafts)
        )
        for it in std_its[:-1]:
            tail = it["text"][-260:].replace("\n", " ")
            lines.append(f"  - `std_cot` cut v{it['milestone_idx']} ends with: `...{tail}`")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    """Select 100 stratified problems, segment std CoTs, and export unified items.jsonl."""
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Load untouched standard-CoT traces and all requested SFT eval traces + faithfulness audits.
    std_by_id = load_traces_by_id(Path(args.std_traces))
    sft_by_source: dict[str, dict[str, dict[str, Any]]] = {}
    audits_by_source: dict[str, dict[tuple[str, int], dict[str, Any]]] = {}
    for src in args.sft_sources:
        eval_dir = Path(DEFAULT_SFT_EVAL_DIRS[src])
        sft_by_source[src] = load_traces_by_id(eval_dir / "eval_traces.jsonl")
        audits_by_source[src] = load_audit_verdicts(eval_dir / "audit_qwen3.8_27b" / "audit_transitions.jsonl")

    shared_ids = sorted(set(std_by_id).intersection(*(set(tr) for tr in sft_by_source.values())))

    # 2. Sample stratified problems and persist manifest.
    selected_ids, strata_counts = stratified_select_problems(std_by_id, shared_ids, args.num_problems, args.seed)
    manifest = {
        "config": vars(args),
        "num_selected": len(selected_ids),
        "strata_counts": strata_counts,
        "sample_ids": selected_ids,
    }
    (out_dir / "selected_problems.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Selected {len(selected_ids)} problems across {len(strata_counts)} strata.", flush=True)

    # 3. Segment standard CoTs into cumulative milestone prefixes (resumable).
    seg_path = out_dir / "std_segments.jsonl"
    seg_by_id: dict[str, dict[str, Any]] = {}
    if args.resume and seg_path.is_file():
        for line in seg_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                seg_by_id[rec["sample_id"]] = rec
        print(f"Resumed {len(seg_by_id)}/{len(selected_ids)} segmented std CoTs.", flush=True)

    pending_sids = [sid for sid in selected_ids if sid not in seg_by_id]
    if pending_sids:
        t0 = time.time()
        tokenizer = None if args.skip_std_llm else AutoTokenizer.from_pretrained(args.model)
        client = None
        if not args.skip_std_llm:
            http_client = httpx.Client(
                limits=httpx.Limits(max_connections=max(64, args.workers * 2), max_keepalive_connections=args.workers),
                timeout=300.0,
            )
            client = OpenAI(base_url=args.base_url, api_key=args.api_key, http_client=http_client, max_retries=3)

        mode = "a" if (args.resume and seg_path.is_file()) else "w"
        with seg_path.open(mode, encoding="utf-8") as fout:
            workers = 1 if args.skip_std_llm else max(1, min(args.workers, len(pending_sids)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_to_sid = {}
                for idx, sid in enumerate(pending_sids):
                    cot_words = len(extract_std_cot_text(std_by_id[sid]).split())
                    target_k = choose_target_milestones(sid, cot_words, sft_by_source)
                    fut = pool.submit(
                        segment_one_std_cot,
                        client,
                        tokenizer,
                        args.model,
                        std_by_id[sid],
                        target_k,
                        args.max_markers,
                        args.max_model_len,
                        args.skip_std_llm,
                        args.seed + idx * 13,
                    )
                    fut_to_sid[fut] = sid

                done = 0
                for fut in as_completed(fut_to_sid):
                    rec = fut.result()
                    seg_by_id[rec["sample_id"]] = rec
                    fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fout.flush()
                    done += 1
                    if done % 25 == 0 or done == len(pending_sids):
                        print(f"  Segmented {done}/{len(pending_sids)} std CoTs ({time.time() - t0:.1f}s)", flush=True)

    # 4. Build unified items.jsonl across `sft_draft`, `sft_cot`, and `std_cot`.
    sft_items = build_sft_items(selected_ids, sft_by_source, audits_by_source)
    std_items = build_std_items(selected_ids, std_by_id, seg_by_id)
    all_items = sft_items + std_items

    items_path = out_dir / "items.jsonl"
    with items_path.open("w", encoding="utf-8") as fout:
        for it in all_items:
            fout.write(json.dumps(it, ensure_ascii=False) + "\n")

    # 5. Write summary JSON and human-readable preview Markdown.
    seg_records = [seg_by_id[sid] for sid in selected_ids]
    summary = summarize_items(all_items, strata_counts, seg_records)
    (out_dir / "prep_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out_dir / "prep_preview.md").write_text(render_preview_markdown(selected_ids, all_items, summary), encoding="utf-8")

    print(json.dumps(summary, indent=2))
    print(f"Wrote {len(all_items)} items to {items_path}")


if __name__ == "__main__":
    main()
