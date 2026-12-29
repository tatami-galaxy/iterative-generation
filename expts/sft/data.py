"""Dataset loading, stratified splitting, tokenization, and `<file_sync>` loss masking."""

from __future__ import annotations

from collections import defaultdict
import json
import random
import re
from pathlib import Path
from typing import Any

from datasets import Dataset
from transformers import PreTrainedTokenizerBase

from expts.sft_data.verify_sft_dataset import rejection_reason
from .config import DataConfig

# Matches environment-injected `<file_sync>` tags including their trailing newline.
# Starting at `<file_sync>` (not the preceding `\n`) avoids splitting `>\n` at the end of `</draft>\n`.
FILE_SYNC_SPAN_RE = re.compile(r"<file_sync>.*?</file_sync>\n", flags=re.S)

# Some chat templates (e.g. Qwen3.5) append an empty `<think>\n\n</think>\n\n` block when
# `enable_thinking` is unset. Strip it so prompts consistently end right after `assistant\n`
# and `<think>\n` stays in the trained assistant trace.
EMPTY_THINK_SUFFIX_RE = re.compile(r"<think>\s*</think>\s*$")


def render_generation_prompt(
    tokenizer: PreTrainedTokenizerBase,
    messages: list[dict[str, str]],
) -> str:
    """Render a chat generation prompt ending right before the assistant turn."""
    prompt = tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True,
    )
    return EMPTY_THINK_SUFFIX_RE.sub("", prompt)


def resolve_eos_text(tokenizer: PreTrainedTokenizerBase) -> str:
    """Return `<|im_end|>` when it is a single special token in the tokenizer, else `eos_token`."""
    im_end_ids = tokenizer.encode("<|im_end|>", add_special_tokens=False)
    if len(im_end_ids) == 1:
        return "<|im_end|>"
    if tokenizer.eos_token:
        return tokenizer.eos_token
    raise ValueError("Tokenizer has neither single-token `<|im_end|>` nor `eos_token`.")


def load_jsonl_records(data_path: Path) -> list[dict[str, Any]]:
    """Read all non-empty JSON lines from `data_path`."""
    with data_path.open("r", encoding="utf-8") as fin:
        return [json.loads(line) for line in fin if line.strip()]


