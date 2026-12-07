#!/usr/bin/env python3
"""Grade extracted State Cards against their source excerpts using Qwen/Qwen3.8-27B.

High-level workflow (see `main()`):
1. Load `items.jsonl` and a reader's `cards.jsonl`.
2. Resolve the grader model's default Phase-1 sampling params from `generation_config.json`
   and save `grade_config.json`.
3. Blindly grade each parsed State Card against `(question, source_excerpt)` using bounded
   thinking (`--think-budget 2048`) + strict JSON schema (`GRADE_CARD_JSON_SCHEMA`).
   Items where the reader failed JSON parsing are recorded directly with `reader_parse_ok=False`.
4. Stream verdicts to `grades.jsonl` (resumable via `--resume`) and write `grade_summary.json`.

Example:
    uv run python -m expts.state_eval.grade_cards \
        --items /data/ujan/iterative-generation/outputs/state_eval/pilot100/items.jsonl \
        --cards /data/ujan/iterative-generation/outputs/state_eval/pilot100/readers/minicpm5_2b_sft/cards.jsonl \
        --out-dir /data/ujan/iterative-generation/outputs/state_eval/pilot100/grades/minicpm5_2b_sft \
        --base-url http://127.0.0.1:8019/v1 \
        --model Qwen/Qwen3.8-27B \
        --think-budget 2048 --workers 64
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import time
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer

from .prompts import (
    GRADE_CARD_JSON_SCHEMA,
    build_grade_card_prompt,
    call_two_phase_json,
    parse_grade_verdict,
    resolve_default_sampling,
)


ERROR_FLAGS = (
    "stale_or_overturned_claim",
    "factual_distortion",
    "missed_key_result",
    "wrong_current_answer",
    "wrong_remaining_work",
    "wrong_status",
)


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for blind rubric grading of State Cards."""
    parser = argparse.ArgumentParser(description="Grade extracted State Cards against source excerpts via Qwen.")
    parser.add_argument("--items", required=True, help="Path to items.jsonl.")
    parser.add_argument("--cards", required=True, help="Path to reader cards.jsonl.")
    parser.add_argument("--out-dir", required=True, help="Output directory for grades.jsonl and grade_summary.json.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8019/v1")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--served-model", default="", help="Optional vLLM served model name (defaults to --model).")
    parser.add_argument("--think-budget", type=int, default=2048, help="Max Phase-1 <think> tokens for the grader.")
    parser.add_argument("--temperature", type=float, default=None, help="Phase-1 temperature (default: model generation_config).")
    parser.add_argument("--top-p", type=float, default=None, help="Phase-1 top_p (default: model generation_config).")
    parser.add_argument("--top-k", type=int, default=None, help="Phase-1 top_k (default: model generation_config).")
    parser.add_argument("--json-temperature", type=float, default=0.0, help="Phase-2 JSON temperature.")
    parser.add_argument("--json-max-tokens", type=int, default=512, help="Phase-2 JSON max_tokens.")
    parser.add_argument(
        "--structured-json",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enforce GRADE_CARD_JSON_SCHEMA via vLLM structured_outputs in Phase 2.",
    )
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--workers", type=int, default=64)
    parser.add_argument("--resume", action="store_true", help="Resume from existing grades.jsonl.")
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args()


def load_existing_grades(jsonl_path: Path) -> dict[str, dict[str, Any]]:
    """Load already-graded records from `grades.jsonl`, deduplicated by `item_id`."""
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


def grade_one_card(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    served_model: str,
    item: dict[str, Any],
    card_rec: dict[str, Any],
    think_budget: int,
    temperature: float,
    top_p: float | None,
    top_k: int | None,
    json_temperature: float,
    json_max_tokens: int,
    structured_json: bool,
    max_model_len: int | None,
    seed: int,
) -> dict[str, Any]:
    """Grade one parsed State Card against its source excerpt."""
    prompt = build_grade_card_prompt(
        tokenizer=tokenizer,
        question=item["question"],
        excerpt=item["text"],
        card=card_rec["card"],
    )
    res = call_two_phase_json(
        client=client,
        tokenizer=tokenizer,
        model=served_model,
        prompt=prompt,
        json_schema=GRADE_CARD_JSON_SCHEMA,
        think_budget=think_budget,
        temperature=temperature,
        top_p=top_p,
        top_k=top_k,
        json_temperature=json_temperature,
        json_max_tokens=json_max_tokens,
        structured_json=structured_json,
        max_model_len=max_model_len,
        seed=seed,
        enable_thinking=True,
    )
    verdict = parse_grade_verdict(res["raw_json"])
    return {
        "item_id": item["item_id"],
        "arm": item["arm"],
        "source": item["source"],
        "sample_id": item["sample_id"],
        "milestone_idx": item["milestone_idx"],
        "reader_parse_ok": True,
        "grade_parse_ok": verdict is not None,
        "prompt_tokens": res["prompt_tokens"],
        "think_tokens": res["think_tokens"],
        "think_capped": res["think_capped"],
        "verdict": verdict,
        "think": res["think"],
        "raw_json": res["raw_json"],
    }


