#!/usr/bin/env python3
"""Run a reader model to extract structured State Cards from draft and raw-CoT items.

High-level workflow (see `main()`):
1. Load `items.jsonl` (optionally filtered by `--arms`, `--sources`, or `--limit`).
2. Resolve the model's default Phase-1 sampling hyperparameters from `generation_config.json`
   (unless explicitly overridden on CLI) and save `reader_config.json`.
3. For each item concurrently via local vLLM, run bounded-thinking Phase 1 (`--think-budget 2048`)
   followed by schema-constrained Phase-2 JSON emission (`STATE_CARD_JSON_SCHEMA`).
4. Stream results to `cards.jsonl` (resumable via `--resume`) and write `reader_summary.json`.

Example:
    uv run python -m expts.state_eval.run_reader \
        --items /data/ujan/iterative-generation/outputs/state_eval/pilot100/items.jsonl \
        --out-dir /data/ujan/iterative-generation/outputs/state_eval/pilot100/readers/minicpm5_2b_sft \
        --base-url http://127.0.0.1:8020/v1 \
        --model openbmb/MiniCPM5-2B-SFT \
        --think-budget 2048 --workers 64
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
import time
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer

from .prompts import (
    STATE_CARD_JSON_SCHEMA,
    build_state_card_prompt,
    call_two_phase_json,
    parse_state_card,
    resolve_default_sampling,
)


DRAFT_TAG_LEAK_RE = re.compile(r"</?(?:draft|file_sync)>|<done/>")


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for State Card extraction."""
    parser = argparse.ArgumentParser(description="Extract structured State Cards from draft and raw-CoT excerpts.")
    parser.add_argument("--items", required=True, help="Path to items.jsonl produced by prepare_items.py.")
    parser.add_argument("--out-dir", required=True, help="Output directory for cards.jsonl and reader_summary.json.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8020/v1")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--model", required=True, help="HuggingFace model ID or local checkpoint directory.")
    parser.add_argument("--served-model", default="", help="Optional vLLM served model name (defaults to --model).")
    parser.add_argument("--think-budget", type=int, default=2048, help="Max Phase-1 <think> tokens.")
    parser.add_argument(
        "--enable-thinking",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable bounded Phase-1 thinking before JSON emission.",
    )
    parser.add_argument("--temperature", type=float, default=None, help="Phase-1 temperature (default: model generation_config).")
    parser.add_argument("--top-p", type=float, default=None, help="Phase-1 top_p (default: model generation_config).")
    parser.add_argument("--top-k", type=int, default=None, help="Phase-1 top_k (default: model generation_config).")
    parser.add_argument("--json-temperature", type=float, default=0.0, help="Phase-2 JSON temperature.")
    parser.add_argument("--json-max-tokens", type=int, default=1024, help="Phase-2 JSON max_tokens.")
    parser.add_argument(
        "--structured-json",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enforce STATE_CARD_JSON_SCHEMA via vLLM structured_outputs in Phase 2.",
    )
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--workers", type=int, default=64)
    parser.add_argument("--arms", nargs="*", default=[], help="Optional arm filter (e.g. sft_draft sft_cot std_cot).")
    parser.add_argument("--sources", nargs="*", default=[], help="Optional source filter (e.g. sft_500 std).")
    parser.add_argument("--limit", type=int, default=0, help="Optional cap on number of items (0 = all).")
    parser.add_argument("--resume", action="store_true", help="Resume from existing cards.jsonl.")
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args()


def load_existing_by_item_id(jsonl_path: Path) -> dict[str, dict[str, Any]]:
    """Load already-processed records from `cards.jsonl`, deduplicated by `item_id`."""
    if not jsonl_path.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    with jsonl_path.open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                out[rec["item_id"]] = rec
            except (json.JSONDecodeError, KeyError):
                continue
    return out


def read_one_item(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    served_model: str,
    item: dict[str, Any],
    think_budget: int,
    enable_thinking: bool,
    temperature: float,
    top_p: float | None,
    top_k: int | None,
    json_temperature: float,
    json_max_tokens: int,
    structured_json: bool,
    max_model_len: int | None,
    seed: int,
) -> dict[str, Any]:
    """Run State Card extraction on one item and return a compact JSON-serializable record."""
    prompt = build_state_card_prompt(
        tokenizer=tokenizer,
        question=item["question"],
        excerpt=item["text"],
        enable_thinking=enable_thinking,
    )
    res = call_two_phase_json(
        client=client,
        tokenizer=tokenizer,
        model=served_model,
        prompt=prompt,
        json_schema=STATE_CARD_JSON_SCHEMA,
        think_budget=think_budget,
        temperature=temperature,
        top_p=top_p,
        top_k=top_k,
        json_temperature=json_temperature,
        json_max_tokens=json_max_tokens,
        structured_json=structured_json,
        max_model_len=max_model_len,
        seed=seed,
        enable_thinking=enable_thinking,
    )
    card = parse_state_card(res["raw_json"])
    draft_leak = bool(DRAFT_TAG_LEAK_RE.search(res["think"]) or DRAFT_TAG_LEAK_RE.search(res["raw_json"]))

    return {
        "item_id": item["item_id"],
        "arm": item["arm"],
        "source": item["source"],
        "sample_id": item["sample_id"],
        "milestone_idx": item["milestone_idx"],
        "word_count": item["word_count"],
        "prompt_tokens": res["prompt_tokens"],
        "think_tokens": res["think_tokens"],
        "think_capped": res["think_capped"],
        "json_tokens": res["json_tokens"],
        "parse_ok": card is not None,
        "emitted_draft_tag": draft_leak,
        "card": card,
        "think": res["think"],
        "raw_json": res["raw_json"],
    }


