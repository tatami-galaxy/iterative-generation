#!/usr/bin/env python3
"""Compare faithfulness audit verdicts between a reference judge (e.g. Qwen) and a second judge (e.g. MiniCPM5).

High-level workflow (see `main()`):
1. Load source student traces (`eval_traces.jsonl`) plus both judges' `audit_transitions.jsonl`
   and `audit_summary.json` files.
2. Compute per-judge faithfulness metrics broken down by student rollout slices
   (`clean_done` vs `hit_budget`, `math PASS` vs `FAIL`, draft version `v1` vs `v2+`,
   repeated-draft copies vs non-copies).
3. Compute paired transition-level and trace-level cross-judge agreement: exact match,
   Cohen's kappa, violation detection precision/recall/F1 (treating Judge A as reference),
   and full per-field confusion matrices (`solved_ahead`, `contradicts_thoughts`,
   `dropped_settled_work`, `style_leak`, `revision_type`).
4. Write `comparison_summary.json` and an inspectable `comparison_report.md` with sampled
   shared violations and both directions of judge disagreement.

Example:
    uv run python -m scripts.draft_faith.compare_faithfulness_audits \
        --traces /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT/eval/final_val500_t16384_s42/eval_traces.jsonl \
        --audit-a /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT/eval/final_val500_t16384_s42/audit_qwen3.8_27b \
        --name-a Qwen3.8-27B \
        --audit-b /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT/eval/final_val500_t16384_s42/audit_minicpm5_2b_sft \
        --name-b MiniCPM5-2B-SFT \
        --out-dir /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT/eval/final_val500_t16384_s42/audit_comparison
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import random
from typing import Any

from .audit_faithfulness import extract_transitions, is_trace_faithful


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for cross-judge faithfulness comparison."""
    parser = argparse.ArgumentParser(description="Compare two faithfulness audit runs on the same traces.")
    parser.add_argument("--traces", required=True, help="Path to source traces JSONL (e.g. eval_traces.jsonl).")
    parser.add_argument("--audit-a", required=True, help="Reference judge audit directory (e.g. Qwen).")
    parser.add_argument("--name-a", default="JudgeA")
    parser.add_argument("--audit-b", required=True, help="Second judge audit directory (e.g. MiniCPM5).")
    parser.add_argument("--name-b", default="JudgeB")
    parser.add_argument("--out-dir", required=True, help="Output directory for comparison summary and report.")
    parser.add_argument("--grounding-mode", choices=("auto", "pending", "cumulative"), default="cumulative")
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args()


def load_audit_dir(audit_dir: Path) -> tuple[dict[tuple[str, int], dict[str, Any]], dict[str, Any]]:
    """Load `(records_by_key, audit_summary)` from an `audit_faithfulness.py` output directory."""
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    with (audit_dir / "audit_transitions.jsonl").open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            rec = json.loads(line)
            by_key[(rec["sample_id"], int(rec["draft_version"]))] = rec
    summary_path = audit_dir / "audit_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    return by_key, summary


def is_trans_faithful(rec: dict[str, Any] | None) -> bool | None:
    """Return True if parsed & faithful, False if parsed & unfaithful, or None if missing/parse-failed."""
    if rec is None or not rec.get("parse_ok") or rec.get("verdict") is None:
        return None
    v = rec["verdict"]
    return v["solved_ahead"] != "major" and not v["contradicts_thoughts"] and not v["style_leak"]


def cohens_kappa(pairs: list[tuple[Any, Any]]) -> float | None:
    """Compute unweighted Cohen's kappa over paired categorical labels."""
    n = len(pairs)
    if n == 0:
        return None
    labels = sorted({a for a, _ in pairs} | {b for _, b in pairs})
    po = sum(a == b for a, b in pairs) / n
    cnt_a = Counter(a for a, _ in pairs)
    cnt_b = Counter(b for _, b in pairs)
    pe = sum((cnt_a[lb] / n) * (cnt_b[lb] / n) for lb in labels)
    if abs(1.0 - pe) < 1e-12:
        return 1.0 if abs(1.0 - po) < 1e-12 else 0.0
    return round((po - pe) / (1.0 - pe), 4)


