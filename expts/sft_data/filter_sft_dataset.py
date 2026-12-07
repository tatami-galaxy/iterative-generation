#!/usr/bin/env python3
"""Apply post-audit cleanup filters, optional prompt-reference filtering, and question deduplication.

High-level workflow (see `main()`):
1. Load traces JSONL (and optional `audit_transitions.jsonl` verdicts).
2. Drop traces matching any enabled cleanup criteria:
   - `has_meta_confusion == True`
   - any transition flagged with `dropped_settled_work == True` (when `--audit-transitions` is set)
   - degenerate short `<think>` (`<= max_short_final_think_words` words) immediately before a final draft
   - CoT outside `<draft>`/`<file_sync>` mentions `instruction(s)`, `workflow`, or `environment`
     (when `--drop-prompt-refs` is set; keeps `response.txt` references)
3. Deduplicate remaining traces by normalized question text, keeping the cleanest trace per group.
4. Write the filtered JSONL and a reproducible JSON summary (leaving input files untouched).

Examples:
    uv run python -m expts.sft_data.filter_sft_dataset \
        --input /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_faithful.jsonl \
        --audit-transitions /data/ujan/iterative-generation/data/deepmath_20k_v1/audit_full/audit_transitions.jsonl \
        --output /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_filtered.jsonl

    uv run python -m expts.sft_data.filter_sft_dataset \
        --input /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_filtered.jsonl \
        --drop-prompt-refs \
        --output /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_filtered_no_prompt_refs.jsonl
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import re
from pathlib import Path
from typing import Any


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
    """Return True if a `<think>` segment right before a `final`/`forced_final` draft has `<= max_words` words."""
    segments = trace.get("segments", [])
    for idx, seg in enumerate(segments):
        if seg.get("type") != "draft":
            continue
        if seg.get("trigger") not in ("final", "forced_final"):
            continue
        if idx > 0 and segments[idx - 1].get("type") == "think":
            think_words = len(segments[idx - 1].get("text", "").split())
            if think_words <= max_words:
                return True
    return False


PROMPT_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("prompt_ref_instructions", re.compile(r"\binstructions?\b", re.IGNORECASE)),
    ("prompt_ref_workflow", re.compile(r"\bworkflow\b", re.IGNORECASE)),
    ("prompt_ref_environment", re.compile(r"\benvironment\b", re.IGNORECASE)),
)


def extract_cot_only(assistant_trace: str) -> str:
    """Strip `<draft>`, `<file_sync>`, `<think>`, and `<done/>` blocks to inspect pure CoT text."""
    cot = re.sub(r"<draft>.*?</draft>", " ", assistant_trace, flags=re.S)
    cot = re.sub(r"<file_sync>.*?</file_sync>", " ", cot, flags=re.S)
    return re.sub(r"</?think>|<done/>", " ", cot)


def prompt_ref_reasons(trace: dict[str, Any]) -> list[str]:
    """Return matching prompt-reference reason labels found in the trace's CoT (keeps `response.txt`)."""
    cot = extract_cot_only(trace.get("assistant_trace", ""))
    return [label for label, pat in PROMPT_REF_PATTERNS if pat.search(cot)]


def filter_traces(
    traces: list[dict[str, Any]],
    dropped_settled_sids: set[str],
    minor_count_by_sid: dict[str, int],
    max_short_final_think_words: int,
    drop_prompt_refs: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Apply quality filters and deduplicate normalized questions, returning `(kept, stats)`."""
    reason_counts: Counter[str] = Counter()
    combo_counts: Counter[str] = Counter()
    passed_quality: list[dict[str, Any]] = []

    for trace in traces:
        sid = trace["sample_id"]
        reasons: list[str] = []
        if trace.get("has_meta_confusion"):
            reasons.append("meta_confusion")
        if sid in dropped_settled_sids:
            reasons.append("dropped_settled_work")
        if has_short_pre_final_think(trace, max_short_final_think_words):
            reasons.append("short_pre_final_think")
        if drop_prompt_refs:
            reasons.extend(prompt_ref_reasons(trace))

        if reasons:
            for r in reasons:
                reason_counts[r] += 1
            combo_counts["+".join(reasons)] += 1
        else:
            passed_quality.append(trace)

    # Group by normalized question and keep the cleanest candidate deterministically.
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

    stats = {
        "input_count": len(traces),
        "dropped_quality_total": len(traces) - len(passed_quality),
        "dropped_quality_by_reason": dict(reason_counts),
        "dropped_quality_by_combo": dict(combo_counts.most_common()),
        "duplicate_question_groups": dup_groups,
        "dropped_duplicates": dup_dropped,
        "output_count": len(kept),
        "retention_pct": round(len(kept) / max(1, len(traces)) * 100, 2),
        "num_drafts_dist": dict(sorted(Counter(t["num_drafts"] for t in kept).items())),
        "difficulty_dist": dict(sorted(Counter(t["metadata"]["difficulty"] for t in kept).items())),
    }
    return kept, stats


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for post-audit SFT dataset filtering."""
    parser = argparse.ArgumentParser(description="Filter post-audit SFT traces and deduplicate questions.")
    parser.add_argument("--input", required=True, help="Path to input traces JSONL (e.g. sft_faithful.jsonl).")
    parser.add_argument(
        "--audit-transitions",
        default="",
        help="Optional path to audit_transitions.jsonl (required only when filtering pre-audit/faithful traces).",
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
        help="Drop traces whose `<think>` step right before a final draft has `<= N` words.",
    )
    parser.add_argument(
        "--drop-prompt-refs",
        action="store_true",
        help="Drop traces whose CoT (outside <draft>/<file_sync>) mentions instructions, workflow, or environment.",
    )
    return parser.parse_args()


def main() -> None:
    """Load traces + optional audit flags, filter & deduplicate, and write output JSONL + summary."""
    args = parse_args()
    in_path = Path(args.input)
    out_path = Path(args.output)
    summary_path = Path(args.summary) if args.summary else out_path.with_name(f"{out_path.stem}_summary.json")

    traces = [json.loads(line) for line in in_path.read_text(encoding="utf-8").splitlines() if line.strip()]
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