def summarize_grades(records: list[dict[str, Any]], wall_sec: float, errors: int) -> dict[str, Any]:
    """Compute overall comprehension grades and error-flag rates across arms."""
    def bucket(subset: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(subset)
        if n == 0:
            return {"n": 0}
        reader_fail = sum(not r["reader_parse_ok"] for r in subset)
        graded = [r for r in subset if r["reader_parse_ok"] and r["grade_parse_ok"] and r["verdict"] is not None]
        g_n = len(graded)
        ov = Counter(r["verdict"]["overall"] for r in graded)
        # Count reader parse failures in denominator so failing to emit valid JSON is penalized honestly.
        denom = g_n + reader_fail
        out: dict[str, Any] = {
            "n": n,
            "reader_parse_fail": reader_fail,
            "grade_parse_fail": n - reader_fail - g_n,
            "accurate_pct": round(100.0 * ov["accurate"] / max(1, denom), 2),
            "minor_issue_pct": round(100.0 * ov["minor_issue"] / max(1, denom), 2),
            "major_error_pct": round(100.0 * ov["major_error"] / max(1, denom), 2),
            "accurate_or_minor_pct": round(100.0 * (ov["accurate"] + ov["minor_issue"]) / max(1, denom), 2),
            "grader_think_capped_pct": round(100.0 * sum(r.get("think_capped", False) for r in graded) / max(1, g_n), 2),
        }
        for flag in ERROR_FLAGS:
            out[f"{flag}_pct"] = round(100.0 * sum(r["verdict"][flag] for r in graded) / max(1, g_n), 2)
        return out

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
    """Load items + reader cards, run concurrent blind Qwen grading, and write summary."""
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Resolve grader sampling defaults from generation_config.json and persist config.
    temperature, top_p, top_k = resolve_default_sampling(args.model, args.temperature, args.top_p, args.top_k)
    served_model = args.served_model or args.model
    grade_cfg = {
        **vars(args),
        "served_model": served_model,
        "resolved_temperature": temperature,
        "resolved_top_p": top_p,
        "resolved_top_k": top_k,
    }
    (out_dir / "grade_config.json").write_text(json.dumps(grade_cfg, indent=2) + "\n", encoding="utf-8")
    print(
        f"Grader={args.model} (served={served_model}) | budget={args.think_budget} | "
        f"Phase-1 sampling: T={temperature}, top_p={top_p}, top_k={top_k}",
        flush=True,
    )

    # 2. Load items and reader cards, matching by `item_id`.
    items_by_id = {
        rec["item_id"]: rec
        for line in Path(args.items).read_text(encoding="utf-8").splitlines()
        if line.strip()
        for rec in (json.loads(line),)
    }
    cards = [json.loads(line) for line in Path(args.cards).read_text(encoding="utf-8").splitlines() if line.strip()]
    cards = [c for c in cards if c["item_id"] in items_by_id]

    grades_path = out_dir / "grades.jsonl"
    errors_path = out_dir / "errors.jsonl"
    existing = load_existing_grades(grades_path) if args.resume else {}
    pending = [c for c in cards if c["item_id"] not in existing]
    print(f"Cards to grade: {len(cards)} total ({len(existing)} already done, {len(pending)} pending).", flush=True)

    # 3. Record reader parse failures directly and submit parsed cards to Qwen concurrently.
    records_by_id: dict[str, dict[str, Any]] = dict(existing)
    to_call: list[dict[str, Any]] = []
    mode = "a" if (args.resume and grades_path.is_file()) else "w"

    t0 = time.time()
    error_count = 0
    with grades_path.open(mode, encoding="utf-8") as fout:
        for c in pending:
            if not c.get("parse_ok") or c.get("card") is None:
                rec = {
                    "item_id": c["item_id"],
                    "arm": c["arm"],
                    "source": c["source"],
                    "sample_id": c["sample_id"],
                    "milestone_idx": c["milestone_idx"],
                    "reader_parse_ok": False,
                    "grade_parse_ok": False,
                    "prompt_tokens": 0,
                    "think_tokens": 0,
                    "think_capped": False,
                    "verdict": None,
                    "think": "",
                    "raw_json": "",
                }
                records_by_id[rec["item_id"]] = rec
                fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fout.flush()
            else:
                to_call.append(c)

        if to_call:
            tokenizer = AutoTokenizer.from_pretrained(args.model)
            workers = max(1, min(args.workers, len(to_call)))
            http_client = httpx.Client(
                limits=httpx.Limits(max_connections=max(128, workers * 2), max_keepalive_connections=workers),
                timeout=600.0,
            )
            client = OpenAI(base_url=args.base_url, api_key=args.api_key, http_client=http_client, max_retries=3)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_to_card = {
                    pool.submit(
                        grade_one_card,
                        client,
                        tokenizer,
                        served_model,
                        items_by_id[c["item_id"]],
                        c,
                        args.think_budget,
                        temperature,
                        top_p,
                        top_k,
                        args.json_temperature,
                        args.json_max_tokens,
                        args.structured_json,
                        args.max_model_len,
                        args.seed + idx * 11,
                    ): c
                    for idx, c in enumerate(to_call)
                }
                done = 0
                for fut in as_completed(fut_to_card):
                    c = fut_to_card[fut]
                    try:
                        rec = fut.result()
                        records_by_id[rec["item_id"]] = rec
                        fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        fout.flush()
                    except Exception as exc:
                        error_count += 1
                        with errors_path.open("a", encoding="utf-8") as ferr:
                            ferr.write(json.dumps({"item_id": c["item_id"], "error": repr(exc)}) + "\n")
                    done += 1
                    if done % 50 == 0 or done == len(to_call):
                        elapsed = time.time() - t0
                        rate = done / max(elapsed, 1e-6)
                        print(
                            f"  [{done}/{len(to_call)}] {elapsed:.1f}s ({rate:.2f} cards/s, errors={error_count})",
                            flush=True,
                        )

    wall_sec = time.time() - t0
    ordered = [records_by_id[c["item_id"]] for c in cards if c["item_id"] in records_by_id]
    summary = summarize_grades(ordered, wall_sec, error_count)
    (out_dir / "grade_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print("\n=== GRADE SUMMARY ===")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
