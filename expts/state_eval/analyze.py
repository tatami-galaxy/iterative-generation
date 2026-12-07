#!/usr/bin/env python3
"""Aggregate and compare graded State Card runs across readers, arms, checkpoints, and length buckets.

High-level workflow (see `main()`):
1. Load `items.jsonl` plus one or more graded reader runs (`NAME=READER_DIR:GRADE_DIR`).
2. Compute comprehension accuracy, error-flag rates, thinking-token cost, and cap rates across:
   - Arms (`sft_draft`, `sft_cot`, `std_cot`)
   - Individual checkpoints (`sft_500`, `sft_1k`, `sft_nosys`) and within-trace paired deltas
   - Effective end-to-end fidelity (`draft_faithful AND card_accurate`) vs reading `sft_cot` directly
   - Excerpt word-count buckets (`<200w`, `200-499w`, `500-1499w`, `1500-2999w`, `>=3000w`)
   - Milestone stage (`intermediate` vs `final`) and rollout outcome (`clean_done` vs `hit_budget`, `pass` vs `fail`)
3. Save `analysis_summary.json` and a human-inspectable `analysis_report.md` with sampled failure cases.

Example:
    uv run python -m expts.state_eval.analyze \
        --items /data/ujan/iterative-generation/outputs/state_eval/pilot100/items.jsonl \
        --run MiniCPM5-2B-SFT=/data/ujan/iterative-generation/outputs/state_eval/pilot100/readers/minicpm5_2b_sft:/data/ujan/iterative-generation/outputs/state_eval/pilot100/grades/minicpm5_2b_sft \
        --run Qwen3.8-27B=/data/ujan/iterative-generation/outputs/state_eval/pilot100/readers/qwen3.8_27b:/data/ujan/iterative-generation/outputs/state_eval/pilot100/grades/qwen3.8_27b \
        --out-dir /data/ujan/iterative-generation/outputs/state_eval/pilot100/analysis
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import random
from typing import Any

from .grade_cards import ERROR_FLAGS


LENGTH_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("<200w", 0, 200),
    ("200-499w", 200, 500),
    ("500-1499w", 500, 1500),
    ("1500-2999w", 1500, 3000),
    (">=3000w", 3000, None),
)


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for multi-reader State Card analysis."""
    parser = argparse.ArgumentParser(description="Analyze and compare graded State Card runs.")
    parser.add_argument("--items", required=True, help="Path to items.jsonl.")
    parser.add_argument(
        "--run",
        action="append",
        required=True,
        help="Reader run spec as `NAME=READER_DIR:GRADE_DIR` (repeatable).",
    )
    parser.add_argument("--out-dir", required=True, help="Directory for analysis_summary.json and analysis_report.md.")
    parser.add_argument("--examples-per-arm", type=int, default=6, help="Flagged failure examples per arm in Markdown.")
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args()


def parse_run_spec(spec: str) -> tuple[str, Path, Path]:
    """Parse `NAME=READER_DIR:GRADE_DIR` into `(name, reader_dir, grade_dir)`."""
    if "=" not in spec:
        raise ValueError(f"Invalid --run spec (missing '='): {spec!r}")
    name, paths = spec.split("=", 1)
    if ":" not in paths:
        raise ValueError(f"Invalid --run spec (missing ':'): {spec!r}")
    reader_s, grade_s = paths.split(":", 1)
    return name.strip(), Path(reader_s.strip()), Path(grade_s.strip())


def load_jsonl_by_id(path: Path) -> dict[str, dict[str, Any]]:
    """Read a JSONL file indexed by `item_id`."""
    out: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8") as fin:
        for line in fin:
            if line.strip():
                rec = json.loads(line)
                out[rec["item_id"]] = rec
    return out


def length_bucket_label(words: int) -> str:
    """Map excerpt word count into one of the standard reporting buckets."""
    for label, lo, hi in LENGTH_BUCKETS:
        if words >= lo and (hi is None or words < hi):
            return label
    return ">=3000w"


