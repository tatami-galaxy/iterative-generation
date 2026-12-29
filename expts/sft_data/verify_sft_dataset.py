"""Recheck the final drafts in an existing SFT dataset without changing any other filters."""

import argparse
from collections import Counter
import json
from pathlib import Path
from typing import Any

from utils.trace_utils import check_math_match_verify, extract_boxed


def rejection_reason(trace: dict[str, Any]) -> str | None:
    """Regrade DeepMath targets without trusting historical answer_match or sft_valid flags."""
    if trace.get("source") != "deepmath":
        return None
    drafts = trace["drafts"]
    final = drafts[-1]["content"] if drafts else ""
    if final != trace["final_response"]:
        raise ValueError(f"{trace['sample_id']}: final_response differs from the last synced draft")
    if not extract_boxed(final):
        return "no_box"
    if not check_math_match_verify(final, trace["metadata"]["final_answer"]):
        return "boxed_verification_failed"
    return None


def main() -> None:
    """Write a clean copy in source order and report exclusions by the original split."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--split-manifest", type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads(args.split_manifest.read_text(encoding="utf-8"))
    train_ids = set(manifest["train_ids"])
    val_ids = set(manifest["val_ids"])
    if train_ids & val_ids:
        raise ValueError("Train and validation IDs overlap")

    out = args.input.parent / "boxed" / args.input.name
    out.parent.mkdir(parents=True, exist_ok=True)
    counts = {"train": Counter(), "val": Counter()}
    rejected = []
    with args.input.open(encoding="utf-8") as src, out.open("w", encoding="utf-8") as dst:
        for line in src:
            if not line.strip():
                continue
            trace = json.loads(line)
            sid = trace["sample_id"]
            if sid not in train_ids and sid not in val_ids:
                raise ValueError(f"{sid} is missing from the split manifest")
            split = "val" if sid in val_ids else "train"
            reason = rejection_reason(trace)
            counts[split][reason or "kept"] += 1
            if reason:
                rejected.append({"sample_id": sid, "split": split, "reason": reason})
            else:
                dst.write(line)

    summary = {
        "input": str(args.input.resolve()),
        "split_manifest": str(args.split_manifest.resolve()),
        "counts": counts,
        "rejected": rejected,
    }
    report = out.with_name(f"{out.stem}_summary.json")
    report.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(out, json.dumps(counts))


if __name__ == "__main__":
    main()
