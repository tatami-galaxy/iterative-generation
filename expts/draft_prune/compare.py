#!/usr/bin/env python3
"""Paired comparison between an unpruned baseline eval and a draft-pruning eval run.

Matches rollouts by `(sample_id, rollout_idx)` so we can inspect exact accuracy deltas,
win/loss flips, budget hits, token counts, and behavior specifically on rollouts where
draft pruning triggered (`baseline_num_drafts >= 2` and `>= 3`).

Example:
    uv run python -m expts.draft_prune.compare \
        --baseline /data/ujan/iterative-generation/runs/ppo/MiniCPM5-2B-SFT-Drafting/eval/final_nosys_val500_t32768_s42 \
        --pruned /data/ujan/iterative-generation/runs/ppo/MiniCPM5-2B-SFT-Drafting/eval/draft_prune_final_nosys_val500_t32768_s42
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def load_traces(path_or_dir: Path) -> dict[tuple[str, int], dict[str, Any]]:
    """Load `eval_traces.jsonl` indexed by `(sample_id, rollout_idx)`."""
    jsonl = path_or_dir / "eval_traces.jsonl" if path_or_dir.is_dir() else path_or_dir
    out: dict[tuple[str, int], dict[str, Any]] = {}
    with jsonl.open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            rec = json.loads(line)
            out[(rec["sample_id"], int(rec.get("rollout_idx", 0)))] = rec
    return out


def summarize_slice(pairs: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    """Compute paired baseline vs draft-pruning accuracy, hygiene, and length metrics on one slice."""
    n = len(pairs)
    if n == 0:
        return {"n": 0}
    pct = lambda k: round(100.0 * k / n, 2)
    mean = lambda vals: round(sum(vals) / n, 1)

    base_pass = sum(bool(a["math_on_draft"]) for a, _ in pairs)
    pruned_pass = sum(bool(b["math_on_draft"]) for _, b in pairs)
    pruned_wins = sum((not a["math_on_draft"]) and bool(b["math_on_draft"]) for a, b in pairs)
    base_wins = sum(bool(a["math_on_draft"]) and (not b["math_on_draft"]) for a, b in pairs)
    identical_d1_d2 = sum(
        [d["content"] for d in a["drafts"][:2]] == [d["content"] for d in b["drafts"][:2]]
        for a, b in pairs
    )

    return {
        "n": n,
        "baseline_pass_pct": pct(base_pass),
        "pruned_pass_pct": pct(pruned_pass),
        "delta_pts": round(pct(pruned_pass) - pct(base_pass), 2),
        "pruned_wins": pruned_wins,
        "baseline_wins": base_wins,
        "baseline_clean_done_pct": pct(sum(bool(a["clean_done"]) for a, _ in pairs)),
        "pruned_clean_done_pct": pct(sum(bool(b["clean_done"]) for _, b in pairs)),
        "baseline_hit_budget_pct": pct(sum(bool(a["hit_budget"]) for a, _ in pairs)),
        "pruned_hit_budget_pct": pct(sum(bool(b["hit_budget"]) for _, b in pairs)),
        "baseline_mean_drafts": round(sum(a["num_drafts"] for a, _ in pairs) / n, 2),
        "pruned_mean_drafts": round(sum(b["num_drafts"] for _, b in pairs) / n, 2),
        "baseline_mean_gen_tok": mean([a["total_gen_tokens"] for a, _ in pairs]),
        "pruned_mean_gen_tok": mean([b["total_gen_tokens"] for _, b in pairs]),
        "pruned_mean_pruned_tok": mean([b.get("pruned_draft_tokens", 0) for _, b in pairs]),
        "pruned_hallucinated_sync_pct": pct(sum(b["hallucinated_file_sync"] > 0 for _, b in pairs)),
        "identical_first2_drafts_pct": pct(identical_d1_d2),
    }


def main() -> None:
    """Pair baseline and draft-pruning rollouts, print stratified comparison, and optionally save JSON."""
    parser = argparse.ArgumentParser(description="Paired baseline vs draft-pruning comparison.")
    parser.add_argument("--baseline", required=True, help="Unpruned baseline eval directory or eval_traces.jsonl.")
    parser.add_argument("--pruned", required=True, help="Draft-pruning eval directory or eval_traces.jsonl.")
    parser.add_argument("--out", default="", help="Optional JSON output path.")
    args = parser.parse_args()

    baseline = load_traces(Path(args.baseline))
    pruned = load_traces(Path(args.pruned))
    keys = sorted(set(baseline) & set(pruned))
    pairs = [(baseline[k], pruned[k]) for k in keys]

    slices = {
        "all": pairs,
        "baseline_0_or_1_draft": [(a, b) for a, b in pairs if a["num_drafts"] <= 1],
        "baseline_2plus_drafts": [(a, b) for a, b in pairs if a["num_drafts"] >= 2],
        "baseline_3plus_drafts": [(a, b) for a, b in pairs if a["num_drafts"] >= 3],
        "any_3plus_drafts": [(a, b) for a, b in pairs if max(a["num_drafts"], b["num_drafts"]) >= 3],
    }

    pruned_only = [
        {
            "sample_id": a["sample_id"],
            "rollout_idx": a.get("rollout_idx", 0),
            "baseline_drafts": a["draft_word_traj"],
            "pruned_drafts": b["draft_word_traj"],
            "baseline_tok": a["total_gen_tokens"],
            "pruned_tok": b["total_gen_tokens"],
            "baseline_budget": a["hit_budget"],
            "pruned_budget": b["hit_budget"],
        }
        for a, b in pairs
        if (not a["math_on_draft"]) and b["math_on_draft"]
    ]
    baseline_only = [
        {
            "sample_id": a["sample_id"],
            "rollout_idx": a.get("rollout_idx", 0),
            "baseline_drafts": a["draft_word_traj"],
            "pruned_drafts": b["draft_word_traj"],
            "baseline_tok": a["total_gen_tokens"],
            "pruned_tok": b["total_gen_tokens"],
            "baseline_budget": a["hit_budget"],
            "pruned_budget": b["hit_budget"],
        }
        for a, b in pairs
        if a["math_on_draft"] and (not b["math_on_draft"])
    ]

    report = {
        "baseline": str(Path(args.baseline).resolve()),
        "pruned": str(Path(args.pruned).resolve()),
        "n_paired": len(pairs),
        "slices": {name: summarize_slice(sub) for name, sub in slices.items()},
        "pruned_wins_sample": pruned_only[:15],
        "baseline_wins_sample": baseline_only[:15],
    }
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