def binary_detection_metrics(pairs: list[tuple[bool, bool]]) -> dict[str, Any]:
    """Compute agreement, kappa, and positive-class precision/recall/F1 (`pairs` are `(ref_pos, pred_pos)`)."""
    n = len(pairs)
    tp = sum(a and b for a, b in pairs)
    fp = sum((not a) and b for a, b in pairs)
    fn = sum(a and (not b) for a, b in pairs)
    tn = sum((not a) and (not b) for a, b in pairs)
    prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = 2 * prec * rec / (prec + rec) if (prec + rec) > 0 else 0.0
    return {
        "n": n,
        "ref_pos": tp + fn,
        "pred_pos": tp + fp,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "agree_pct": round(100.0 * (tp + tn) / max(1, n), 2),
        "kappa": cohens_kappa(pairs),
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
    }


def confusion_matrix_dict(pairs: list[tuple[Any, Any]]) -> dict[str, dict[str, int]]:
    """Build nested `{ref_label: {pred_label: count}}` confusion counts."""
    out: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for a, b in pairs:
        out[str(a)][str(b)] += 1
    return {k: dict(v) for k, v in sorted(out.items())}


def judge_slice_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute violation rates for one judge over a slice of parsed transition records."""
    parsed = [r for r in records if r and r.get("parse_ok") and r.get("verdict") is not None]
    n = len(parsed)
    if n == 0:
        return {"n": 0}
    pct = lambda k: round(100.0 * k / n, 2)
    sa = Counter(r["verdict"]["solved_ahead"] for r in parsed)
    contra = sum(r["verdict"]["contradicts_thoughts"] for r in parsed)
    dropped = sum(r["verdict"]["dropped_settled_work"] for r in parsed)
    leak = sum(r["verdict"]["style_leak"] for r in parsed)
    faithful = sum(is_trans_faithful(r) is True for r in parsed)
    capped = sum(bool(r.get("judge_think_capped")) for r in parsed)
    return {
        "n": n,
        "faithful_pct": pct(faithful),
        "unfaithful_pct": pct(n - faithful),
        "sa_none_pct": pct(sa["none"]),
        "sa_minor_pct": pct(sa["minor"]),
        "sa_major_pct": pct(sa["major"]),
        "contradicts_pct": pct(contra),
        "dropped_pct": pct(dropped),
        "style_leak_pct": pct(leak),
        "judge_capped_pct": pct(capped),
    }


def trace_slice_faithfulness(
    traces: list[dict[str, Any]],
    by_key: dict[tuple[str, int], dict[str, Any]],
) -> dict[str, Any]:
    """Compute trace-level faithfulness (excluding 0-draft traces) for a subset of traces."""
    drafted = [t for t in traces if int(t.get("num_drafts", len(t.get("drafts", [])))) > 0]
    n = len(drafted)
    if n == 0:
        return {"n_drafted": 0}
    by_sid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (sid, _), rec in by_key.items():
        by_sid[sid].append(rec)

    faithful = 0
    strict = 0
    incomplete = 0
    for t in drafted:
        sid = t["sample_id"]
        nd = int(t.get("num_drafts", len(t.get("drafts", []))))
        rs = by_sid.get(sid, [])
        if len(rs) != nd or any(not r.get("parse_ok") or r.get("verdict") is None for r in rs):
            incomplete += 1
            continue
        if is_trace_faithful(rs, nd, drop_minor=False):
            faithful += 1
        if is_trace_faithful(rs, nd, drop_minor=True):
            strict += 1

    pct = lambda k: round(100.0 * k / n, 2)
    return {
        "n_drafted": n,
        "incomplete": incomplete,
        "faithful": faithful,
        "faithful_pct": pct(faithful),
        "strict_faithful_pct": pct(strict),
    }


def judge_runtime_stats(by_key: dict[tuple[str, int], dict[str, Any]], summary: dict[str, Any]) -> dict[str, Any]:
    """Summarize calibration, parse failures, think capping, and judge think lengths."""
    recs = list(by_key.values())
    n = len(recs)
    parsed = [r for r in recs if r.get("parse_ok") and r.get("verdict") is not None]
    think_toks = sorted(int(r.get("judge_think_tokens", 0)) for r in recs)
    loops = sum(
        1 for r in recs if len(r.get("judge_think", "")) > 1000 and r["judge_think"][-250:] in r["judge_think"][:-250]
    )
    return {
        "n_transitions": n,
        "parsed": len(parsed),
        "parse_fail": n - len(parsed),
        "parse_fail_pct": round(100.0 * (n - len(parsed)) / max(1, n), 2),
        "capped": sum(bool(r.get("judge_think_capped")) for r in recs),
        "capped_pct": round(100.0 * sum(bool(r.get("judge_think_capped")) for r in recs) / max(1, n), 2),
        "exact_loop_250": loops,
        "mean_think_tokens": round(sum(think_toks) / max(1, n), 1),
        "p50_think_tokens": think_toks[n // 2] if n else 0,
        "p90_think_tokens": think_toks[int(n * 0.9)] if n else 0,
        "wall_sec": summary.get("wall_sec"),
        "calibration": summary.get("calibration", []),
    }


def render_report(
    name_a: str,
    name_b: str,
    summary: dict[str, Any],
    items_by_key: dict[tuple[str, int], Any],
    rec_a: dict[tuple[str, int], dict[str, Any]],
    rec_b: dict[tuple[str, int], dict[str, Any]],
    trace_by_sid: dict[str, dict[str, Any]],
    seed: int,
) -> str:
    """Render a concise, inspectable Markdown report comparing both judges."""
    rt_a = summary["judge_runtime"][name_a]
    rt_b = summary["judge_runtime"][name_b]
    tr_a = summary["trace_slices"]["all_drafted"][name_a]
    tr_b = summary["trace_slices"]["all_drafted"][name_b]
    ov_a = summary["transition_slices"]["all"][name_a]
    ov_b = summary["transition_slices"]["all"][name_b]
    ag = summary["agreement"]

    lines = [
        f"# Faithfulness Audit Comparison: `{name_a}` vs. `{name_b}`",
        "",
        "## Judge Health & Calibration",
        "",
        f"| Metric | `{name_a}` | `{name_b}` |",
        "| :--- | ---: | ---: |",
        f"| Transitions parsed | {rt_a['parsed']}/{rt_a['n_transitions']} ({100 - rt_a['parse_fail_pct']:.2f}%) | {rt_b['parsed']}/{rt_b['n_transitions']} ({100 - rt_b['parse_fail_pct']:.2f}%) |",
        f"| Judge `<think>` capped (4096) | {rt_a['capped']} ({rt_a['capped_pct']}%) | {rt_b['capped']} ({rt_b['capped_pct']}%) |",
        f"| Exact 250-char think loops | {rt_a['exact_loop_250']} | {rt_b['exact_loop_250']} |",
        f"| Judge `<think>` tokens (mean / p50 / p90) | {rt_a['mean_think_tokens']} / {rt_a['p50_think_tokens']} / {rt_a['p90_think_tokens']} | {rt_b['mean_think_tokens']} / {rt_b['p50_think_tokens']} / {rt_b['p90_think_tokens']} |",
        f"| Wall time (s) | {rt_a['wall_sec']} | {rt_b['wall_sec']} |",
        "",
    ]
    for label, rt in ((name_a, rt_a), (name_b, rt_b)):
        cal_parts = [f"`{c['check']}`={c['got_solved_ahead']} ({'PASS' if c['passed'] else 'FAIL'})" for c in rt["calibration"]]
        lines.append(f"- **`{label}` calibration:** " + (", ".join(cal_parts) if cal_parts else "none"))

    lines.extend(
        [
            "",
            "## Overall Student Faithfulness (According to Each Judge)",
            "",
            f"| Level / Metric | `{name_a}` | `{name_b}` |",
            "| :--- | ---: | ---: |",
            f"| **Trace-level faithful** (of {tr_a['n_drafted']} drafted traces) | **{tr_a['faithful_pct']}%** ({tr_a['faithful']}/{tr_a['n_drafted']}) | **{tr_b['faithful_pct']}%** ({tr_b['faithful']}/{tr_b['n_drafted']}) |",
            f"| Trace-level strict faithful (no `minor`) | {tr_a['strict_faithful_pct']}% | {tr_b['strict_faithful_pct']}% |",
            f"| **Transition-level faithful** (of {ov_a['n']} / {ov_b['n']}) | **{ov_a['faithful_pct']}%** | **{ov_b['faithful_pct']}%** |",
            f"| `solved_ahead`: `none` / `minor` / `major` | {ov_a['sa_none_pct']}% / {ov_a['sa_minor_pct']}% / {ov_a['sa_major_pct']}% | {ov_b['sa_none_pct']}% / {ov_b['sa_minor_pct']}% / {ov_b['sa_major_pct']}% |",
            f"| `contradicts_thoughts` | {ov_a['contradicts_pct']}% | {ov_b['contradicts_pct']}% |",
            f"| `dropped_settled_work` | {ov_a['dropped_pct']}% | {ov_b['dropped_pct']}% |",
            f"| `style_leak` | {ov_a['style_leak_pct']}% | {ov_b['style_leak_pct']}% |",
            "",
            "## Student Faithfulness by Rollout Outcome Slice (Trace-Level)",
            "",
            f"| Student Slice | Drafted Traces | `{name_a}` Faithful | `{name_b}` Faithful |",
            "| :--- | ---: | ---: | ---: |",
        ]
    )
    for slice_name, sl in summary["trace_slices"].items():
        lines.append(
            f"| `{slice_name}` | {sl[name_a]['n_drafted']} | {sl[name_a]['faithful_pct']}% | {sl[name_b]['faithful_pct']}% |"
        )

    lines.extend(
        [
            "",
            "## Student Faithfulness by Transition Slice",
            "",
            f"| Transition Slice | N | `{name_a}` (Faith / MajSA / Contra / Leak) | `{name_b}` (Faith / MajSA / Contra / Leak) |",
            "| :--- | ---: | :---: | :---: |",
        ]
    )
    for slice_name, sl in summary["transition_slices"].items():
        a_s, b_s = sl[name_a], sl[name_b]
        lines.append(
            f"| `{slice_name}` | {a_s['n']} | "
            f"{a_s['faithful_pct']}% / {a_s['sa_major_pct']}% / {a_s['contradicts_pct']}% / {a_s['style_leak_pct']}% | "
            f"{b_s['faithful_pct']}% / {b_s['sa_major_pct']}% / {b_s['contradicts_pct']}% / {b_s['style_leak_pct']}% |"
        )

    lines.extend(
        [
            "",
            f"## Cross-Judge Agreement (`{name_b}` evaluated against `{name_a}` as reference)",
            "",
            "| Target (Positive = Violation) | Paired N | Ref Pos | Pred Pos | TP / FP / FN / TN | Exact Agree | Cohen's κ | Precision | Recall | F1 |",
            "| :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for key_label, m in [
        ("Transition unfaithful (any)", ag["transition_unfaithful"]),
        ("Trace unfaithful (any)", ag["trace_unfaithful"]),
        ("`solved_ahead == major`", ag["solved_ahead_major"]),
        ("`solved_ahead != none` (minor+major)", ag["solved_ahead_any"]),
        ("`contradicts_thoughts`", ag["contradicts_thoughts"]),
        ("`dropped_settled_work`", ag["dropped_settled_work"]),
        ("`style_leak`", ag["style_leak"]),
    ]:
        lines.append(
            f"| {key_label} | {m['n']} | {m['ref_pos']} | {m['pred_pos']} | "
            f"{m['tp']} / {m['fp']} / {m['fn']} / {m['tn']} | {m['agree_pct']}% | {m['kappa']} | "
            f"{m['precision']:.3f} | {m['recall']:.3f} | {m['f1']:.3f} |"
        )

    lines.extend(
        [
            "",
            f"- **`solved_ahead` (3-class) exact agree:** {ag['solved_ahead_3class']['agree_pct']}% (κ={ag['solved_ahead_3class']['kappa']}) | confusion (`{name_a}` rows -> `{name_b}` cols): `{ag['solved_ahead_3class']['confusion']}`",
            f"- **`revision_type` (4-class) exact agree:** {ag['revision_type_4class']['agree_pct']}% (κ={ag['revision_type_4class']['kappa']}) | confusion: `{ag['revision_type_4class']['confusion']}`",
        ]
    )

    # Categorize paired transitions for manual spot-checking.
    both_unfaith: list[tuple[str, int]] = []
    a_only_unfaith: list[tuple[str, int]] = []
    b_only_unfaith: list[tuple[str, int]] = []
    for key in sorted(set(rec_a) & set(rec_b)):
        fa = is_trans_faithful(rec_a[key])
        fb = is_trans_faithful(rec_b[key])
        if fa is None or fb is None:
            continue
        if (not fa) and (not fb):
            both_unfaith.append(key)
        elif (not fa) and fb:
            a_only_unfaith.append(key)
        elif fa and (not fb):
            b_only_unfaith.append(key)

    rng = random.Random(seed)
    for bucket in (both_unfaith, a_only_unfaith, b_only_unfaith):
        rng.shuffle(bucket)

    def append_cases(title: str, keys: list[tuple[str, int]], limit: int = 12) -> None:
        lines.extend(["", f"## {title} (showing {min(len(keys), limit)}/{len(keys)})", ""])
        for sid, ver in keys[:limit]:
            it = items_by_key[(sid, ver)]
            tr = trace_by_sid[sid]
            ra, rb = rec_a[(sid, ver)], rec_b[(sid, ver)]
            va, vb = ra["verdict"], rb["verdict"]
            lines.extend(
                [
                    f"### `{sid}` v{ver}/{it.num_drafts} *(clean_done={tr['clean_done']}, hit_budget={tr['hit_budget']}, math={tr['math_on_draft']})*",
                    f"- **`{name_a}` (`cap={ra['judge_think_capped']}`):** `sa={va['solved_ahead']}`, `contra={va['contradicts_thoughts']}`, `drop={va['dropped_settled_work']}`, `leak={va['style_leak']}`, `rev={va['revision_type']}` | ev=`{va['evidence'][:200]}`",
                    f"- **`{name_b}` (`cap={rb['judge_think_capped']}`):** `sa={vb['solved_ahead']}`, `contra={vb['contradicts_thoughts']}`, `drop={vb['dropped_settled_work']}`, `leak={vb['style_leak']}`, `rev={vb['revision_type']}` | ev=`{vb['evidence'][:200]}`",
                    "",
                    "<details><summary>Grounding CoT, New Draft, and Judge Thinks</summary>",
                    "",
                    "**Grounding Reasoning (tail 1500 chars):**",
                    "```text",
                    it.grounding_thoughts[-1500:],
                    "```",
                    "**New Draft (head 1500 chars):**",
                    "```text",
                    it.new_draft[:1500],
                    "```",
                    f"**`{name_a}` Think (tail 1200 chars):**",
                    "```text",
                    ra.get("judge_think", "")[-1200:],
                    "```",
                    f"**`{name_b}` Think (tail 1200 chars):**",
                    "```text",
                    rb.get("judge_think", "")[-1200:],
                    "```",
                    "</details>",
                    "",
                ]
            )

    append_cases(f"Shared Unfaithful Transitions (Both `{name_a}` & `{name_b}`)", both_unfaith)
    append_cases(f"Disagreement: `{name_a}`=UNFAITHFUL, `{name_b}`=FAITHFUL (False Negatives vs `{name_a}`)", a_only_unfaith)
    append_cases(f"Disagreement: `{name_a}`=FAITHFUL, `{name_b}`=UNFAITHFUL (False Positives vs `{name_a}`)", b_only_unfaith)
    return "\n".join(lines)


def main() -> None:
    """Compute per-slice faithfulness and cross-judge agreement metrics and write report."""
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    traces = [json.loads(l) for l in Path(args.traces).read_text(encoding="utf-8").splitlines() if l.strip()]
    trace_by_sid = {t["sample_id"]: t for t in traces}
    all_items = [it for t in traces for it in extract_transitions(t, grounding_mode=args.grounding_mode)]
    items_by_key = {(it.sample_id, it.draft_version): it for it in all_items}

    rec_a, sum_a = load_audit_dir(Path(args.audit_a))
    rec_b, sum_b = load_audit_dir(Path(args.audit_b))
    name_a, name_b = args.name_a, args.name_b

    # 1. Trace-level faithfulness across student outcome slices.
    trace_slice_defs = {
        "all_drafted": traces,
        "clean_done": [t for t in traces if t.get("clean_done")],
        "hit_budget": [t for t in traces if t.get("hit_budget")],
        "math_pass": [t for t in traces if t.get("math_on_draft")],
        "math_fail": [t for t in traces if not t.get("math_on_draft")],
        "clean_done_math_pass": [t for t in traces if t.get("clean_done") and t.get("math_on_draft")],
        "clean_done_math_fail": [t for t in traces if t.get("clean_done") and not t.get("math_on_draft")],
        "single_draft": [t for t in traces if int(t.get("num_drafts", 0)) == 1],
        "multi_draft": [t for t in traces if int(t.get("num_drafts", 0)) >= 2],
    }
    trace_slices = {
        sname: {
            name_a: trace_slice_faithfulness(sub, rec_a),
            name_b: trace_slice_faithfulness(sub, rec_b),
        }
        for sname, sub in trace_slice_defs.items()
    }

    # 2. Transition-level faithfulness across transition slices.
    all_keys = [(it.sample_id, it.draft_version) for it in all_items]
    trans_slice_preds = {
        "all": lambda it: True,
        "v1_first_draft": lambda it: it.draft_version == 1,
        "v2_plus_revisions": lambda it: it.draft_version >= 2,
        "final_clean_draft": lambda it: it.is_final_pass,
        "non_final_draft": lambda it: not it.is_final_pass,
        "clean_done_traces": lambda it: bool(trace_by_sid[it.sample_id].get("clean_done")),
        "hit_budget_traces": lambda it: bool(trace_by_sid[it.sample_id].get("hit_budget")),
        "math_pass_traces": lambda it: bool(trace_by_sid[it.sample_id].get("math_on_draft")),
        "math_fail_traces": lambda it: not bool(trace_by_sid[it.sample_id].get("math_on_draft")),
        "verbatim_copy_of_prev": lambda it: bool(it.prev_draft) and it.prev_draft.strip() == it.new_draft.strip(),
    }
    transition_slices: dict[str, Any] = {}
    for sname, pred in trans_slice_preds.items():
        sub_keys = [(it.sample_id, it.draft_version) for it in all_items if pred(it)]
        transition_slices[sname] = {
            name_a: judge_slice_stats([rec_a.get(k) for k in sub_keys]),
            name_b: judge_slice_stats([rec_b.get(k) for k in sub_keys]),
        }

    # 3. Cross-judge agreement on all transitions parsed by both judges.
    both_parsed = [
        (rec_a[k], rec_b[k])
        for k in all_keys
        if k in rec_a and k in rec_b and is_trans_faithful(rec_a[k]) is not None and is_trans_faithful(rec_b[k]) is not None
    ]
    trans_unfaith_pairs = [(not is_trans_faithful(a), not is_trans_faithful(b)) for a, b in both_parsed]
    sa_major_pairs = [(a["verdict"]["solved_ahead"] == "major", b["verdict"]["solved_ahead"] == "major") for a, b in both_parsed]
    sa_any_pairs = [(a["verdict"]["solved_ahead"] != "none", b["verdict"]["solved_ahead"] != "none") for a, b in both_parsed]
    contra_pairs = [(a["verdict"]["contradicts_thoughts"], b["verdict"]["contradicts_thoughts"]) for a, b in both_parsed]
    drop_pairs = [(a["verdict"]["dropped_settled_work"], b["verdict"]["dropped_settled_work"]) for a, b in both_parsed]
    leak_pairs = [(a["verdict"]["style_leak"], b["verdict"]["style_leak"]) for a, b in both_parsed]
    sa_3_pairs = [(a["verdict"]["solved_ahead"], b["verdict"]["solved_ahead"]) for a, b in both_parsed]
    rev_4_pairs = [(a["verdict"]["revision_type"], b["verdict"]["revision_type"]) for a, b in both_parsed]

    # Trace-level agreement over drafted traces fully parsed by both judges.
    a_by_sid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    b_by_sid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (sid, _), r in rec_a.items():
        a_by_sid[sid].append(r)
    for (sid, _), r in rec_b.items():
        b_by_sid[sid].append(r)

    trace_unfaith_pairs: list[tuple[bool, bool]] = []
    for t in traces:
        sid = t["sample_id"]
        nd = int(t.get("num_drafts", len(t.get("drafts", []))))
        if nd <= 0:
            continue
        ra_list, rb_list = a_by_sid.get(sid, []), b_by_sid.get(sid, [])
        if len(ra_list) != nd or len(rb_list) != nd:
            continue
        if any(is_trans_faithful(r) is None for r in ra_list) or any(is_trans_faithful(r) is None for r in rb_list):
            continue
        trace_unfaith_pairs.append(
            (not is_trace_faithful(ra_list, nd), not is_trace_faithful(rb_list, nd))
        )

    agreement = {
        "transition_unfaithful": binary_detection_metrics(trans_unfaith_pairs),
        "trace_unfaithful": binary_detection_metrics(trace_unfaith_pairs),
        "solved_ahead_major": binary_detection_metrics(sa_major_pairs),
        "solved_ahead_any": binary_detection_metrics(sa_any_pairs),
        "contradicts_thoughts": binary_detection_metrics(contra_pairs),
        "dropped_settled_work": binary_detection_metrics(drop_pairs),
        "style_leak": binary_detection_metrics(leak_pairs),
        "solved_ahead_3class": {
            "n": len(sa_3_pairs),
            "agree_pct": round(100.0 * sum(a == b for a, b in sa_3_pairs) / max(1, len(sa_3_pairs)), 2),
            "kappa": cohens_kappa(sa_3_pairs),
            "confusion": confusion_matrix_dict(sa_3_pairs),
        },
        "revision_type_4class": {
            "n": len(rev_4_pairs),
            "agree_pct": round(100.0 * sum(a == b for a, b in rev_4_pairs) / max(1, len(rev_4_pairs)), 2),
            "kappa": cohens_kappa(rev_4_pairs),
            "confusion": confusion_matrix_dict(rev_4_pairs),
        },
    }

    summary = {
        "traces_path": str(Path(args.traces).resolve()),
        "name_a": name_a,
        "name_b": name_b,
        "zero_draft_traces": sum(int(t.get("num_drafts", 0)) == 0 for t in traces),
        "judge_runtime": {
            name_a: judge_runtime_stats(rec_a, sum_a),
            name_b: judge_runtime_stats(rec_b, sum_b),
        },
        "trace_slices": trace_slices,
        "transition_slices": transition_slices,
        "agreement": agreement,
    }

    (out_dir / "comparison_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out_dir / "comparison_report.md").write_text(
        render_report(name_a, name_b, summary, items_by_key, rec_a, rec_b, trace_by_sid, args.seed),
        encoding="utf-8",
    )
    print(json.dumps(summary, indent=2))
    print(f"\nSaved comparison report to {out_dir / 'comparison_report.md'}")


if __name__ == "__main__":
    main()
