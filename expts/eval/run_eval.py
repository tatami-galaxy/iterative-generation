#!/usr/bin/env python3
"""Run a continuation model via offline vLLM on paired `(draft, cot_only, full_prefix, no_prefix)` items.

High-level workflow (see `main()`):
1. Load `items.jsonl` produced by `prepare_items.py` (optionally filtered by `--arms` / `--limit`).
2. Skip already-completed items when `--resume` is set, and save reproducible `eval_config.json`.
3. Load the continuation model into an offline vLLM `LLM` engine (`enable_prefix_caching=True`).
4. Process items in chunks (`--chunk-size`), generating `--k` rollouts per item using neutral
   user-prompt handoff framing (`no_prefix` receives the raw question), scoring each rollout with
   `math_verify`, and streaming results to `rollouts.jsonl` after every chunk.
5. Write an aggregate `eval_summary.json` across all completed records.

Example:
    CUDA_VISIBLE_DEVICES=2 uv run python -m expts.eval.run_eval \
        --items /data/ujan/iterative-generation/outputs/continuation_eval/sft_nosys_val500/items.jsonl \
        --model openbmb/MiniCPM5-2B-SFT \
        --out-dir /data/ujan/iterative-generation/outputs/continuation_eval/sft_nosys_val500/runs/minicpm5_2b_sft \
        --k 4 --max-new-tokens 16384 --temperature 0.6 --top-p 0.95 --resume
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import time
from typing import Any

from transformers import AutoTokenizer
from vllm import LLM, SamplingParams
from vllm.inputs import TokensPrompt

from utils.trace_utils import check_math_match_verify


VALID_ARMS = ("draft", "cot_only", "full_prefix", "no_prefix")

# Neutral user-prompt handoff template shared identically across `draft`, `cot_only`, and `full_prefix`.
CONTINUATION_USER_TEMPLATE = (
    "Solve the following math problem. Some partial work in progress is provided below. "
    "Continue from this work (verifying or correcting it if needed) and determine the final answer.\n\n"
    "## Problem\n{question}\n\n"
    "## Work in Progress\n{prefix_text}"
)

DRAFT_TAG_RE = re.compile(r"</?(?:draft|file_sync)>|<done/>")


@dataclass
class RunEvalConfig:
    """Reproducible settings for offline vLLM continuation-utility evaluation."""

    items: str
    model: str = "openbmb/MiniCPM5-2B-SFT"
    out_dir: str = ""
    arms: list[str] | None = None
    k: int = 4
    max_new_tokens: int = 16384
    max_model_len: int = 36864
    gpu_memory_utilization: float = 0.85
    tensor_parallel_size: int = 1
    temperature: float = 0.6
    top_p: float = 0.95
    seed: int = 42
    chunk_size: int = 128
    limit: int = 0
    resume: bool = False
    save_traces: bool = True


def parse_args() -> RunEvalConfig:
    """Parse CLI arguments into a `RunEvalConfig`."""
    parser = argparse.ArgumentParser(description="Run offline vLLM continuation rollouts on paired items.")
    parser.add_argument("--items", required=True, help="Path to items.jsonl from prepare_items.py.")
    parser.add_argument("--model", default="openbmb/MiniCPM5-2B-SFT", help="HF model ID or local checkpoint dir.")
    parser.add_argument("--out-dir", required=True, help="Output directory for rollouts.jsonl and summaries.")
    parser.add_argument(
        "--arms",
        nargs="*",
        choices=VALID_ARMS,
        default=None,
        help="Optional subset of arms to run (default: all arms in items.jsonl).",
    )
    parser.add_argument("--k", type=int, default=4, help="Number of sampled rollouts per item (default: 4).")
    parser.add_argument("--max-new-tokens", type=int, default=16384, help="Continuation token budget per rollout.")
    parser.add_argument(
        "--max-model-len",
        type=int,
        default=36864,
        help="vLLM context window (default: 36864, accommodates 16k prefix + 16k continuation).",
    )
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.85)
    parser.add_argument("--tensor-parallel-size", type=int, default=1)
    parser.add_argument("--temperature", type=float, default=0.6, help="Sampling temperature (matches eval.py).")
    parser.add_argument("--top-p", type=float, default=0.95, help="Nucleus sampling top_p (matches eval.py).")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--chunk-size", type=int, default=128, help="Items per vLLM generate batch / disk flush.")
    parser.add_argument("--limit", type=int, default=0, help="Optional cap on number of items (0 = all).")
    parser.add_argument("--resume", action="store_true", help="Skip items already completed in rollouts.jsonl.")
    parser.add_argument(
        "--save-traces",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Save full assistant trace text per rollout (default: True).",
    )
    ns = parser.parse_args()
    return RunEvalConfig(**vars(ns))


def build_prompt_messages(item: dict[str, Any]) -> list[dict[str, str]]:
    """Build chat messages for one item (`no_prefix` uses raw question; prefix arms share a neutral wrapper)."""
    if item["arm"] == "no_prefix":
        return [{"role": "user", "content": item["question"]}]
    content = CONTINUATION_USER_TEMPLATE.format(
        question=item["question"],
        prefix_text=item["prefix_text"],
    )
    return [{"role": "user", "content": content}]


def render_prompt_token_ids(tokenizer: AutoTokenizer, item: dict[str, Any]) -> list[int]:
    """Render and tokenize an item's prompt with `add_special_tokens=False` to avoid double-BOS."""
    rendered = tokenizer.apply_chat_template(
        build_prompt_messages(item),
        tokenize=False,
        add_generation_prompt=True,
    )
    return tokenizer.encode(rendered, add_special_tokens=False)