def compute_slice_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute comprehension, error-flag, and reader-cost statistics over joined `(item, card, grade)` rows."""
    n = len(rows)
    if n == 0:
        return {"n": 0}

    reader_fail = sum(not r["grade"]["reader_parse_ok"] for r in rows)
    graded = [
        r for r in rows
        if r["grade"]["reader_parse_ok"] and r["grade"]["grade_parse_ok"] and r["grade"]["verdict"] is not None
    ]
    g_n = len(graded)
    denom = g_n + reader_fail
    ov = Counter(r["grade"]["verdict"]["overall"] for r in graded)

    thinks = sorted(r["card"]["think_tokens"] for r in rows)
    words = sorted(r["item"]["word_count"] for r in rows)
    metrics: dict[str, Any] = {
        "n": n,
        "mean_words": round(sum(words) / n, 1),
        "p50_words": words[n // 2],
        "reader_parse_fail_pct": round(100.0 * reader_fail / n, 2),
        "grade_parse_fail": n - reader_fail - g_n,
        "accurate_pct": round(100.0 * ov["accurate"] / max(1, denom), 2),
        "minor_issue_pct": round(100.0 * ov["minor_issue"] / max(1, denom), 2),
        "major_error_pct": round(100.0 * ov["major_error"] / max(1, denom), 2),
        "accurate_or_minor_pct": round(100.0 * (ov["accurate"] + ov["minor_issue"]) / max(1, denom), 2),
        "mean_think_tokens": round(sum(thinks) / n, 1),
        "p90_think_tokens": thinks[int(n * 0.9)],
        "think_capped_pct": round(100.0 * sum(r["card"]["think_capped"] for r in rows) / n, 2),
        "draft_tag_leak_pct": round(100.0 * sum(r["card"].get("emitted_draft_tag", False) for r in rows) / n, 2),
        "grader_capped_pct": round(100.0 * sum(r["grade"].get("think_capped", False) for r in graded) / max(1, g_n), 2),
    }
    for flag in ERROR_FLAGS:
        metrics[f"{flag}_pct"] = round(100.0 * sum(r["grade"]["verdict"][flag] for r in graded) / max(1, g_n), 2)
    return metrics


def is_accurate(row: dict[str, Any]) -> bool:
    """Return True iff reader parsed cleanly and grader marked overall='accurate'."""
    g = row["grade"]
    return bool(g["reader_parse_ok"] and g["grade_parse_ok"] and g["verdict"] and g["verdict"]["overall"] == "accurate")


def is_acc_or_minor(row: dict[str, Any]) -> bool:
    """Return True iff reader parsed cleanly and grader marked overall in ('accurate', 'minor_issue')."""
    g = row["grade"]
    return bool(
        g["reader_parse_ok"]
        and g["grade_parse_ok"]
        and g["verdict"]
        and g["verdict"]["overall"] in ("accurate", "minor_issue")
    )


def compute_paired_and_e2e(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare paired `(sft_draft, sft_cot)` items on the exact same transition, plus end-to-end fidelity."""
    by_pair: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for r in rows:
        pid = r["item"].get("pair_id")
        if pid and r["item"]["arm"] in ("sft_draft", "sft_cot"):
            by_pair[pid][r["item"]["arm"]] = r

    paired = [(d["sft_draft"], d["sft_cot"]) for d in by_pair.values() if "sft_draft" in d and "sft_cot" in d]
    n = len(paired)
    if n == 0:
        return {"n_pairs": 0}

    def summarize_pairs(subset: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
        m = len(subset)
        if m == 0:
            return {"n_pairs": 0}
        both_acc = sum(is_accurate(dr) and is_accurate(ct) for dr, ct in subset)
        draft_only = sum(is_accurate(dr) and not is_accurate(ct) for dr, ct in subset)
        cot_only = sum((not is_accurate(dr)) and is_accurate(ct) for dr, ct in subset)
        neither = m - both_acc - draft_only - cot_only

        draft_acc = sum(is_accurate(dr) for dr, _ in subset)
        cot_acc = sum(is_accurate(ct) for _, ct in subset)
        draft_ok = sum(is_acc_or_minor(dr) for dr, _ in subset)
        cot_ok = sum(is_acc_or_minor(ct) for _, ct in subset)

        # Effective end-to-end accuracy penalizes unfaithful drafts (draft faithful AND reader accurate).
        audited = [(dr, ct) for dr, ct in subset if dr["item"].get("draft_faithful") is not None]
        e2e_draft_acc = sum(bool(dr["item"]["draft_faithful"]) and is_accurate(dr) for dr, _ in audited)
        e2e_cot_acc = sum(is_accurate(ct) for _, ct in audited)
        e2e_draft_ok = sum(bool(dr["item"]["draft_faithful"]) and is_acc_or_minor(dr) for dr, _ in audited)
        e2e_cot_ok = sum(is_acc_or_minor(ct) for _, ct in audited)

        return {
            "n_pairs": m,
            "draft_accurate_pct": round(100.0 * draft_acc / m, 2),
            "cot_accurate_pct": round(100.0 * cot_acc / m, 2),
            "delta_accurate_pts": round(100.0 * (draft_acc - cot_acc) / m, 2),
            "draft_acc_or_minor_pct": round(100.0 * draft_ok / m, 2),
            "cot_acc_or_minor_pct": round(100.0 * cot_ok / m, 2),
            "both_accurate": both_acc,
            "draft_only_accurate": draft_only,
            "cot_only_accurate": cot_only,
            "neither_accurate": neither,
            "n_audited_pairs": len(audited),
            "e2e_faithful_and_draft_accurate_pct": round(100.0 * e2e_draft_acc / max(1, len(audited)), 2),
            "e2e_cot_accurate_pct": round(100.0 * e2e_cot_acc / max(1, len(audited)), 2),
            "e2e_faithful_and_draft_ok_pct": round(100.0 * e2e_draft_ok / max(1, len(audited)), 2),
            "e2e_cot_ok_pct": round(100.0 * e2e_cot_ok / max(1, len(audited)), 2),
        }

    faithful_pairs = [(dr, ct) for dr, ct in paired if dr["item"].get("draft_faithful") is True]
    unfaithful_pairs = [(dr, ct) for dr, ct in paired if dr["item"].get("draft_faithful") is False]
    by_source = {
        src: summarize_pairs([(dr, ct) for dr, ct in paired if dr["item"]["source"] == src])
        for src in sorted({dr["item"]["source"] for dr, _ in paired})
    }

    return {
        "all_pairs": summarize_pairs(paired),
        "faithful_draft_pairs": summarize_pairs(faithful_pairs),
        "unfaithful_draft_pairs": summarize_pairs(unfaithful_pairs),
        "by_source": by_source,
    }


def analyze_reader(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute full stratified breakdown for a single graded reader."""
    arms = ("sft_draft", "sft_cot", "std_cot")
    by_arm = {arm: compute_slice_metrics([r for r in rows if r["item"]["arm"] == arm]) for arm in arms}
    by_source_arm = {
        key: compute_slice_metrics([r for r in rows if f"{r['item']['source']}:{r['item']['arm']}" == key])
        for key in sorted({f"{r['item']['source']}:{r['item']['arm']}" for r in rows})
    }
    by_arm_length = {
        arm: {
            lb: compute_slice_metrics(
                [r for r in rows if r["item"]["arm"] == arm and length_bucket_label(r["item"]["word_count"]) == lb]
            )
            for lb, _, _ in LENGTH_BUCKETS
        }
        for arm in arms
    }
    by_arm_stage = {
        arm: {
            "intermediate": compute_slice_metrics([r for r in rows if r["item"]["arm"] == arm and not r["item"]["is_final"]]),
            "final": compute_slice_metrics([r for r in rows if r["item"]["arm"] == arm and r["item"]["is_final"]]),
            "clean_done": compute_slice_metrics([r for r in rows if r["item"]["arm"] == arm and r["item"]["trace_clean_done"]]),
            "hit_budget": compute_slice_metrics([r for r in rows if r["item"]["arm"] == arm and r["item"]["trace_hit_budget"]]),
            "math_pass": compute_slice_metrics([r for r in rows if r["item"]["arm"] == arm and r["item"]["trace_math_pass"]]),
            "math_fail": compute_slice_metrics([r for r in rows if r["item"]["arm"] == arm and not r["item"]["trace_math_pass"]]),
        }
        for arm in arms
    }
    return {
        "by_arm": by_arm,
        "by_source_arm": by_source_arm,
        "paired_sft": compute_paired_and_e2e(rows),
        "by_arm_length": by_arm_length,
        "by_arm_stage": by_arm_stage,
    }


def render_markdown_report(
    summary: dict[str, Any],
    rows_by_reader: dict[str, dict[str, dict[str, Any]]],
    reader_names: list[str],
    examples_per_arm: int,
    seed: int,
) -> str:
    """Render a comprehensive Markdown report with tables and sampled failure examples."""
    lines = ["# State Card Comprehension Report: Drafts vs. Raw CoTs", ""]

    # 1. Headline comparison across readers and arms.
    lines.extend([
        "## 1. Overall Comprehension by Reader & Arm",
        "",
        "| Reader | Arm | N | Mean Words | Accurate | Acc+Minor | Major Err | Parse Fail | Mean Think | Capped | Stale | Distort | Missed | Wrong Ans | Wrong Rem | Wrong Stat |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for name in reader_names:
        for arm in ("sft_draft", "sft_cot", "std_cot"):
            st = summary["readers"][name]["by_arm"].get(arm, {})
            if st.get("n", 0) == 0:
                continue
            lines.append(
                f"| `{name}` | `{arm}` | {st['n']} | {st['mean_words']} | **{st['accurate_pct']}%** | "
                f"{st['accurate_or_minor_pct']}% | {st['major_error_pct']}% | {st['reader_parse_fail_pct']}% | "
                f"{st['mean_think_tokens']} | {st['think_capped_pct']}% | {st['stale_or_overturned_claim_pct']}% | "
                f"{st['factual_distortion_pct']}% | {st['missed_key_result_pct']}% | {st['wrong_current_answer_pct']}% | "
                f"{st['wrong_remaining_work_pct']}% | {st['wrong_status_pct']}% |"
            )

    # 2. Within-trace paired comparison + End-to-End Fidelity accounting.
    lines.extend([
        "",
        "## 2. Within-Trace Paired SFT Control (`sft_draft` vs. `sft_cot`) & End-to-End Fidelity",
        "",
        "| Reader | Slice | Pairs | Draft Acc | CoT Acc | Δ (pts) | Draft-Only / CoT-Only | E2E (Faithful ∧ Draft Acc) | E2E CoT Acc |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | :---: | ---: | ---: |",
    ])
    for name in reader_names:
        ps = summary["readers"][name]["paired_sft"]
        for label, st in [
            ("all_pairs", ps.get("all_pairs", {})),
            ("faithful_draft_pairs", ps.get("faithful_draft_pairs", {})),
            ("unfaithful_draft_pairs", ps.get("unfaithful_draft_pairs", {})),
            *((f"src:{k}", v) for k, v in ps.get("by_source", {}).items()),
        ]:
            if st.get("n_pairs", 0) == 0:
                continue
            lines.append(
                f"| `{name}` | `{label}` | {st['n_pairs']} | {st['draft_accurate_pct']}% | {st['cot_accurate_pct']}% | "
                f"{st['delta_accurate_pts']:+.2f} | {st['draft_only_accurate']} / {st['cot_only_accurate']} | "
                f"{st['e2e_faithful_and_draft_accurate_pct']}% | {st['e2e_cot_accurate_pct']}% |"
            )

    # 3. Accuracy vs. Excerpt Length Curve.
    lines.extend([
        "",
        "## 3. Comprehension vs. Excerpt Length",
        "",
        "| Reader | Arm | Length Bucket | N | Accurate | Major Err | Mean Think | Capped | Stale Claim | Wrong Ans |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for name in reader_names:
        for arm in ("sft_draft", "sft_cot", "std_cot"):
            for lb, _, _ in LENGTH_BUCKETS:
                st = summary["readers"][name]["by_arm_length"][arm][lb]
                if st.get("n", 0) == 0:
                    continue
                lines.append(
                    f"| `{name}` | `{arm}` | `{lb}` | {st['n']} | {st['accurate_pct']}% | {st['major_error_pct']}% | "
                    f"{st['mean_think_tokens']} | {st['think_capped_pct']}% | {st['stale_or_overturned_claim_pct']}% | "
                    f"{st['wrong_current_answer_pct']}% |"
                )

    # 4. Stage & Outcome Breakdown.
    lines.extend([
        "",
        "## 4. Breakdown by Stage & Rollout Outcome",
        "",
        "| Reader | Arm | Slice | N | Accurate | Major Err | Capped |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
    ])
    for name in reader_names:
        for arm in ("sft_draft", "sft_cot", "std_cot"):
            for sl_name, st in summary["readers"][name]["by_arm_stage"][arm].items():
                if st.get("n", 0) == 0:
                    continue
                lines.append(
                    f"| `{name}` | `{arm}` | `{sl_name}` | {st['n']} | {st['accurate_pct']}% | "
                    f"{st['major_error_pct']}% | {st['think_capped_pct']}% |"
                )

    # 5. Sampled failure examples from the primary (first) reader for manual inspection.
    primary = reader_names[0]
    rng = random.Random(seed)
    lines.extend(["", f"## 5. Sampled `major_error` Examples for `{primary}`", ""])
    for arm in ("std_cot", "sft_cot", "sft_draft"):
        failures = [
            row
            for row in rows_by_reader[primary].values()
            if row["item"]["arm"] == arm
            and row["grade"]["verdict"] is not None
            and row["grade"]["verdict"]["overall"] == "major_error"
        ]
        rng.shuffle(failures)
        lines.extend([f"### Arm `{arm}` (showing {min(examples_per_arm, len(failures))}/{len(failures)} major errors)", ""])
        for row in failures[:examples_per_arm]:
            it = row["item"]
            v = row["grade"]["verdict"]
            flags = [f for f in ERROR_FLAGS if v.get(f)]
            lines.extend([
                f"#### `{it['item_id']}` *(words={it['word_count']}, think={row['card']['think_tokens']}, capped={row['card']['think_capped']})*",
                f"- **Flags:** `{', '.join(flags)}` | **Evidence:** {v.get('evidence', '')}",
                "<details><summary>Excerpt & Extracted State Card(s)</summary>",
                "",
                "**Excerpt (tail up to 1500 chars):**",
                "```text",
                it["text"][-1500:],
                "```",
                f"**`{primary}` State Card:**",
                "```json",
                json.dumps(row["card"]["card"], ensure_ascii=False, indent=2),
                "```",
            ])
            for other in reader_names[1:]:
                other_row = rows_by_reader[other].get(it["item_id"])
                if other_row and other_row["card"].get("card"):
                    ov = other_row["grade"].get("verdict") or {}
                    lines.extend([
                        f"**`{other}` State Card** *(grade={ov.get('overall', 'N/A')})*:",
                        "```json",
                        json.dumps(other_row["card"]["card"], ensure_ascii=False, indent=2),
                        "```",
                    ])
            lines.extend(["</details>", ""])

    return "\n".join(lines)


def main() -> None:
    """Join items, reader cards, and Qwen grades across runs, then write summary JSON and Markdown report."""
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    items_by_id = load_jsonl_by_id(Path(args.items))
    reader_names: list[str] = []
    rows_by_reader: dict[str, dict[str, dict[str, Any]]] = {}
    reader_summaries: dict[str, Any] = {}

    for spec in args.run:
        name, reader_dir, grade_dir = parse_run_spec(spec)
        cards_by_id = load_jsonl_by_id(reader_dir / "cards.jsonl")
        grades_by_id = load_jsonl_by_id(grade_dir / "grades.jsonl")

        joined: dict[str, dict[str, Any]] = {}
        for iid, grade in grades_by_id.items():
            if iid in items_by_id and iid in cards_by_id:
                joined[iid] = {"item": items_by_id[iid], "card": cards_by_id[iid], "grade": grade}

        reader_names.append(name)
        rows_by_reader[name] = joined
        reader_summaries[name] = analyze_reader(list(joined.values()))
        print(f"Loaded reader `{name}`: {len(joined)} graded items.", flush=True)

    summary = {
        "items_path": str(Path(args.items).resolve()),
        "readers": reader_summaries,
    }
    (out_dir / "analysis_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    report = render_markdown_report(summary, rows_by_reader, reader_names, args.examples_per_arm, args.seed)
    (out_dir / "analysis_report.md").write_text(report, encoding="utf-8")

    print(f"Wrote {out_dir / 'analysis_summary.json'}")
    print(f"Wrote {out_dir / 'analysis_report.md'}")


if __name__ == "__main__":
    main()
