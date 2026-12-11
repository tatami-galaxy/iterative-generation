#!/usr/bin/env python3
"""Prepare paired `(draft, cot_only, full_prefix, no_prefix)` items for continuation utility eval.

High-level workflow (see `main()`):
1. Load 500-problem Stage-1 eval traces and their Qwen3.8-27B faithfulness audit verdicts.
2. For each non-final-clean draft transition `(sample_id, v)`:
   - Extract `draft` (`D_v`), `cot_only` (cumulative stripped `C_1..C_v`), and `full_prefix`
     (raw interleaved prefix before `<draft>` of `D_v`, for `v >= 2`).
   - Drop `v >= 2` transitions where post-`v1` CoT (`C_2..C_v`) explicitly refers back to
     earlier drafts/TBDs/tags, or where `cot_only` contains a stray `<draft>` tag.
3. Emit paired items (`draft`, `cot_only`, and `full_prefix` for `v >= 2`) plus one `no_prefix`
   baseline item per unique `sample_id`, attaching faithfulness verdicts and length/outcome metadata.
4. Save `items.jsonl`, `dropped_items.jsonl`, and `prep_summary.json`.

Example:
    uv run python -m expts.continuation_eval.prepare_items \
        --eval-dir /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-no-sysprompt/eval/final_nosys_val500_t16384_s42 \
        --out-dir /data/ujan/iterative-generation/outputs/continuation_eval/sft_nosys_val500
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
from typing import Any

from utils.draft_faith.audit_faithfulness import SYNCED_DRAFT_END_RE, extract_transitions
from utils.trace_utils import check_math_match_verify, draft_is_incomplete, extract_boxed


DEFAULT_EVAL_DIR = (
    "/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-no-sysprompt/eval/"
    "final_nosys_val500_t16384_s42"
)
DEFAULT_OUT_DIR = "/data/ujan/iterative-generation/outputs/continuation_eval/sft_nosys_val500"

# Patterns detecting explicit references to earlier drafts, placeholders, or sync mechanics in C_2..C_v.
POST1_DRAFT_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("tbd_placeholder", re.compile(r"(?:\bTBD\b|\bTODO\b|placeholder|\[[^\]]*\b(?:tbd|todo|in progress)\b[^\]]*\])", re.I)),
    ("draft_word", re.compile(r"\bdrafts?\b|\bdrafting\b", re.I)),
    ("response_txt", re.compile(r"\bresponse\.txt\b", re.I)),
    ("file_sync_or_tags", re.compile(r"\bfile[_ -]?sync\b|<draft|</draft|<done|\bsync(?:ed|ing)?\b", re.I)),
    (
        "update_response",
        re.compile(
            r"\b(?:update|revise|refine|edit|overwrite|finalize|polish|clean up)\s+"
            r"(?:the\s+|our\s+|my\s+)?(?:response|solution|output|file|document)\b",
            re.I,
        ),
    ),
    ("version_ref", re.compile(r"\bversion\s+\d+\b", re.I)),
    ("in_response", re.compile(r"\bin (?:the |our |my )?(?:response|current solution|file)\b", re.I)),
    ("fill_in", re.compile(r"\bfill(?:ing)?\s+in\b", re.I)),
)


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for continuation-eval dataset preparation."""
    parser = argparse.ArgumentParser(description="Build paired continuation-eval items from audited Stage-1 traces.")
    parser.add_argument(
        "--eval-dir",
        default=DEFAULT_EVAL_DIR,
        help="Eval directory containing `eval_traces.jsonl` and `audit_qwen3.8_27b/audit_transitions.jsonl`.",
    )
    parser.add_argument(
        "--traces-jsonl",
        default="",
        help="Optional direct path to traces JSONL (supports both student eval_traces.jsonl and teacher sft_filtered.jsonl).",
    )
    parser.add_argument(
        "--split-manifest",
        default="",
        help="Optional split_manifest.json; when set, keeps only sample_ids in `val_ids`.",
    )
    parser.add_argument(
        "--audit-jsonl",
        default="",
        help="Optional explicit path to `audit_transitions.jsonl` (defaults to `<eval-dir>/audit_qwen3.8_27b/audit_transitions.jsonl`).",
    )
    parser.add_argument("--source-name", default="", help="Short source label (defaults to parent run folder name).")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR, help="Output directory for items.jsonl and summary.")
    parser.add_argument(
        "--filter-post1-refs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Drop v>=2 transitions whose post-v1 CoT refers to earlier drafts/TBDs/tags (default: True).",
    )
    return parser.parse_args()


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read all non-empty JSON lines from `path`."""
    with path.open("r", encoding="utf-8") as fin:
        return [json.loads(line) for line in fin if line.strip()]


def load_audit_verdicts(audit_path: Path) -> dict[tuple[str, int], dict[str, Any]]:
    """Load Qwen faithfulness audit verdicts indexed by `(sample_id, draft_version)`."""
    if not audit_path.is_file():
        return {}
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for rec in load_jsonl(audit_path):
        if rec.get("parse_ok") and rec.get("verdict") is not None:
            out[(rec["sample_id"], int(rec["draft_version"]))] = rec["verdict"]
    return out


def match_post1_draft_refs(post1_text: str) -> list[str]:
    """Return names of any draft/placeholder/harness reference patterns matched in post-v1 CoT."""
    return [name for name, pat in POST1_DRAFT_REF_PATTERNS if pat.search(post1_text)]


def extract_full_prefixes(trace: dict[str, Any]) -> dict[int, str]:
    """Extract raw interleaved prefix before `<draft>` of each version `v` (stripping `<think>` and `<file_sync>`)."""
    raw = trace.get("assistant_trace", "")
    prefixes: dict[int, str] = {}
    for match in SYNCED_DRAFT_END_RE.finditer(raw):
        ver = int(match.group(1))
        close_pos = match.start()
        open_idx = raw.rfind("<draft>", 0, close_pos)
        if open_idx == -1:
            continue
        pref = raw[:open_idx]
        pref = re.sub(r"<file_sync>.*?</file_sync>\n?", "", pref, flags=re.S)
        pref = re.sub(r"^\s*<think>\s*", "", pref)
        prefixes[ver] = pref.strip()
    return prefixes


def summarize_faithfulness(verdict: dict[str, Any] | None) -> tuple[bool | None, bool | None]:
    """Compute `(draft_faithful, draft_strict_faithful)` matching `expts/state_eval/prepare_items.py`."""
    if verdict is None:
        return None, None
    faithful = (
        verdict["solved_ahead"] != "major"
        and not verdict["contradicts_thoughts"]
        and not verdict["style_leak"]
    )
    strict_faithful = (
        verdict["solved_ahead"] == "none"
        and not verdict["contradicts_thoughts"]
        and not verdict["dropped_settled_work"]
        and not verdict["style_leak"]
    )
    return faithful, strict_faithful


def build_items(
    traces: list[dict[str, Any]],
    audits: dict[tuple[str, int], dict[str, Any]],
    source_name: str,
    filter_post1_refs: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Build paired continuation items, dropped transition log, and summary statistics."""
    items: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    no_prefix_by_sid: dict[str, dict[str, Any]] = {}

    skipped_final_clean = 0
    drop_reasons = Counter()
    kept_pairs = 0
    kept_by_ver = Counter()
    kept_by_stage = Counter()
    kept_by_faith = Counter()

    for trace in traces:
        sid = trace["sample_id"]
        nd = int(trace.get("num_drafts", len(trace.get("drafts", []))))
        if nd == 0:
            continue

        # Normalize metadata across student `eval_traces.jsonl` and teacher `sft_filtered.jsonl` schemas.
        meta = trace.get("metadata") or {}
        gt = trace["ground_truth"] if "ground_truth" in trace else meta["final_answer"]
        difficulty = trace["difficulty"] if "difficulty" in trace else meta.get("difficulty")
        question = trace["question"]
        if "clean_done" in trace:
            clean_done = bool(trace["clean_done"])
            hit_budget = bool(trace.get("hit_budget", False))
            trace_math_pass = bool(trace.get("math_on_draft", False))
        else:
            hit_budget = bool(trace.get("hit_max_steps", False))
            clean_done = (not hit_budget) and trace.get("assistant_trace", "").rstrip().endswith("</think>\n<done/>")
            trace_math_pass = bool(trace.get("answer_match", False))

        pending_trs = extract_transitions(trace, grounding_mode="pending")
        cum_trs = extract_transitions(trace, grounding_mode="cumulative")
        full_prefixes = extract_full_prefixes(trace)

        post1_chunks: list[str] = []
        for p_tr, c_tr in zip(pending_trs, cum_trs, strict=True):
            v = p_tr.draft_version
            if v >= 2 and p_tr.grounding_thoughts.strip():
                post1_chunks.append(p_tr.grounding_thoughts.strip())

            # Exclude completed final drafts (they normally already contain the final answer).
            if (v == nd and clean_done) or p_tr.is_final_pass:
                skipped_final_clean += 1
                continue

            stage = "intermediate" if v < nd else ("last_timeout" if hit_budget else "last_incomplete")
            draft_text = c_tr.new_draft.strip()
            cot_text = c_tr.grounding_thoughts.strip()
            if v >= 2 and v not in full_prefixes:
                raise ValueError(f"{sid} v{v}: failed to extract full_prefix from assistant_trace.")
            full_pref_text = full_prefixes.get(v, cot_text)

            # Check post-v1 draft/TBD back-references and stray <draft> tags in stripped CoT.
            reasons: list[str] = []
            if "<draft" in cot_text or "</draft" in cot_text:
                reasons.append("stray_draft_tag_in_cot")
            if v >= 2:
                post1_text = "\n\n".join(post1_chunks)
                ref_hits = match_post1_draft_refs(post1_text)
                if ref_hits:
                    reasons.extend(f"post1_ref:{h}" for h in ref_hits)

            verdict = audits.get((sid, v))
            draft_faithful, draft_strict_faithful = summarize_faithfulness(verdict)

            if filter_post1_refs and reasons:
                for r in reasons:
                    drop_reasons[r] += 1
                dropped.append(
                    {
                        "sample_id": sid,
                        "draft_version": v,
                        "num_drafts": nd,
                        "stage": stage,
                        "reasons": reasons,
                        "draft_faithful": draft_faithful,
                    }
                )
                continue

            if not draft_text or not cot_text:
                drop_reasons["empty_prefix"] += 1
                dropped.append({"sample_id": sid, "draft_version": v, "stage": stage, "reasons": ["empty_prefix"]})
                continue

            # Precompute draft/CoT answer-leakage and length flags for clean stratification in analysis.
            draft_boxed = extract_boxed(draft_text)
            cot_boxed = extract_boxed(cot_text)
            draft_boxed_correct = check_math_match_verify(draft_text, gt) if draft_boxed is not None else False
            draft_words = len(draft_text.split())
            cot_words = len(cot_text.split())

            pair_id = f"{source_name}__{sid}__v{v}"
            shared_meta = {
                "pair_id": pair_id,
                "source": source_name,
                "sample_id": sid,
                "question": question,
                "ground_truth": gt,
                "difficulty": difficulty,
                "draft_version": v,
                "num_drafts": nd,
                "stage": stage,
                "trace_math_pass": trace_math_pass,
                "trace_clean_done": clean_done,
                "trace_hit_budget": hit_budget,
                "draft_has_tbd": draft_is_incomplete(draft_text),
                "draft_has_boxed": draft_boxed is not None,
                "draft_boxed_correct": draft_boxed_correct,
                "cot_has_boxed": cot_boxed is not None,
                "draft_word_count": draft_words,
                "cot_word_count": cot_words,
                "draft_faithful": draft_faithful,
                "draft_strict_faithful": draft_strict_faithful,
                "audit_verdict": verdict,
            }

            # Arm 1: Structured draft D_v only.
            items.append(
                {
                    "item_id": f"{source_name}__draft__{sid}__v{v}",
                    "arm": "draft",
                    "prefix_text": draft_text,
                    "prefix_word_count": draft_words,
                    **shared_meta,
                }
            )
            # Arm 2: Cumulative stripped CoT C_1..C_v.
            items.append(
                {
                    "item_id": f"{source_name}__cot_only__{sid}__v{v}",
                    "arm": "cot_only",
                    "prefix_text": cot_text,
                    "prefix_word_count": cot_words,
                    **shared_meta,
                }
            )
            # Arm 3: Full interleaved prefix before D_v (only distinct from cot_only when v >= 2).
            if v >= 2:
                items.append(
                    {
                        "item_id": f"{source_name}__full_prefix__{sid}__v{v}",
                        "arm": "full_prefix",
                        "prefix_text": full_pref_text,
                        "prefix_word_count": len(full_pref_text.split()),
                        **shared_meta,
                    }
                )

            # Register unique problem for the `no_prefix` baseline arm.
            if sid not in no_prefix_by_sid:
                no_prefix_by_sid[sid] = {
                    "item_id": f"{source_name}__no_prefix__{sid}",
                    "pair_id": None,
                    "arm": "no_prefix",
                    "source": source_name,
                    "sample_id": sid,
                    "question": question,
                    "ground_truth": gt,
                    "difficulty": difficulty,
                    "draft_version": 0,
                    "num_drafts": nd,
                    "stage": "baseline",
                    "trace_math_pass": trace_math_pass,
                    "trace_clean_done": clean_done,
                    "trace_hit_budget": hit_budget,
                    "draft_has_tbd": False,
                    "draft_has_boxed": False,
                    "draft_boxed_correct": False,
                    "cot_has_boxed": False,
                    "draft_word_count": 0,
                    "cot_word_count": 0,
                    "draft_faithful": None,
                    "draft_strict_faithful": None,
                    "audit_verdict": None,
                    "prefix_text": "",
                    "prefix_word_count": 0,
                }

            kept_pairs += 1
            kept_by_ver[f"v{v}" if v <= 3 else "v4+"] += 1
            kept_by_stage[stage] += 1
            if draft_faithful is True:
                kept_by_faith["faithful"] += 1
                if draft_strict_faithful:
                    kept_by_faith["strict_faithful"] += 1
            elif draft_faithful is False:
                kept_by_faith["unfaithful"] += 1
                if verdict and verdict.get("contradicts_thoughts"):
                    kept_by_faith["unfaithful_contradicts"] += 1
                if verdict and verdict.get("solved_ahead") == "major":
                    kept_by_faith["unfaithful_major_sa"] += 1
            else:
                kept_by_faith["unaudited"] += 1

    # Append `no_prefix` baseline items in deterministic `sample_id` order.
    for sid in sorted(no_prefix_by_sid):
        items.append(no_prefix_by_sid[sid])

    def word_quantiles(vals: list[int]) -> dict[str, float]:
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

    summary = {
        "source_name": source_name,
        "filter_post1_refs": filter_post1_refs,
        "num_input_traces": len(traces),
        "skipped_final_clean": skipped_final_clean,
        "dropped_transitions": len(dropped),
        "drop_reasons": dict(drop_reasons.most_common()),
        "kept_pairs": kept_pairs,
        "unique_problems": len(no_prefix_by_sid),
        "total_items": len(items),
        "items_by_arm": dict(Counter(it["arm"] for it in items)),
        "kept_by_version": {k: kept_by_ver[k] for k in ("v1", "v2", "v3", "v4+") if kept_by_ver[k]},
        "kept_by_stage": dict(kept_by_stage),
        "kept_by_faithfulness": dict(kept_by_faith),
        "prefix_word_counts_by_arm": {
            arm: word_quantiles([it["prefix_word_count"] for it in items if it["arm"] == arm])
            for arm in ("draft", "cot_only", "full_prefix")
        },
    }
    return items, dropped, summary