def parse_and_score_rollout(
    trace: str,
    gen_tokens: int,
    finish_reason: str | None,
    prompt_tokens: int,
    ground_truth: str,
    tokenizer: AutoTokenizer,
    rollout_idx: int,
    save_traces: bool,
) -> dict[str, Any]:
    """Extract post-`</think>` response, score math equivalence, and record token/hygiene stats."""
    hit_budget = finish_reason == "length"
    opened_think = trace.startswith("<think>")
    closed_think = "</think>" in trace

    if closed_think:
        think_part, _, post_raw = trace.partition("</think>")
        think_only = think_part.removeprefix("<think>\n").removeprefix("<think>").strip()
        post_clean = re.sub(r"<\|im_end\|>|</s>", "", post_raw).strip()
    elif opened_think:
        think_only = trace.removeprefix("<think>\n").removeprefix("<think>").strip()
        post_clean = ""
    else:
        think_only = ""
        post_clean = re.sub(r"<\|im_end\|>|</s>", "", trace).strip()

    cot_tokens = len(tokenizer.encode(think_only, add_special_tokens=False)) if think_only else 0
    finished = (not hit_budget) and bool(post_clean)
    math_pass = check_math_match_verify(post_clean, ground_truth, require_boxed=False) if post_clean else False

    rec: dict[str, Any] = {
        "rollout_idx": rollout_idx,
        "math_pass": math_pass,
        "finished": finished,
        "hit_budget": hit_budget,
        "opened_think": opened_think,
        "closed_think": closed_think,
        "emitted_draft_tag": bool(DRAFT_TAG_RE.search(trace)),
        "cot_tokens": cot_tokens,
        "gen_tokens": gen_tokens,
        "total_tokens": prompt_tokens + gen_tokens,
        "post_think_text": post_clean,
    }
    if save_traces:
        rec["assistant_trace"] = trace
    return rec


def load_existing_records(jsonl_path: Path, expected_k: int) -> dict[str, dict[str, Any]]:
    """Load already-completed item records from `rollouts.jsonl` matching `expected_k`."""
    if not jsonl_path.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    with jsonl_path.open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if len(rec.get("rollouts", [])) == expected_k:
                    out[rec["item_id"]] = rec
            except (json.JSONDecodeError, KeyError):
                continue
    return out


