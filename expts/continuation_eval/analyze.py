#!/usr/bin/env python3
"""Analyze paired continuation-utility results (`draft` vs `cot_only` vs `full_prefix` vs `no_prefix`).

High-level workflow (see `main()`):
1. Load `items.jsonl` plus one or more continuation model runs (`NAME=RUN_DIR` or comma-separated paths).
2. Join paired `(draft, cot_only, [full_prefix], no_prefix)` records on `(pair_id, sample_id)`.
3. Compute paired pass@1, pass@k, cluster-bootstrapped 95% CIs (clustered by `sample_id`),
   win/tie/loss counts, timeout rates, and token efficiency across:
   - Faithfulness slices (`all`, `faithful`, `strict_faithful`, `faithful_no_boxed`, `unfaithful` by violation)
   - Draft version (`v1`, `v2`, `v3`, `v4+`)
   - Preceding CoT length buckets (`<500w`, `500-1499w`, `1500-2999w`, `>=3000w`)
   - Stage, original trace outcome (`orig_pass`, `orig_fail_done`, `orig_hit_budget`), and boxed-in-draft status
   - Total-token budget Pareto curve (`total_tokens <= B`)
4. Write `analysis_summary.json` and `analysis_report.md` (with sampled qualitative win/loss examples).

Example:
    uv run python -m expts.continuation_eval.analyze \
        --items /data/ujan/iterative-generation/outputs/continuation_eval/sft_nosys_val500/items.jsonl \
        --run MiniCPM5-2B-SFT=/data/ujan/iterative-generation/outputs/continuation_eval/sft_nosys_val500/runs/minicpm5_2b_sft \
        --out-dir /data/ujan/iterative-generation/outputs/continuation_eval/sft_nosys_val500/analysis
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import random
from typing import Any


COT_LENGTH_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("<500w", 0, 500),
    ("500-1499w", 500, 1500),
    ("1500-2999w", 1500, 3000),
    (">=3000w", 3000, None),
)

TOTAL_TOKEN_BUDGETS: tuple[int | None, ...] = (2048, 4096, 8192, 12288, 16384, 24576, None)


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for continuation-utility analysis."""
    parser = argparse.ArgumentParser(description="Analyze paired draft vs. raw-CoT continuation results.")
    parser.add_argument("--items", required=True, help="Path to items.jsonl.")
    parser.add_argument(
        "--run",
        action="append",
        required=True,
        help="Model run spec as `NAME=RUN_DIR` (or comma-separated dirs/JSONL files; repeatable).",
    )
    parser.add_argument("--out-dir", required=True, help="Directory for analysis_summary.json and analysis_report.md.")
    parser.add_argument("--bootstrap-samples", type=int, default=2000, help="Cluster bootstrap resamples for 95% CI.")
    parser.add_argument("--examples", type=int, default=6, help="Qualitative win/loss examples per direction.")
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args()


def load_jsonl_by_item_id(paths: list[Path]) -> dict[str, dict[str, Any]]:
    """Load and merge one or more JSONL files (or run directories containing `rollouts.jsonl`) by `item_id`."""
    out: dict[str, dict[str, Any]] = {}
    for p in paths:
        jsonl = p / "rollouts.jsonl" if p.is_dir() else p
        with jsonl.open("r", encoding="utf-8") as fin:
            for line in fin:
                if line.strip():
                    rec = json.loads(line)
                    out[rec["item_id"]] = rec
    return out


def parse_run_spec(spec: str) -> tuple[str, list[Path]]:
    """Parse `NAME=PATH1[,PATH2,...]` into `(name, [Path, ...])`."""
    if "=" not in spec:
        raise ValueError(f"Invalid --run spec (expected NAME=PATH): {spec!r}")
    name, raw_paths = spec.split("=", 1)
    paths = [Path(p.strip()) for p in raw_paths.split(",") if p.strip()]
    return name.strip(), paths


def cot_length_bucket(words: int) -> str:
    """Map preceding CoT word count into one of four reporting buckets."""
    for label, lo, hi in COT_LENGTH_BUCKETS:
        if words >= lo and (hi is None or words < hi):
            return label
    return ">=3000w"


