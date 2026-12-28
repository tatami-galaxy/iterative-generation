#!/usr/bin/env python3
"""Filter SFT traces for validity, quality, optional prompt-reference leakage, and deduplication.

High-level workflow (see `main()`):
1. Load traces JSONL (raw `traces.jsonl`, `sft_clean.jsonl`, or audited `sft_faithful.jsonl`)
   plus optional `audit_transitions.jsonl` verdicts.
2. Stage 1 — Structural validity guard:
   - Drop `sft_valid == False` traces (so raw `traces.jsonl` can be passed directly)
   - Drop traces with stray `<draft>` or `<file_sync>` tags inside CoT outside valid blocks
3. Stage 2 — Quality & leak filters:
   - `has_meta_confusion == True`
   - any transition flagged with `dropped_settled_work == True` (when `--audit-transitions` is set)
   - degenerate short/missing `<think>` (`<= max_short_final_think_words` words, including 0-word
     back-to-back drafts) immediately before a final draft
   - channel / special-token leaks in `assistant_trace` (`to=self`, `to=user`, `<|...|>`, `</s>`, `</thinking>`)
   - bare/collapsed final drafts with `< --min-final-words` words (when `--min-final-words > 0`)
   - CoT outside `<draft>`/`<file_sync>` referencing prompt/setup phrasing (when `--drop-prompt-refs`
     is set; keeps `response.txt` references)
4. Stage 3 — Deduplicate remaining traces by normalized question text, keeping the cleanest trace per group.
5. Write the filtered JSONL and a reproducible JSON summary (leaving input files untouched).

Examples:
    uv run python -m expts.sft_data.filter_sft_dataset \
        --input /data/ujan/iterative-generation/data/deepmath_20k_muse_open_v1/traces.jsonl \
        --drop-prompt-refs --min-final-words 6 \
        --output /data/ujan/iterative-generation/data/deepmath_20k_muse_open_v1/sft_filtered_no_prompt_refs.jsonl

    uv run python -m expts.sft_data.filter_sft_dataset \
        --input /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_faithful.jsonl \
        --audit-transitions /data/ujan/iterative-generation/data/deepmath_20k_v1/audit_full/audit_transitions.jsonl \
        --output /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_filtered.jsonl
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import re
from pathlib import Path
from typing import Any


# Stray draft/sync tags remaining in CoT after stripping well-formed `<draft>`/`<file_sync>` blocks.
STRAY_TAG_RE = re.compile(r"</?(?:draft|file_sync)>")

# Model-channel or special-token leaks (intentionally excludes `<s>`, which appears as subgroup notation).
CHANNEL_OR_SPECIAL_LEAK_RE = re.compile(r"<\|[^|>\n]{1,30}\|>|\bto=(?:self|user|assistant)\b|</s>|</thinking>")

# Prompt/harness wording echoed in CoT outside `<draft>`/`<file_sync>` (used only with `--drop-prompt-refs`).
PROMPT_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("prompt_ref_instructions", re.compile(r"\binstructions?\b", re.IGNORECASE)),
    ("prompt_ref_workflow", re.compile(r"\bworkflow\b", re.IGNORECASE)),
    ("prompt_ref_environment", re.compile(r"\benvironment\b", re.IGNORECASE)),
    ("prompt_ref_file_sync", re.compile(r"\bfile[_ -]?sync\b", re.IGNORECASE)),
    ("prompt_ref_provisional", re.compile(r"\bprovisional\b", re.IGNORECASE)),
    ("prompt_ref_drafting_setup", re.compile(r"\bdrafting setup\b", re.IGNORECASE)),
    ("prompt_ref_sync_confirmation", re.compile(r"\bsync confirmation\b", re.IGNORECASE)),
)


def normalize_question(question: str) -> str:
    """Normalize whitespace and casing for duplicate-question detection."""
    return re.sub(r"\s+", " ", question.strip()).lower()


def load_audit_flags(audit_path: Path) -> tuple[set[str], dict[str, int]]:
    """Return `(dropped_settled_sids, minor_count_by_sid)` from `audit_transitions.jsonl`."""
    dropped_settled_sids: set[str] = set()
    minor_count_by_sid: dict[str, int] = defaultdict(int)
    with audit_path.open("r", encoding="utf-8") as fin:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            verdict = rec.get("verdict") or {}
            sid = rec["sample_id"]
            if verdict.get("dropped_settled_work"):
                dropped_settled_sids.add(sid)
            if verdict.get("solved_ahead") == "minor":
                minor_count_by_sid[sid] += 1
    return dropped_settled_sids, minor_count_by_sid


def has_short_pre_final_think(trace: dict[str, Any], max_words: int) -> bool:
    """Return True if a final draft has `<= max_words` words of `<think>` right before it (including 0-word back-to-back drafts)."""
    if max_words < 0:
        return False
    segments = trace.get("segments", [])
    for idx, seg in enumerate(segments):
        if seg.get("type") != "draft":
            continue
        if seg.get("trigger") not in ("final", "forced_final"):
            continue
        # Missing `<think>` segment before a final draft (e.g. `</file_sync>\n<draft>`) counts as 0 words.
        if idx == 0 or segments[idx - 1].get("type") != "think":
            return True
        think_words = len(segments[idx - 1].get("text", "").split())
        if think_words <= max_words:
            return True
    return False


def extract_cot_only(assistant_trace: str) -> str:
    """Strip `<draft>`, `<file_sync>`, `<think>`, and `<done/>` blocks to inspect pure CoT text."""
    cot = re.sub(r"<draft>.*?</draft>", " ", assistant_trace, flags=re.S)
    cot = re.sub(r"<file_sync>.*?</file_sync>", " ", cot, flags=re.S)
    return re.sub(r"</?think>|<done/>", " ", cot)


def has_stray_tag_in_cot(cot_only: str) -> bool:
    """Return True if unbalanced/stray `<draft>` or `<file_sync>` tags remain in pure CoT."""
    return bool(STRAY_TAG_RE.search(cot_only))


def has_channel_or_special_leak(assistant_trace: str) -> bool:
    """Return True if model channel tags or special tokens leaked into `assistant_trace`."""
    return bool(CHANNEL_OR_SPECIAL_LEAK_RE.search(assistant_trace))


def final_draft_words(trace: dict[str, Any]) -> int:
    """Return word count of the final draft (`final_response`, falling back to last draft segment)."""
    final_resp = trace.get("final_response")
    if isinstance(final_resp, str):
        return len(final_resp.split())
    drafts = [s for s in trace.get("segments", []) if s.get("type") == "draft"]
    return len(drafts[-1].get("text", "").split()) if drafts else 0


def prompt_ref_reasons(cot_only: str) -> list[str]:
    """Return matching prompt-reference reason labels found in pure CoT (keeps `response.txt`)."""
    return [label for label, pat in PROMPT_REF_PATTERNS if pat.search(cot_only)]


def filter_traces(
    traces: list[dict[str, Any]],
    dropped_settled_sids: set[str],
    minor_count_by_sid: dict[str, int],
    max_short_final_think_words: int,
    drop_prompt_refs: bool = False,
    min_final_words: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run validity guard, quality/leak filters, and question deduplication, returning `(kept, stats)`."""
    # Stage 1: enforce `sft_valid` and stray-tag hygiene up front so raw `traces.jsonl` works directly.
    dropped_sft_invalid = 0
    dropped_stray_tag = 0
    valid_pairs: list[tuple[dict[str, Any], str]] = []
    for trace in traces:
        if trace.get("sft_valid") is False:
            dropped_sft_invalid += 1
            continue
        cot_only = extract_cot_only(trace.get("assistant_trace", ""))
        if has_stray_tag_in_cot(cot_only):
            dropped_stray_tag += 1
            continue
        valid_pairs.append((trace, cot_only))

    # Stage 2: apply quality, leak, and optional prompt-reference / short-final filters on valid traces.
    reason_counts: Counter[str] = Counter()
    combo_counts: Counter[str] = Counter()
    passed_quality: list[dict[str, Any]] = []

    for trace, cot_only in valid_pairs:
        sid = trace["sample_id"]
        reasons: list[str] = []
        if trace.get("has_meta_confusion"):
            reasons.append("meta_confusion")
        if sid in dropped_settled_sids:
            reasons.append("dropped_settled_work")
        if has_short_pre_final_think(trace, max_short_final_think_words):
            reasons.append("short_pre_final_think")
        if has_channel_or_special_leak(trace.get("assistant_trace", "")):
            reasons.append("channel_or_special_leak")
        if min_final_words > 0 and final_draft_words(trace) < min_final_words:
            reasons.append("short_final_draft")
        if drop_prompt_refs:
            reasons.extend(prompt_ref_reasons(cot_only))

        if reasons:
            for r in reasons:
                reason_counts[r] += 1
            combo_counts["+".join(reasons)] += 1
        else:
            passed_quality.append(trace)

    # Stage 3: group by normalized question and keep the cleanest candidate deterministically.
    by_question: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trace in passed_quality:
        by_question[normalize_question(trace["question"])].append(trace)

    def candidate_rank(t: dict[str, Any]) -> tuple[int, int, str]:
        return (
            minor_count_by_sid.get(t["sample_id"], 0),
            int(t.get("harness_meta_talk_hits", 0)),
            t["sample_id"],
        )

    keep_sids: set[str] = set()
    dup_groups = 0
    dup_dropped = 0
    for group in by_question.values():
        if len(group) > 1:
            dup_groups += 1
            dup_dropped += len(group) - 1
        best = min(group, key=candidate_rank)
        keep_sids.add(best["sample_id"])

    # Preserve original input order for kept traces.
    kept = [t for t in passed_quality if t["sample_id"] in keep_sids]

    valid_count = len(valid_pairs)
    stats = {
        "input_count": len(traces),
        "dropped_sft_invalid": dropped_sft_invalid,
        "dropped_stray_tag": dropped_stray_tag,
        "valid_count": valid_count,
        "dropped_quality_total": valid_count - len(passed_quality),
        "dropped_quality_by_reason": dict(reason_counts),
        "dropped_quality_by_combo": dict(combo_counts.most_common()),
        "duplicate_question_groups": dup_groups,
        "dropped_duplicates": dup_dropped,
        "output_count": len(kept),
        "retention_pct": round(len(kept) / max(1, valid_count) * 100, 2),
        "retention_of_input_pct": round(len(kept) / max(1, len(traces)) * 100, 2),
        "num_drafts_dist": dict(sorted(Counter(t["num_drafts"] for t in kept).items())),
        "difficulty_dist": dict(sorted(Counter(t["metadata"]["difficulty"] for t in kept).items())),
    }
    return kept, stats


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for SFT trace filtering and deduplication."""
    parser = argparse.ArgumentParser(description="Filter SFT traces for validity, quality, leaks, and duplicates.")
    parser.add_argument("--input", required=True, help="Path to input traces JSONL (e.g. traces.jsonl or sft_faithful.jsonl).")
    parser.add_argument(
        "--audit-transitions",
        default="",
        help="Optional path to audit_transitions.jsonl (required only when dropping audited `dropped_settled_work`).",
    )
    parser.add_argument("--output", required=True, help="Output path for the filtered JSONL (preserves --input).")
    parser.add_argument(
        "--summary",
        default="",
        help="Optional summary JSON path (defaults to `<output_stem>_summary.json` next to --output).",
    )
    parser.add_argument(
        "--max-short-final-think-words",
        type=int,
        default=5,
        help="Drop traces whose `<think>` step right before a final draft has `<= N` words (including 0-word back-to-back drafts; -1 disables).",
    )
    parser.add_argument(
        "--min-final-words",
        type=int,
        default=0,
        help="If > 0, drop traces whose final draft has fewer than N words (e.g. 6 drops <=5-word box-only finals).",
    )
    parser.add_argument(
        "--drop-prompt-refs",
        action="store_true",
        help="Drop traces whose CoT outside <draft>/<file_sync> echoes prompt/setup wording (instructions, workflow, environment, file-sync, provisional, drafting setup, sync confirmation).",
    )
    return parser.parse_args()


def main() -> None:
    """Load traces + optional audit flags, filter & deduplicate, and write output JSONL + summary."""
    args = parse_args()
    in_path = Path(args.input)
    out_path = Path(args.output)
    summary_path = Path(args.summary) if args.summary else out_path.with_name(f"{out_path.stem}_summary.json")

    with in_path.open("r", encoding="utf-8") as fin:
        traces = [json.loads(line) for line in fin if line.strip()]
    if args.audit_transitions:
        dropped_settled_sids, minor_count_by_sid = load_audit_flags(Path(args.audit_transitions))
    else:
        dropped_settled_sids, minor_count_by_sid = set(), {}

    kept, stats = filter_traces(
        traces=traces,
        dropped_settled_sids=dropped_settled_sids,
        minor_count_by_sid=minor_count_by_sid,
        max_short_final_think_words=args.max_short_final_think_words,
        drop_prompt_refs=args.drop_prompt_refs,
        min_final_words=args.min_final_words,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fout:
        for trace in kept:
            fout.write(json.dumps(trace, ensure_ascii=False) + "\n")

    summary = {
        "config": vars(args),
        **stats,
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(json.dumps(summary, indent=2))
    print(f"Wrote {len(kept)} traces to {out_path}")
    print(f"Wrote summary to {summary_path}")


if __name__ == "__main__":
    main()