def summarize_records(records: list[dict[str, Any]], cfg: RunEvalConfig, wall_sec: float) -> dict[str, Any]:
    """Compute a quick per-arm progress and accuracy summary for `eval_summary.json`."""
    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        by_arm[rec["arm"]].append(rec)

    arm_stats: dict[str, Any] = {}
    for arm in VALID_ARMS:
        rows = by_arm.get(arm, [])
        if not rows:
            continue
        n = len(rows)
        arm_stats[arm] = {
            "n_items": n,
            "mean_pass_rate_pct": round(100.0 * sum(r["pass_rate"] for r in rows) / n, 2),
            "any_pass_pct": round(100.0 * sum(r["any_pass"] for r in rows) / n, 2),
            "finished_pct": round(100.0 * sum(r["finished_rate"] for r in rows) / n, 2),
            "hit_budget_pct": round(100.0 * sum(r["hit_budget_rate"] for r in rows) / n, 2),
            "mean_prompt_tokens": round(sum(r["prompt_tokens"] for r in rows) / n, 1),
            "mean_gen_tokens": round(sum(r["mean_gen_tokens"] for r in rows) / n, 1),
            "mean_total_tokens": round(sum(r["mean_total_tokens"] for r in rows) / n, 1),
        }

    return {
        "config": asdict(cfg),
        "n_completed_items": len(records),
        "wall_sec": round(wall_sec, 1),
        "by_arm": arm_stats,
    }