def cluster_bootstrap_ci(
    pairs: list[dict[str, Any]],
    diff_fn,
    n_boot: int,
    seed: int,
) -> tuple[float, float]:
    """Compute a 95% cluster-bootstrap CI (resampling `sample_id` clusters) for a paired percentage delta."""
    if not pairs or n_boot <= 0:
        return 0.0, 0.0
    by_sid: dict[str, list[float]] = defaultdict(list)
    for p in pairs:
        by_sid[p["meta"]["sample_id"]].append(diff_fn(p))
    clusters = list(by_sid.values())
    n_c = len(clusters)
    if n_c <= 1:
        val = 100.0 * sum(clusters[0]) / max(1, len(clusters[0]))
        return round(val, 2), round(val, 2)

    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_boot):
        tot = 0.0
        cnt = 0
        for _ in range(n_c):
            cl = clusters[rng.randrange(n_c)]
            tot += sum(cl)
            cnt += len(cl)
        means.append(100.0 * tot / max(1, cnt))
    means.sort()
    lo = means[int(0.025 * n_boot)]
    hi = means[min(n_boot - 1, int(0.975 * n_boot))]
    return round(lo, 2), round(hi, 2)


def summarize_arm_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate pass@1, pass@k, timeout, and token statistics over a list of rollout records."""
    n = len(rows)
    if n == 0:
        return {"n": 0}
    return {
        "n": n,
        "pass_at_1_pct": round(100.0 * sum(r["pass_rate"] for r in rows) / n, 2),
        "any_pass_pct": round(100.0 * sum(r["any_pass"] for r in rows) / n, 2),
        "finished_pct": round(100.0 * sum(r["finished_rate"] for r in rows) / n, 2),
        "hit_budget_pct": round(100.0 * sum(r["hit_budget_rate"] for r in rows) / n, 2),
        "draft_tag_leak_pct": round(100.0 * sum(r.get("draft_tag_leak_rate", 0.0) for r in rows) / n, 2),
        "mean_prompt_tokens": round(sum(r["prompt_tokens"] for r in rows) / n, 1),
        "mean_gen_tokens": round(sum(r["mean_gen_tokens"] for r in rows) / n, 1),
        "mean_total_tokens": round(sum(r["mean_total_tokens"] for r in rows) / n, 1),
    }


def summarize_paired_slice(
    pairs: list[dict[str, Any]],
    no_prefix_by_sid: dict[str, dict[str, Any]],
    n_boot: int,
    seed: int,
) -> dict[str, Any]:
    """Compute paired `draft` vs `cot_only` (plus `full_prefix` & matched `no_prefix`) metrics."""
    n = len(pairs)
    if n == 0:
        return {"n_pairs": 0}

    draft_rows = [p["draft"] for p in pairs]
    cot_rows = [p["cot_only"] for p in pairs]
    full_pairs = [p for p in pairs if "full_prefix" in p]
    np_pairs = [p for p in pairs if p["meta"]["sample_id"] in no_prefix_by_sid]

    draft_stats = summarize_arm_rows(draft_rows)
    cot_stats = summarize_arm_rows(cot_rows)
    delta_dc = round(draft_stats["pass_at_1_pct"] - cot_stats["pass_at_1_pct"], 2)
    ci_lo, ci_hi = cluster_bootstrap_ci(
        pairs,
        lambda p: p["draft"]["pass_rate"] - p["cot_only"]["pass_rate"],
        n_boot=n_boot,
        seed=seed,
    )

    draft_wins = sum(p["draft"]["pass_rate"] > p["cot_only"]["pass_rate"] for p in pairs)
    cot_wins = sum(p["cot_only"]["pass_rate"] > p["draft"]["pass_rate"] for p in pairs)
    ties = n - draft_wins - cot_wins

    # Match `no_prefix` on the exact pair weights (and also report unique-problem unweighted mean).
    np_matched_rows = [no_prefix_by_sid[p["meta"]["sample_id"]] for p in np_pairs]
    unique_sids = sorted({p["meta"]["sample_id"] for p in np_pairs})
    np_unique_rows = [no_prefix_by_sid[sid] for sid in unique_sids]

    res: dict[str, Any] = {
        "n_pairs": n,
        "n_unique_problems": len({p["meta"]["sample_id"] for p in pairs}),
        "draft": draft_stats,
        "cot_only": cot_stats,
        "delta_draft_minus_cot_pts": delta_dc,
        "delta_draft_minus_cot_ci95": [ci_lo, ci_hi],
        "draft_wins": draft_wins,
        "ties": ties,
        "cot_wins": cot_wins,
        "no_prefix_pair_matched": summarize_arm_rows(np_matched_rows),
        "no_prefix_unique_problems": summarize_arm_rows(np_unique_rows),
    }

    if np_pairs:
        d_np_delta = round(
            100.0
            * sum(p["draft"]["pass_rate"] - no_prefix_by_sid[p["meta"]["sample_id"]]["pass_rate"] for p in np_pairs)
            / len(np_pairs),
            2,
        )
        c_np_delta = round(
            100.0
            * sum(p["cot_only"]["pass_rate"] - no_prefix_by_sid[p["meta"]["sample_id"]]["pass_rate"] for p in np_pairs)
            / len(np_pairs),
            2,
        )
        res["delta_draft_minus_noprefix_pts"] = d_np_delta
        res["delta_cot_minus_noprefix_pts"] = c_np_delta

    if full_pairs:
        fp_draft = summarize_arm_rows([p["draft"] for p in full_pairs])
        fp_cot = summarize_arm_rows([p["cot_only"] for p in full_pairs])
        fp_full = summarize_arm_rows([p["full_prefix"] for p in full_pairs])
        fp_ci = cluster_bootstrap_ci(
            full_pairs,
            lambda p: p["draft"]["pass_rate"] - p["full_prefix"]["pass_rate"],
            n_boot=n_boot,
            seed=seed + 17,
        )
        res["full_prefix_subset"] = {
            "n_pairs": len(full_pairs),
            "draft": fp_draft,
            "cot_only": fp_cot,
            "full_prefix": fp_full,
            "delta_draft_minus_full_pts": round(fp_draft["pass_at_1_pct"] - fp_full["pass_at_1_pct"], 2),
            "delta_draft_minus_full_ci95": list(fp_ci),
        }
    return res


def compute_budget_curve(
    pairs: list[dict[str, Any]],
    no_prefix_by_sid: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute pass@1 when only counting rollouts finishing within `total_tokens <= B`."""
    def pass_under_budget(rows: list[dict[str, Any]], budget: int | None) -> float:
        if not rows:
            return 0.0
        tot = 0.0
        for rec in rows:
            rs = rec["rollouts"]
            ok = sum(
                1 for r in rs if r["math_pass"] and (budget is None or r["total_tokens"] <= budget)
            )
            tot += ok / max(1, len(rs))
        return round(100.0 * tot / len(rows), 2)

    draft_rows = [p["draft"] for p in pairs]
    cot_rows = [p["cot_only"] for p in pairs]
    full_rows = [p["full_prefix"] for p in pairs if "full_prefix" in p]
    full_draft_rows = [p["draft"] for p in pairs if "full_prefix" in p]
    np_rows = [no_prefix_by_sid[p["meta"]["sample_id"]] for p in pairs if p["meta"]["sample_id"] in no_prefix_by_sid]

    curve: list[dict[str, Any]] = []
    for b in TOTAL_TOKEN_BUDGETS:
        curve.append(
            {
                "budget_tokens": b if b is not None else "unlimited",
                "draft_pct": pass_under_budget(draft_rows, b),
                "cot_only_pct": pass_under_budget(cot_rows, b),
                "no_prefix_pct": pass_under_budget(np_rows, b) if np_rows else None,
                "v2plus_draft_pct": pass_under_budget(full_draft_rows, b) if full_rows else None,
                "v2plus_full_prefix_pct": pass_under_budget(full_rows, b) if full_rows else None,
            }
        )
    return curve