def summarize_reader_records(records: list[dict[str, Any]], wall_sec: float, errors: int) -> dict[str, Any]:
    """Compute parse rates, thinking-token quantiles, cap rates, and draft-tag leakage by arm."""
    def bucket(subset: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(subset)
        if n == 0:
            return {"n": 0}
        thinks = sorted(r["think_tokens"] for r in subset)
        statuses = Counter(r["card"]["status"] for r in subset if r.get("parse_ok") and r.get("card"))
        return {
            "n": n,
            "parse_ok_pct": round(100.0 * sum(r["parse_ok"] for r in subset) / n, 2),
            "think_capped_pct": round(100.0 * sum(r["think_capped"] for r in subset) / n, 2),
            "emitted_draft_tag_pct": round(100.0 * sum(r["emitted_draft_tag"] for r in subset) / n, 2),
            "mean_think_tokens": round(sum(thinks) / n, 1),
            "p50_think_tokens": thinks[n // 2],
            "p90_think_tokens": thinks[int(n * 0.9)],
            "status_dist": dict(sorted(statuses.items())),
        }

    return {
        "wall_sec": round(wall_sec, 2),
        "completed": len(records),
        "errors": errors,
        "overall": bucket(records),
        "by_arm": {
            arm: bucket([r for r in records if r["arm"] == arm])
            for arm in ("sft_draft", "sft_cot", "std_cot")
        },
        "by_source_arm": {
            key: bucket([r for r in records if f"{r['source']}:{r['arm']}" == key])
            for key in sorted({f"{r['source']}:{r['arm']}" for r in records})
        },
    }


def main() -> None:
    """Load items, run concurrent State Card extraction via vLLM, and write summary."""
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Resolve sampling defaults from the model's generation_config.json and persist config.
    temperature, top_p, top_k = resolve_default_sampling(args.model, args.temperature, args.top_p, args.top_k)
    served_model = args.served_model or args.model
    run_cfg = {
        **vars(args),
        "served_model": served_model,
        "resolved_temperature": temperature,
        "resolved_top_p": top_p,
        "resolved_top_k": top_k,
    }
    (out_dir / "reader_config.json").write_text(json.dumps(run_cfg, indent=2) + "\n", encoding="utf-8")
    print(
        f"Reader={args.model} (served={served_model}) | thinking={args.enable_thinking} "
        f"(budget={args.think_budget}) | Phase-1 sampling: T={temperature}, top_p={top_p}, top_k={top_k} | "
        f"Phase-2 JSON: T={args.json_temperature}, structured={args.structured_json}",
        flush=True,
    )

    # 2. Load items and apply optional arm/source/limit filters.
    items = [json.loads(line) for line in Path(args.items).read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.arms:
        arm_set = set(args.arms)
        items = [it for it in items if it["arm"] in arm_set]
    if args.sources:
        src_set = set(args.sources)
        items = [it for it in items if it["source"] in src_set]
    if args.limit > 0:
        items = items[: args.limit]

    # 3. Restore completed records if `--resume` is set.
    cards_path = out_dir / "cards.jsonl"
    errors_path = out_dir / "errors.jsonl"
    existing = load_existing_by_item_id(cards_path) if args.resume else {}
    pending = [it for it in items if it["item_id"] not in existing]
    print(f"Items: {len(items)} total ({len(existing)} already done, {len(pending)} pending).", flush=True)

    # 4. Run concurrent vLLM State Card extraction with error isolation.
    tokenizer = AutoTokenizer.from_pretrained(args.model)
    workers = max(1, min(args.workers, max(1, len(pending))))
    http_client = httpx.Client(
        limits=httpx.Limits(max_connections=max(128, workers * 2), max_keepalive_connections=workers),
        timeout=600.0,
    )
    client = OpenAI(base_url=args.base_url, api_key=args.api_key, http_client=http_client, max_retries=3)

    t0 = time.time()
    records_by_id: dict[str, dict[str, Any]] = dict(existing)
    error_count = 0
    mode = "a" if (args.resume and cards_path.is_file()) else "w"

    with cards_path.open(mode, encoding="utf-8") as fout:
        if pending:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_to_item = {
                    pool.submit(
                        read_one_item,
                        client,
                        tokenizer,
                        served_model,
                        it,
                        args.think_budget,
                        args.enable_thinking,
                        temperature,
                        top_p,
                        top_k,
                        args.json_temperature,
                        args.json_max_tokens,
                        args.structured_json,
                        args.max_model_len,
                        args.seed + idx * 7,
                    ): it
                    for idx, it in enumerate(pending)
                }
                done = 0
                for fut in as_completed(fut_to_item):
                    it = fut_to_item[fut]
                    try:
                        rec = fut.result()
                        records_by_id[rec["item_id"]] = rec
                        fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        fout.flush()
                    except Exception as exc:
                        error_count += 1
                        with errors_path.open("a", encoding="utf-8") as ferr:
                            ferr.write(json.dumps({"item_id": it["item_id"], "error": repr(exc)}) + "\n")
                    done += 1
                    if done % 50 == 0 or done == len(pending):
                        elapsed = time.time() - t0
                        rate = done / max(elapsed, 1e-6)
                        print(
                            f"  [{done}/{len(pending)}] {elapsed:.1f}s ({rate:.2f} items/s, errors={error_count})",
                            flush=True,
                        )

    wall_sec = time.time() - t0
    ordered_records = [records_by_id[it["item_id"]] for it in items if it["item_id"] in records_by_id]
    summary = summarize_reader_records(ordered_records, wall_sec, error_count)
    (out_dir / "reader_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print("\n=== READER SUMMARY ===")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