def main() -> None:
    """Load items and vLLM engine, run chunked k-sample rollouts, and save JSONL + summary."""
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rollouts_path = out_dir / "rollouts.jsonl"

    # 1. Load items, keeping stable original indices so `--arms` splits get identical per-item seeds.
    raw_items = [json.loads(ln) for ln in Path(cfg.items).read_text(encoding="utf-8").splitlines() if ln.strip()]
    indexed_items = list(enumerate(raw_items))
    if cfg.arms:
        wanted_arms = set(cfg.arms)
        indexed_items = [(orig_idx, it) for orig_idx, it in indexed_items if it["arm"] in wanted_arms]
    if cfg.limit > 0:
        indexed_items = indexed_items[: cfg.limit]

    # 2. Load any completed records for `--resume` and identify pending items.
    existing = load_existing_records(rollouts_path, cfg.k) if cfg.resume else {}
    pending = [(orig_idx, it) for orig_idx, it in indexed_items if it["item_id"] not in existing]
    print(
        f"Loaded {len(indexed_items)} items (resumed={len(existing)}, pending={len(pending)}, "
        f"k={cfg.k}, model={cfg.model})",
        flush=True,
    )

    (out_dir / "eval_config.json").write_text(json.dumps(asdict(cfg), indent=2) + "\n", encoding="utf-8")

    # 3. Load tokenizer and vLLM engine only when pending items remain.
    t_start = time.time()
    records_by_id = dict(existing)
    if pending:
        t_load = time.time()
        tokenizer = AutoTokenizer.from_pretrained(cfg.model)
        llm = LLM(
            model=cfg.model,
            dtype="bfloat16",
            max_model_len=cfg.max_model_len,
            gpu_memory_utilization=cfg.gpu_memory_utilization,
            tensor_parallel_size=cfg.tensor_parallel_size,
            enable_prefix_caching=True,
        )
        print(f"Loaded vLLM engine for {cfg.model} in {time.time() - t_load:.1f}s", flush=True)

        # 4. Run chunked batches with explicit per-rollout seeds (shares KV prefix cache across k rollouts).
        write_mode = "a" if (cfg.resume and rollouts_path.is_file()) else "w"
        done_count = 0
        with rollouts_path.open(write_mode, encoding="utf-8") as fout:
            for chunk_start in range(0, len(pending), cfg.chunk_size):
                chunk = pending[chunk_start : chunk_start + cfg.chunk_size]
                chunk_t0 = time.time()

                prompts: list[TokensPrompt] = []
                params: list[SamplingParams] = []
                prompt_lens: list[int] = []

                for item_idx, item in chunk:
                    p_ids = render_prompt_token_ids(tokenizer, item)
                    p_len = len(p_ids)
                    avail = cfg.max_model_len - p_len
                    if avail <= 0:
                        raise ValueError(
                            f"{item['item_id']}: prompt length ({p_len}) >= max_model_len ({cfg.max_model_len})."
                        )
                    max_tok = min(cfg.max_new_tokens, avail)
                    if max_tok < cfg.max_new_tokens:
                        print(
                            f"  Warning: clamped max_new_tokens to {max_tok} for {item['item_id']} (prompt={p_len} tok)",
                            flush=True,
                        )
                    prompt_lens.append(p_len)
                    tp = TokensPrompt(prompt_token_ids=p_ids)
                    for r in range(cfg.k):
                        prompts.append(tp)
                        params.append(
                            SamplingParams(
                                n=1,
                                temperature=cfg.temperature,
                                top_p=cfg.top_p,
                                max_tokens=max_tok,
                                skip_special_tokens=False,
                                seed=cfg.seed + item_idx * 100 + r,
                            )
                        )

                outputs = llm.generate(prompts, params, use_tqdm=False)

                # Group k outputs per item, score on the main thread, and flush immediately to disk.
                for local_i, ((_, item), p_len) in enumerate(zip(chunk, prompt_lens, strict=True)):
                    rollouts: list[dict[str, Any]] = []
                    base = local_i * cfg.k
                    for r in range(cfg.k):
                        comp = outputs[base + r].outputs[0]
                        rollouts.append(
                            parse_and_score_rollout(
                                trace=comp.text,
                                gen_tokens=len(comp.token_ids),
                                finish_reason=comp.finish_reason,
                                prompt_tokens=p_len,
                                ground_truth=item["ground_truth"],
                                tokenizer=tokenizer,
                                rollout_idx=r,
                                save_traces=cfg.save_traces,
                            )
                        )

                    k_n = len(rollouts)
                    pass_cnt = sum(r["math_pass"] for r in rollouts)
                    rec = {
                        "item_id": item["item_id"],
                        "pair_id": item["pair_id"],
                        "arm": item["arm"],
                        "source": item["source"],
                        "sample_id": item["sample_id"],
                        "draft_version": item["draft_version"],
                        "prompt_tokens": p_len,
                        "k": k_n,
                        "pass_count": pass_cnt,
                        "pass_rate": round(pass_cnt / k_n, 4),
                        "any_pass": pass_cnt > 0,
                        "finished_rate": round(sum(r["finished"] for r in rollouts) / k_n, 4),
                        "hit_budget_rate": round(sum(r["hit_budget"] for r in rollouts) / k_n, 4),
                        "draft_tag_leak_rate": round(sum(r["emitted_draft_tag"] for r in rollouts) / k_n, 4),
                        "mean_cot_tokens": round(sum(r["cot_tokens"] for r in rollouts) / k_n, 1),
                        "mean_gen_tokens": round(sum(r["gen_tokens"] for r in rollouts) / k_n, 1),
                        "mean_total_tokens": round(sum(r["total_tokens"] for r in rollouts) / k_n, 1),
                        "rollouts": rollouts,
                    }
                    records_by_id[item["item_id"]] = rec
                    fout.write(json.dumps(rec, ensure_ascii=False) + "\n")

                fout.flush()
                done_count += len(chunk)
                print(
                    f"  Completed {done_count}/{len(pending)} pending items "
                    f"(chunk={len(chunk)}x{cfg.k} in {time.time() - chunk_t0:.1f}s)",
                    flush=True,
                )

    # 5. Write aggregate summary across all completed items.
    ordered_records = [records_by_id[it["item_id"]] for _, it in indexed_items if it["item_id"] in records_by_id]
    summary = summarize_records(ordered_records, cfg, time.time() - t_start)
    (out_dir / "eval_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("\n=== CONTINUATION EVAL SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved rollouts to {rollouts_path}")


if __name__ == "__main__":
    main()