def split_records(
    records: list[dict[str, Any]],
    val_size: int,
    split_seed: int,
    split_manifest_path: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Split records deterministically into `(train, val, manifest)` stratified by `num_drafts`."""
    if split_manifest_path is not None:
        manifest = json.loads(Path(split_manifest_path).read_text(encoding="utf-8"))
        by_id = {rec["sample_id"]: rec for rec in records}
        train_recs = [by_id[sid] for sid in manifest["train_ids"] if sid in by_id]
        val_recs = [by_id[sid] for sid in manifest["val_ids"] if sid in by_id]
        return train_recs, val_recs, manifest

    if val_size == 0:
        train_ids = [rec["sample_id"] for rec in records]
        manifest = {"split_seed": split_seed, "val_size": 0, "train_ids": train_ids, "val_ids": []}
        return list(records), [], manifest

    if val_size >= len(records):
        raise ValueError(f"val_size ({val_size}) must be smaller than dataset size ({len(records)}).")

    rng = random.Random(split_seed)
    buckets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        buckets[int(rec["num_drafts"])].append(rec)

    # Allocate validation examples proportionally across `num_drafts` strata.
    total = len(records)
    alloc: dict[int, int] = {}
    for nd, items in buckets.items():
        rng.shuffle(items)
        alloc[nd] = max(1, round(val_size * len(items) / total))

    diff = sum(alloc.values()) - val_size
    for nd in sorted(buckets, key=lambda k: len(buckets[k]), reverse=True):
        if diff == 0:
            break
        if diff > 0 and alloc[nd] > 1:
            alloc[nd] -= 1
            diff -= 1
        elif diff < 0 and alloc[nd] < len(buckets[nd]):
            alloc[nd] += 1
            diff += 1

    train_recs: list[dict[str, Any]] = []
    val_recs: list[dict[str, Any]] = []
    for nd in sorted(buckets):
        k_val = alloc[nd]
        val_recs.extend(buckets[nd][:k_val])
        train_recs.extend(buckets[nd][k_val:])

    rng.shuffle(train_recs)
    rng.shuffle(val_recs)
    manifest = {
        "split_seed": split_seed,
        "val_size": len(val_recs),
        "train_ids": [rec["sample_id"] for rec in train_recs],
        "val_ids": [rec["sample_id"] for rec in val_recs],
    }
    return train_recs, val_recs, manifest


def build_masked_example(
    trace: dict[str, Any],
    tokenizer: PreTrainedTokenizerBase,
    eos_text: str,
    mask_file_sync: bool,
    use_system_prompt: bool = True,
) -> tuple[dict[str, list[int]], dict[str, int]]:
    """Tokenize one trace and build SFT `labels` with `-100` on non-assistant spans.

    Sequence layout and loss mask (`labels[i] = -100` is ignored by cross-entropy, while
    `input_ids[i]` remains visible as conditioning context for subsequent tokens):
      - `[MASKED -100]` Prompt (optional system + user question) up through `<|im_start|>assistant\\n`
      - `[TRAINED]`     `<think>\\n`, reasoning chunks, `<draft>\\n...\\n</draft>\\n`
      - `[MASKED -100]` `<file_sync>...</file_sync>\\n` (environment-injected confirmation)
      - `[TRAINED]`     Post-sync reasoning, final draft, `</think>\\n<done/><|im_end|>`

    Note: HF/TRL shifts `logits[:-1]` against `labels[1:]` internally, so setting
    `labels[i] = -100` removes the loss for *predicting* token `i` while still letting
    token `i` appear in the prefix when predicting later trained tokens.
    """
    # 1. Render the full conversation string once. We leave `enable_thinking` unset (and strip
    #    any empty `<think></think>` suffix) so `<think>\n` stays inside `target` (trained).
    messages = [{"role": "user", "content": trace["question"]}]
    if use_system_prompt:
        messages.insert(0, {"role": "system", "content": trace["system_prompt"]})
    prompt = render_generation_prompt(tokenizer, messages)
    target = trace["assistant_trace"] + eos_text
    full_text = prompt + target

    # 2. Tokenize the full string in one pass with character offsets so BPE merges match
    #    inference exactly and we can map character spans back to token indices.
    enc = tokenizer(full_text, add_special_tokens=False, return_offsets_mapping=True)
    input_ids: list[int] = enc["input_ids"]
    offsets: list[tuple[int, int]] = enc["offset_mapping"]
    prompt_end = len(prompt)

    # 3. Collect sorted, non-overlapping `[start, end)` character spans in `full_text` to mask:
    #    - span 0: the system+user prompt `[0, prompt_end)`
    #    - spans 1..N: each environment-injected `<file_sync>...</file_sync>\n` inside `target`
    #      (shifted by `prompt_end` into `full_text` coordinates).
    masked_spans: list[tuple[int, int]] = [(0, prompt_end)]
    sync_spans: list[tuple[int, int]] = []
    if mask_file_sync:
        sync_spans = [(m.start() + prompt_end, m.end() + prompt_end) for m in FILE_SYNC_SPAN_RE.finditer(target)]
        expected_drafts = int(trace["num_drafts"])
        if len(sync_spans) != expected_drafts:
            raise ValueError(
                f"{trace['sample_id']}: found {len(sync_spans)} <file_sync> spans, expected {expected_drafts}."
            )
        masked_spans.extend(sync_spans)

    # 4. Assert that every masked span starts and ends on exact BPE token boundaries.
    #    This fails loudly if a tokenizer ever merges a character from `</draft>\n` or
    #    the next `<think>` word into a `<file_sync>` token, preventing accidental masking
    #    of assistant tokens. Allow a pure-newline merge at `sp_end` (e.g. Qwen2/Qwen3.5
    #    merging `</file_sync>\n` with a following blank-line `\n` into `\n\n` or `>\n\n`),
    #    keeping that straddling newline token masked (`-100`).
    starts = {s for s, _ in offsets}
    ends = {e for _, e in offsets}
    if prompt_end not in starts:
        raise ValueError(f"{trace['sample_id']}: prompt boundary does not align with a token start.")
    for sp_start, sp_end in sync_spans:
        if sp_start not in starts:
            raise ValueError(f"{trace['sample_id']}: <file_sync> span ({sp_start}, {sp_end}) splits a start token.")
        if sp_end not in ends:
            straddling = [(ts, te) for ts, te in offsets if ts < sp_end < te]
            if not straddling or full_text[sp_end : straddling[0][1]].strip("\n") != "":
                raise ValueError(f"{trace['sample_id']}: <file_sync> span ({sp_start}, {sp_end}) splits a token.")

    # 5. Single-pass sweep over tokens and sorted `masked_spans` to build `labels`.
    #    Start with every token trained (`labels = list(input_ids)`), then set `labels[i] = -100`
    #    whenever token `i`'s char span `[tok_start, tok_end)` overlaps the current masked span.
    labels = list(input_ids)
    span_idx = 0
    prompt_tokens = 0
    sync_tokens = 0
    for i, (tok_start, tok_end) in enumerate(offsets):
        # Advance past any masked spans that ended at or before this token starts.
        while span_idx < len(masked_spans) and masked_spans[span_idx][1] <= tok_start:
            span_idx += 1
        if span_idx < len(masked_spans):
            sp_start, sp_end = masked_spans[span_idx]
            if tok_start < sp_end and tok_end > sp_start:
                labels[i] = -100
                if span_idx == 0:
                    prompt_tokens += 1
                else:
                    sync_tokens += 1

    stats = {
        "total_tokens": len(input_ids),
        "prompt_tokens": prompt_tokens,
        "sync_tokens": sync_tokens,
        "loss_tokens": len(input_ids) - prompt_tokens - sync_tokens,
    }
    return {"input_ids": input_ids, "labels": labels}, stats


def _tokenize_split(
    records: list[dict[str, Any]],
    tokenizer: PreTrainedTokenizerBase,
    eos_text: str,
    mask_file_sync: bool,
    use_system_prompt: bool,
    max_length: int,
    drop_overlong: bool,
) -> tuple[Dataset | None, dict[str, Any]]:
    """Build a tokenized HuggingFace `Dataset` and length/masking summary for one split."""
    if not records:
        return None, {"num_examples": 0}

    examples: list[dict[str, list[int]]] = []
    lengths: list[int] = []
    dropped_overlong = 0
    truncated = 0
    total_tokens = 0
    sync_tokens = 0
    loss_tokens = 0

    for rec in records:
        ex, st = build_masked_example(rec, tokenizer, eos_text, mask_file_sync, use_system_prompt)
        seq_len = st["total_tokens"]
        if seq_len > max_length:
            if drop_overlong:
                dropped_overlong += 1
                continue
            ex = {"input_ids": ex["input_ids"][:max_length], "labels": ex["labels"][:max_length]}
            if all(lbl == -100 for lbl in ex["labels"]):
                dropped_overlong += 1
                continue
            truncated += 1
            seq_len = max_length
            st["loss_tokens"] = sum(1 for lbl in ex["labels"] if lbl != -100)

        examples.append(ex)
        lengths.append(seq_len)
        total_tokens += seq_len
        sync_tokens += st["sync_tokens"]
        loss_tokens += st["loss_tokens"]

    lengths.sort()
    n = len(lengths)
    summary = {
        "num_examples": n,
        "dropped_overlong": dropped_overlong,
        "truncated": truncated,
        "total_tokens": total_tokens,
        "loss_tokens": loss_tokens,
        "masked_file_sync_tokens": sync_tokens,
        "min_length": lengths[0] if n else 0,
        "p50_length": lengths[n // 2] if n else 0,
        "p95_length": lengths[int(n * 0.95)] if n else 0,
        "max_length": lengths[-1] if n else 0,
    }
    return Dataset.from_list(examples), summary


def load_sft_datasets(
    data_config: DataConfig,
    tokenizer: PreTrainedTokenizerBase,
    max_length: int,
) -> tuple[Dataset, Dataset | None, dict[str, Any], dict[str, Any]]:
    """Load `sft_filtered.jsonl`, create/restore train-val split, and return tokenized datasets + metadata."""
    data_path = Path(data_config.data_path)
    records = load_jsonl_records(data_path)
    train_recs, val_recs, manifest = split_records(
        records=records,
        val_size=data_config.val_size,
        split_seed=data_config.split_seed,
        split_manifest_path=data_config.split_manifest,
    )

    # Count rejections against the source file so the count is stable on resume.
    # Keep all val_ids for generation benchmarks even when the teacher target fails.
    rejected_ids = {r["sample_id"] for r in records if rejection_reason(r) is not None}
    train_recs = [r for r in train_recs if r["sample_id"] not in rejected_ids]
    val_recs = [r for r in val_recs if r["sample_id"] not in rejected_ids]
    manifest["train_ids"] = [r["sample_id"] for r in train_recs]
    if data_config.max_train_samples is not None:
        train_recs = train_recs[: data_config.max_train_samples]

    eos_text = resolve_eos_text(tokenizer)
    train_ds, train_stats = _tokenize_split(
        train_recs,
        tokenizer,
        eos_text,
        data_config.mask_file_sync,
        data_config.use_system_prompt,
        max_length,
        data_config.drop_overlong,
    )
    eval_ds, eval_stats = _tokenize_split(
        val_recs,
        tokenizer,
        eos_text,
        data_config.mask_file_sync,
        data_config.use_system_prompt,
        max_length,
        data_config.drop_overlong,
    )
    if train_ds is None or len(train_ds) == 0:
        raise ValueError("Training dataset is empty after filtering.")

    metadata = {
        "data_path": str(data_path.resolve()),
        "total_records": len(records),
        "excluded_by_verifier": len(rejected_ids),
        "val_size": data_config.val_size,
        "split_seed": data_config.split_seed,
        "use_system_prompt": data_config.use_system_prompt,
        "mask_file_sync": data_config.mask_file_sync,
        "drop_overlong": data_config.drop_overlong,
        "max_train_samples": data_config.max_train_samples,
        "eos_text": eos_text,
        "train": train_stats,
        "val": eval_stats,
    }
    return train_ds, eval_ds, manifest, metadata
