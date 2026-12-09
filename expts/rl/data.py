"""DeepMath-103K prompt dataset builder for Stage-1 GRPO, strictly disjoint from held-out val."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Any

from datasets import Dataset, load_dataset

from utils.prompts import REASONER_SYSTEM_PROMPT
from utils.trace_utils import is_verifiable_math_row

from .config import DataConfig


def normalize_question(question: str) -> str:
    """Normalize whitespace and casing for exact duplicate-question exclusion against held-out val."""
    return re.sub(r"\s+", " ", question.strip()).lower()


def _make_prompt_messages(question: str, use_system_prompt: bool) -> list[dict[str, str]]:
    """Build chat messages for a single math question with optional Stage-1 reasoner system prompt."""
    messages = [{"role": "user", "content": question}]
    if use_system_prompt:
        messages.insert(0, {"role": "system", "content": REASONER_SYSTEM_PROMPT})
    return messages


def _load_val_records(
    split_manifest_path: Path,
    val_data_path: Path,
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    """Load all held-out val records from `split_manifest.json` + `sft_filtered.jsonl`."""
    manifest = json.loads(split_manifest_path.read_text(encoding="utf-8"))
    val_ids: list[str] = list(manifest["val_ids"])
    val_id_set = set(val_ids)

    by_id: dict[str, dict[str, Any]] = {}
    if val_data_path.is_file():
        with val_data_path.open("r", encoding="utf-8") as fin:
            for line in fin:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec["sample_id"] in val_id_set:
                    by_id[rec["sample_id"]] = rec
                if len(by_id) == len(val_id_set):
                    break

    ordered = [by_id[sid] for sid in val_ids if sid in by_id]
    val_norm_qs = {normalize_question(rec["question"]) for rec in ordered}
    return ordered, val_id_set, val_norm_qs


def _load_sft_sample_ids(exclude_sft_traces: str) -> set[str]:
    """Read sample IDs from the SFT 20k raw traces file so RL can train on unseen prompts."""
    if not exclude_sft_traces:
        return set()
    path = Path(exclude_sft_traces)
    if not path.is_file():
        raise FileNotFoundError(f"exclude_sft_traces file not found: {path}")
    ids: set[str] = set()
    with path.open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            rec = json.loads(line)
            if sid := rec.get("sample_id"):
                ids.add(sid)
    return ids


def load_rl_datasets(
    data_config: DataConfig,
) -> tuple[Dataset, Dataset | None, dict[str, Any], dict[str, Any]]:
    """Build `(train_ds, eval_ds, manifest, metadata)` for Stage-1 outcome GRPO.

    - `train_ds` draws verifiable DeepMath-103K prompts in `[diff_min, diff_max]`, excluding all
      held-out `val_ids` (plus any normalized-question duplicates of val) and optionally all
      SFT 20k raw trace IDs.
    - `eval_ds` takes the first `eval_size` problems from `split_manifest.json`'s `val_ids`.
    """
    val_records, val_id_set, val_norm_qs = _load_val_records(
        Path(data_config.split_manifest),
        Path(data_config.val_data_path),
    )
    sft_excluded_ids = _load_sft_sample_ids(data_config.exclude_sft_traces)

    # 1. Build training prompt pool from DeepMath-103K (strictly disjoint from held-out val).
    raw_ds = load_dataset(data_config.dataset_name, split="train")
    train_rows: list[dict[str, Any]] = []
    seen_norm_qs: set[str] = set(val_norm_qs)
    excluded_val = 0
    excluded_sft = 0
    excluded_dup = 0

    for idx, row in enumerate(raw_ds):
        diff = row.get("difficulty")
        ans = (row.get("final_answer") or "").strip()
        q = (row.get("question") or "").strip()
        if diff is None or not (data_config.diff_min <= float(diff) <= data_config.diff_max):
            continue
        if not is_verifiable_math_row(q, ans):
            continue

        sid = f"deepmath_{idx:05d}"
        if sid in val_id_set:
            excluded_val += 1
            continue
        if sid in sft_excluded_ids:
            excluded_sft += 1
            continue
        norm_q = normalize_question(q)
        if norm_q in seen_norm_qs:
            excluded_dup += 1
            continue
        seen_norm_qs.add(norm_q)

        train_rows.append(
            {
                "sample_id": sid,
                "prompt": _make_prompt_messages(q, data_config.use_system_prompt),
                "question": q,
                "ground_truth": ans,
                "difficulty": float(diff),
            }
        )

    rng = random.Random(data_config.data_shuffle_seed)
    rng.shuffle(train_rows)
    if data_config.max_train_samples is not None:
        train_rows = train_rows[: data_config.max_train_samples]
    if not train_rows:
        raise ValueError("RL training dataset is empty after filtering.")

    # 2. Build held-out periodic eval dataset from the exact val_ids in split_manifest.json.
    eval_rows: list[dict[str, Any]] = []
    if data_config.eval_size > 0:
        for rec in val_records[: data_config.eval_size]:
            q = rec["question"]
            eval_rows.append(
                {
                    "sample_id": rec["sample_id"],
                    "prompt": _make_prompt_messages(q, data_config.use_system_prompt),
                    "question": q,
                    "ground_truth": rec["metadata"]["final_answer"],
                    "difficulty": float(rec["metadata"]["difficulty"]),
                }
            )

    train_ds = Dataset.from_list(train_rows)
    eval_ds = Dataset.from_list(eval_rows) if eval_rows else None

    manifest = {
        "dataset_name": data_config.dataset_name,
        "diff_min": data_config.diff_min,
        "diff_max": data_config.diff_max,
        "data_shuffle_seed": data_config.data_shuffle_seed,
        "train_count": len(train_rows),
        "eval_count": len(eval_rows),
        "eval_ids": [r["sample_id"] for r in eval_rows],
        "train_ids": [r["sample_id"] for r in train_rows],
    }
    metadata = {
        "dataset_name": data_config.dataset_name,
        "diff_min": data_config.diff_min,
        "diff_max": data_config.diff_max,
        "use_system_prompt": data_config.use_system_prompt,
        "split_manifest": str(Path(data_config.split_manifest).resolve()),
        "exclude_sft_traces": data_config.exclude_sft_traces,
        "train_count": len(train_rows),
        "eval_count": len(eval_rows),
        "excluded_val": excluded_val,
        "excluded_sft": excluded_sft,
        "excluded_dup_question": excluded_dup,
    }
    return train_ds, eval_ds, manifest, metadata