def main() -> None:
    """Load audited Stage-1 traces, filter post-v1 draft refs, and export continuation items."""
    args = parse_args()
    eval_dir = Path(args.eval_dir)
    traces_path = Path(args.traces_jsonl) if args.traces_jsonl else (eval_dir / "eval_traces.jsonl")
    audit_path = Path(args.audit_jsonl) if args.audit_jsonl else (eval_dir / "audit_qwen3.8_27b" / "audit_transitions.jsonl")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    source_name = args.source_name or (traces_path.parent.name if args.traces_jsonl else eval_dir.parent.parent.name)
    traces = load_jsonl(traces_path)
    if args.split_manifest:
        manifest = json.loads(Path(args.split_manifest).read_text(encoding="utf-8"))
        val_order = list(manifest["val_ids"])
        by_id = {t["sample_id"]: t for t in traces}
        traces = [by_id[sid] for sid in val_order if sid in by_id]
    audits = load_audit_verdicts(audit_path)

    items, dropped, summary = build_items(
        traces=traces,
        audits=audits,
        source_name=source_name,
        filter_post1_refs=args.filter_post1_refs,
    )
    summary["traces_jsonl"] = str(traces_path.resolve())
    summary["split_manifest"] = str(Path(args.split_manifest).resolve()) if args.split_manifest else None
    summary["audit_jsonl"] = str(audit_path.resolve()) if audit_path.is_file() else None

    items_path = out_dir / "items.jsonl"
    with items_path.open("w", encoding="utf-8") as fout:
        for it in items:
            fout.write(json.dumps(it, ensure_ascii=False) + "\n")

    dropped_path = out_dir / "dropped_items.jsonl"
    with dropped_path.open("w", encoding="utf-8") as fout:
        for rec in dropped:
            fout.write(json.dumps(rec, ensure_ascii=False) + "\n")

    summary_path = out_dir / "prep_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(summary, indent=2))
    print(f"Wrote {len(items)} items to {items_path}")


if __name__ == "__main__":
    main()