def build_pairs(
    items_by_id: dict[str, dict[str, Any]],
    rollouts_by_id: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Assemble paired `(draft, cot_only, [full_prefix])` dicts and `no_prefix` lookup by `sample_id`."""
    grouped: dict[str, dict[str, Any]] = defaultdict(dict)
    no_prefix_by_sid: dict[str, dict[str, Any]] = {}

    for iid, rrec in rollouts_by_id.items():
        item = items_by_id.get(iid)
        if item is None:
            continue
        arm = item["arm"]
        if arm == "no_prefix":
            no_prefix_by_sid[item["sample_id"]] = rrec
            continue
        pid = item["pair_id"]
        grouped[pid][arm] = rrec
        if arm == "draft":
            grouped[pid]["meta"] = item
        elif "meta" not in grouped[pid]:
            grouped[pid]["meta"] = item

    pairs = [
        grp
        for pid, grp in sorted(grouped.items())
        if "draft" in grp and "cot_only" in grp and "meta" in grp
    ]
    return pairs, no_prefix_by_sid


def analyze_model(
    pairs: list[dict[str, Any]],
    no_prefix_by_sid: dict[str, dict[str, Any]],
    n_boot: int,
    seed: int,
) -> dict[str, Any]:
    """Run all stratified paired comparisons for a single continuation model."""
    faithful = [p for p in pairs if p["meta"].get("draft_faithful") is True]
    strict_faithful = [p for p in pairs if p["meta"].get("draft_strict_faithful") is True]
    unfaithful = [p for p in pairs if p["meta"].get("draft_faithful") is False]

    def v_label(v: int) -> str:
        return f"v{v}" if v <= 3 else "v4+"

    def orig_outcome(m: dict[str, Any]) -> str:
        if m.get("trace_math_pass"):
            return "orig_pass"
        return "orig_fail_done" if m.get("trace_clean_done") else "orig_hit_budget"

    def boxed_bucket(m: dict[str, Any]) -> str:
        if not m.get("draft_has_boxed"):
            return "no_boxed"
        return "boxed_correct" if m.get("draft_boxed_correct") else "boxed_wrong"

    faith_slices = {
        "all": pairs,
        "faithful": faithful,
        "strict_faithful": strict_faithful,
        "faithful_minor_sa": [
            p for p in faithful if (p["meta"].get("audit_verdict") or {}).get("solved_ahead") == "minor"
        ],
        "faithful_no_boxed": [p for p in faithful if not p["meta"].get("draft_has_boxed")],
        "unfaithful_all": unfaithful,
        "unfaithful_contradicts": [
            p for p in unfaithful if (p["meta"].get("audit_verdict") or {}).get("contradicts_thoughts")
        ],
        "unfaithful_major_sa": [
            p for p in unfaithful if (p["meta"].get("audit_verdict") or {}).get("solved_ahead") == "major"
        ],
    }

    by_faith = {
        k: summarize_paired_slice(sub, no_prefix_by_sid, n_boot, seed + i)
        for i, (k, sub) in enumerate(faith_slices.items())
    }
    by_version_all = {
        vk: summarize_paired_slice([p for p in pairs if v_label(p["meta"]["draft_version"]) == vk], no_prefix_by_sid, n_boot, seed + 100 + i)
        for i, vk in enumerate(("v1", "v2", "v3", "v4+"))
    }
    by_version_faithful = {
        vk: summarize_paired_slice([p for p in faithful if v_label(p["meta"]["draft_version"]) == vk], no_prefix_by_sid, n_boot, seed + 200 + i)
        for i, vk in enumerate(("v1", "v2", "v3", "v4+"))
    }
    by_cot_len_faithful = {
        lb: summarize_paired_slice(
            [p for p in faithful if cot_length_bucket(p["meta"]["cot_word_count"]) == lb],
            no_prefix_by_sid,
            n_boot,
            seed + 300 + i,
        )
        for i, (lb, _, _) in enumerate(COT_LENGTH_BUCKETS)
    }
    by_stage_faithful = {
        st: summarize_paired_slice([p for p in faithful if p["meta"]["stage"] == st], no_prefix_by_sid, n_boot, seed + 400 + i)
        for i, st in enumerate(("intermediate", "last_timeout", "last_incomplete"))
    }
    by_orig_outcome_faithful = {
        oc: summarize_paired_slice([p for p in faithful if orig_outcome(p["meta"]) == oc], no_prefix_by_sid, n_boot, seed + 500 + i)
        for i, oc in enumerate(("orig_pass", "orig_fail_done", "orig_hit_budget"))
    }
    by_boxed_faithful = {
        bk: summarize_paired_slice([p for p in faithful if boxed_bucket(p["meta"]) == bk], no_prefix_by_sid, n_boot, seed + 600 + i)
        for i, bk in enumerate(("no_boxed", "boxed_correct", "boxed_wrong"))
    }

    return {
        "by_faithfulness": by_faith,
        "by_version_all": by_version_all,
        "by_version_faithful": by_version_faithful,
        "by_cot_length_faithful": by_cot_len_faithful,
        "by_stage_faithful": by_stage_faithful,
        "by_orig_outcome_faithful": by_orig_outcome_faithful,
        "by_boxed_faithful": by_boxed_faithful,
        "budget_curve_faithful": compute_budget_curve(faithful, no_prefix_by_sid),
        "budget_curve_all": compute_budget_curve(pairs, no_prefix_by_sid),
    }


def _fmt_row(label: str, st: dict[str, Any]) -> str:
    """Format one paired comparison table row."""
    d = st["draft"]
    c = st["cot_only"]
    lo, hi = st["delta_draft_minus_cot_ci95"]
    np_st = st.get("no_prefix_pair_matched", {})
    np_str = f"{np_st['pass_at_1_pct']}%" if np_st.get("n", 0) else "—"
    fp_sub = st.get("full_prefix_subset")
    fp_str = f"{fp_sub['full_prefix']['pass_at_1_pct']}% ({fp_sub['delta_draft_minus_full_pts']:+.1f})" if fp_sub else "—"
    return (
        f"| `{label}` | {st['n_pairs']} | **{d['pass_at_1_pct']}%** | **{c['pass_at_1_pct']}%** | "
        f"**{st['delta_draft_minus_cot_pts']:+.2f}** [{lo:+.1f}, {hi:+.1f}] | "
        f"{st['draft_wins']}/{st['ties']}/{st['cot_wins']} | {fp_str} | {np_str} | "
        f"{d['hit_budget_pct']}% / {c['hit_budget_pct']}% | "
        f"{d['mean_gen_tokens']:.0f} / {c['mean_gen_tokens']:.0f} | "
        f"{d['mean_total_tokens']:.0f} / {c['mean_total_tokens']:.0f} |"
    )


def render_markdown_report(
    summary: dict[str, Any],
    pairs_by_model: dict[str, list[dict[str, Any]]],
    model_names: list[str],
    examples_per_dir: int,
    seed: int,
) -> str:
    """Render a comprehensive Markdown report with tables and sampled qualitative win/loss cases."""
    lines = ["# Continuation Utility Report: Structured Drafts vs. Raw CoT Prefixes", ""]
    header = (
        "| Slice | Pairs | Draft Pass@1 | CoT Pass@1 | Δ (Draft−CoT) [95% CI] | W/T/L | "
        "FullPref (Δ D−F) | NoPref | HitBudg (D/C) | Gen Tok (D/C) | Tot Tok (D/C) |"
    )
    sep = "| :--- | ---: | ---: | ---: | :---: | :---: | :---: | ---: | :---: | :---: | :---: |"

    for name in model_names:
        m = summary["models"][name]
        lines.extend([f"## Model: `{name}`", ""])

        # 1. Faithfulness breakdown
        lines.extend(["### 1. Overall & By Draft Faithfulness", "", header, sep])
        for key, st in m["by_faithfulness"].items():
            if st.get("n_pairs", 0) > 0:
                lines.append(_fmt_row(key, st))

        # 2. Draft version breakdown (faithful + all)
        lines.extend(["", "### 2. By Draft Version (Faithful Transitions)", "", header, sep])
        for vk in ("v1", "v2", "v3", "v4+"):
            st = m["by_version_faithful"][vk]
            if st.get("n_pairs", 0) > 0:
                lines.append(_fmt_row(f"faithful:{vk}", st))
        for vk in ("v1", "v2", "v3", "v4+"):
            st = m["by_version_all"][vk]
            if st.get("n_pairs", 0) > 0:
                lines.append(_fmt_row(f"all:{vk}", st))

        # 3. Preceding CoT length cliff
        lines.extend(["", "### 3. By Preceding CoT Length (Faithful Transitions)", "", header, sep])
        for lb, _, _ in COT_LENGTH_BUCKETS:
            st = m["by_cot_length_faithful"][lb]
            if st.get("n_pairs", 0) > 0:
                lines.append(_fmt_row(lb, st))

        # 4. Stage, original outcome, and candidate boxed answer
        lines.extend(["", "### 4. By Stage, Original Trace Outcome & Boxed Candidate (Faithful)", "", header, sep])
        for group in (m["by_stage_faithful"], m["by_orig_outcome_faithful"], m["by_boxed_faithful"]):
            for key, st in group.items():
                if st.get("n_pairs", 0) > 0:
                    lines.append(_fmt_row(key, st))

        # 5. Total-token budget Pareto curve
        lines.extend([
            "",
            "### 5. Total-Token Budget Pareto Curve (Faithful Transitions)",
            "",
            "| Total Token Budget (Prompt + Gen) | Draft Pass@1 | CoT Pass@1 | NoPrefix Pass@1 | v2+ Draft | v2+ FullPrefix |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ])
        for row in m["budget_curve_faithful"]:
            np_s = f"{row['no_prefix_pct']}%" if row["no_prefix_pct"] is not None else "—"
            vd_s = f"{row['v2plus_draft_pct']}%" if row["v2plus_draft_pct"] is not None else "—"
            vf_s = f"{row['v2plus_full_prefix_pct']}%" if row["v2plus_full_prefix_pct"] is not None else "—"
            lines.append(
                f"| `{row['budget_tokens']}` | {row['draft_pct']}% | {row['cot_only_pct']}% | {np_s} | {vd_s} | {vf_s} |"
            )
        lines.append("")

    # 6. Sampled qualitative examples from the first model on strict_faithful transitions.
    primary = model_names[0]
    strict_pairs = [p for p in pairs_by_model[primary] if p["meta"].get("draft_strict_faithful") is True]
    draft_better = sorted(
        [p for p in strict_pairs if p["draft"]["pass_rate"] - p["cot_only"]["pass_rate"] >= 0.5],
        key=lambda p: (-(p["draft"]["pass_rate"] - p["cot_only"]["pass_rate"]), -p["meta"]["cot_word_count"]),
    )
    cot_better = sorted(
        [p for p in strict_pairs if p["cot_only"]["pass_rate"] - p["draft"]["pass_rate"] >= 0.5],
        key=lambda p: (-(p["cot_only"]["pass_rate"] - p["draft"]["pass_rate"]), -p["meta"]["cot_word_count"]),
    )
    lines.extend([f"## Qualitative Examples (`{primary}`, `strict_faithful`, |Δ| ≥ 50 pts)", ""])
    for title, pool in (("Draft Wins Over Raw CoT", draft_better), ("Raw CoT Wins Over Draft", cot_better)):
        shown = pool[:examples_per_dir]
        lines.extend([f"### {title} (showing {len(shown)}/{len(pool)})", ""])
        for p in shown:
            meta = p["meta"]
            d = p["draft"]
            c = p["cot_only"]
            lines.extend([
                f"#### `{meta['sample_id']}` v{meta['draft_version']}/{meta['num_drafts']} "
                f"*(stage={meta['stage']}, orig_pass={meta['trace_math_pass']}, cot={meta['cot_word_count']}w, "
                f"draft={meta['draft_word_count']}w)*",
                f"- **Pass rate:** `draft` = {d['pass_count']}/{d['k']} ({d['mean_gen_tokens']:.0f} gen tok) vs "
                f"`cot_only` = {c['pass_count']}/{c['k']} ({c['mean_gen_tokens']:.0f} gen tok) | gt=`{meta['ground_truth']}`",
                "<details><summary>Draft Prefix</summary>",
                "",
                "```text",
                meta["prefix_text"][:2000],
                "```",
                "</details>",
                "",
            ])

    return "\n".join(lines)


def main() -> None:
    """Join items and continuation rollout runs, compute paired metrics, and save summary + Markdown."""
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    items_by_id = load_jsonl_by_item_id([Path(args.items)])
    model_names: list[str] = []
    pairs_by_model: dict[str, list[dict[str, Any]]] = {}
    model_summaries: dict[str, Any] = {}

    for spec in args.run:
        name, paths = parse_run_spec(spec)
        rollouts_by_id = load_jsonl_by_item_id(paths)
        pairs, no_prefix_by_sid = build_pairs(items_by_id, rollouts_by_id)
        model_names.append(name)
        pairs_by_model[name] = pairs
        model_summaries[name] = analyze_model(pairs, no_prefix_by_sid, args.bootstrap_samples, args.seed)
        print(f"Loaded `{name}`: {len(pairs)} paired transitions, {len(no_prefix_by_sid)} no_prefix baselines.", flush=True)

    summary = {
        "items_path": str(Path(args.items).resolve()),
        "models": model_summaries,
    }
    (out_dir / "analysis_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    report = render_markdown_report(summary, pairs_by_model, model_names, args.examples, args.seed)
    (out_dir / "analysis_report.md").write_text(report, encoding="utf-8")

    print(f"Wrote {out_dir / 'analysis_summary.json'}")
    print(f"Wrote {out_dir / 'analysis_report.md'}")


if __name__ == "__main__":
    main()
