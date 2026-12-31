#!/usr/bin/env python3
"""Zero-shot draft-pruning evaluation: delete superseded `<draft>...</draft>` blocks via exact text replacement.

Once draft `v` (`v >= 2`) is closed and synced, the previous `<draft>...</draft>` block (`v - 1`) is
removed from the live vLLM context while keeping its `<file_sync>` breadcrumb and all CoT intact.
The full unpruned rollout is also saved as `assistant_trace` for inspection and auditing.

Examples:
    CUDA_VISIBLE_DEVICES=0 uv run python -m expts.draft_prune.eval \
        --model-dir /data/ujan/iterative-generation/runs/ppo/MiniCPM5-2B-SFT-Drafting/final \
        --benchmark deepmath --num-samples 500 --max-total-tokens 32768 --max-model-len 40960

    CUDA_VISIBLE_DEVICES=1 uv run python -m expts.draft_prune.eval \
        --model-dir /data/ujan/iterative-generation/runs/ppo/MiniCPM5-2B-SFT-Drafting/final \
        --benchmark aime25 --num-samples 0 --k 16 --max-total-tokens 32768 --max-model-len 40960 \
        --temperature 1.0 --top-p 0.95
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import time
from typing import Any

from transformers import AutoTokenizer
from vllm import LLM, SamplingParams

from expts.sft.data import render_generation_prompt
from expts.sft.eval import (
    BENCHMARK_DATASETS,
    EvalConfig,
    encode_prompt,
    expand_rollouts,
    load_samples,
    parse_args as parse_eval_args,
    render_report,
    resolve_stop_token_ids,
    rollout_seed,
    strip_eos_tokens,
    summarize_results,
)
from utils.prompts import REASONER_SYSTEM_PROMPT
from utils.trace_utils import (
    check_math_match_verify,
    draft_is_incomplete,
    find_draft_open,
    has_meta_confusion,
    has_scratchpad_leak,
    is_substantive_revision,
    measure_meta_talk,
    verify_final_draft,
)


def resolve_draft_prune_out_dir(cfg: EvalConfig) -> EvalConfig:
    """Prefix auto-inferred output folder names so draft-pruning runs never overwrite baseline evals."""
    out_path = Path(cfg.out_dir)
    if not out_path.name.startswith("draft_prune_"):
        cfg.out_dir = str(out_path.parent / f"draft_prune_{out_path.name}")
    return cfg


def delete_draft_span(context_trace: str, span: tuple[int, int]) -> tuple[str, str, int]:
    """Delete `[start, end)` from `context_trace`, ensuring `<file_sync>` stays on its own line.

    Returns `(updated_context, removed_text, length_delta)` where `length_delta` is the number of
    characters removed (`len(old) - len(new)`).
    """
    start, end = span
    removed = context_trace[start:end]
    sep_fix = "\n" if (start > 0 and context_trace[start - 1] != "\n") else ""
    updated = context_trace[:start] + sep_fix + context_trace[end:]
    delta = (end - start) - len(sep_fix)
    return updated, removed, delta


def run_draft_prune_rollouts(
    llm: LLM,
    tokenizer: AutoTokenizer,
    samples: list[dict[str, Any]],
    cfg: EvalConfig,
) -> list[dict[str, Any]]:
    """Run live `<file_sync>` rollouts, deleting each superseded `<draft>` block once a newer draft syncs."""
    stop_token_ids = resolve_stop_token_ids(tokenizer)
    states: list[dict[str, Any]] = []
    for s_idx, r_idx, s in expand_rollouts(samples, cfg.k):
        messages = [{"role": "user", "content": s["question"]}]
        if cfg.use_system_prompt:
            messages.insert(0, {"role": "system", "content": REASONER_SYSTEM_PROMPT})
        base_prompt = render_generation_prompt(tokenizer, messages)
        states.append(
            {
                "idx": s_idx,
                "rollout_idx": r_idx,
                "sample": s,
                "base_prompt": base_prompt,
                "full_trace": "",
                "context_trace": "",
                "active_draft_span": None,  # (start, end) of active <draft>...</draft>\n in context_trace
                "drafts": [],
                "num_pruned_drafts": 0,
                "pruned_draft_tokens": 0,
                "peak_context_tokens": 0,
                "total_gen_tokens": 0,
                "init_cot_tokens": None,
                "hallucinated_file_sync": 0,
                "closed_think": False,
                "post_think_text": "",
                "hit_budget": False,
                "active_think": True,
                "needs_post": False,
            }
        )

    # Phase 1: Interleaved `<think>` + `<draft>...</draft>` -> `<file_sync>` loop with superseded-draft deletion.
    for turn in range(1, cfg.max_drafts + 2):
        active = [st for st in states if st["active_think"]]
        if not active:
            break

        turn_t0 = time.time()
        prompts = []
        params: list[SamplingParams] = []
        runnable: list[dict[str, Any]] = []
        for st in active:
            rem = cfg.max_total_tokens - st["total_gen_tokens"]
            if rem <= 32:
                st["hit_budget"] = True
                st["active_think"] = False
                continue

            tp = encode_prompt(tokenizer, st["base_prompt"] + st["context_trace"])
            p_len = len(tp["prompt_token_ids"])
            st["peak_context_tokens"] = max(st["peak_context_tokens"], p_len)
            avail = cfg.max_model_len - p_len
            if avail <= 32:
                st["hit_budget"] = True
                st["active_think"] = False
                continue

            runnable.append(st)
            prompts.append(tp)
            params.append(
                SamplingParams(
                    temperature=cfg.temperature,
                    top_p=cfg.top_p,
                    max_tokens=min(rem, avail),
                    stop=["</draft>", "</think>"],
                    stop_token_ids=stop_token_ids,
                    include_stop_str_in_output=True,
                    skip_special_tokens=False,
                    seed=rollout_seed(cfg.seed, st["idx"], st["rollout_idx"], cfg.k, turn),
                )
            )
        if not runnable:
            break

        outputs = llm.generate(prompts, params, use_tqdm=False)

        n_synced = 0
        n_pruned = 0
        n_closed = 0
        for st, req_out in zip(runnable, outputs, strict=True):
            comp = req_out.outputs[0]
            chunk = comp.text
            st["total_gen_tokens"] += len(comp.token_ids)
            if "<file_sync>" in chunk or "</file_sync>" in chunk:
                st["hallucinated_file_sync"] += 1

            idx_draft_end = chunk.find("</draft>")
            idx_think_end = chunk.find("</think>")

            # Case 1: Model closed `</draft>` inside `<think>` -> sync draft and delete the previous `<draft>`.
            if idx_draft_end != -1 and (idx_think_end == -1 or idx_draft_end < idx_think_end):
                end_cut = idx_draft_end + len("</draft>")
                if chunk[end_cut : end_cut + 1] == "\n":
                    end_cut += 1

                chunk_prefix = chunk[:end_cut]
                ctx_before_chunk = len(st["context_trace"])
                st["full_trace"] += chunk_prefix
                st["context_trace"] += chunk_prefix

                # A stray close stays in the trace but cannot reopen or supersede an earlier draft.
                open_idx = find_draft_open(chunk, idx_draft_end)
                draft_content = chunk[open_idx + len("<draft>") : idx_draft_end].strip() if open_idx != -1 else ""
                if st["init_cot_tokens"] is None:
                    first_d = st["full_trace"].find("<draft>")
                    if first_d != -1:
                        cot_prefix = st["full_trace"][:first_d].removeprefix("<think>\n").removeprefix("<think>")
                        st["init_cot_tokens"] = len(tokenizer.encode(cot_prefix.strip(), add_special_tokens=False))

                if draft_content and len(st["drafts"]) < cfg.max_drafts:
                    ver = len(st["drafts"]) + 1
                    words = len(draft_content.split())
                    sep = "" if st["context_trace"].endswith("\n") else "\n"
                    sync_line = f"<file_sync>response.txt updated (version {ver}, {words} words).</file_sync>\n"

                    # Record the new active draft span up to the start of its `<file_sync>`.
                    st["full_trace"] += sep + sync_line
                    st["context_trace"] += sep
                    new_start = ctx_before_chunk + open_idx
                    new_end = len(st["context_trace"])
                    st["context_trace"] += sync_line

                    # Delete the immediately preceding `<draft>...</draft>` now that version `ver` supersedes it.
                    if st["active_draft_span"] is not None:
                        updated_ctx, removed_text, delta = delete_draft_span(
                            st["context_trace"], st["active_draft_span"]
                        )
                        st["context_trace"] = updated_ctx
                        new_start -= delta
                        new_end -= delta
                        st["num_pruned_drafts"] += 1
                        st["pruned_draft_tokens"] += len(
                            tokenizer.encode(removed_text, add_special_tokens=False)
                        )
                        n_pruned += 1

                    # Invariant check: `active_draft_span` always frames the latest `<draft>` right before `<file_sync>`.
                    if not (
                        st["context_trace"][new_start:].startswith("<draft>")
                        and st["context_trace"][new_end:].startswith("<file_sync>")
                    ):
                        raise RuntimeError(
                            f"Active draft span misaligned for {st['sample']['sample_id']} v{ver}."
                        )
                    st["active_draft_span"] = (new_start, new_end)

                    st["drafts"].append(
                        {
                            "version": ver,
                            "words": words,
                            "has_tbd": draft_is_incomplete(draft_content),
                            "has_scratchpad_leak": has_scratchpad_leak(draft_content),
                            "content": draft_content,
                        }
                    )
                    n_synced += 1
                elif len(st["drafts"]) >= cfg.max_drafts:
                    st["hit_budget"] = True
                    st["active_think"] = False

                if st["total_gen_tokens"] >= cfg.max_total_tokens:
                    st["hit_budget"] = True
                    st["active_think"] = False
                continue

            # Case 2: Model closed `</think>` -> queue for post-`</think>` completion (`<done/>`).
            if idx_think_end != -1:
                end_cut = idx_think_end + len("</think>")
                if chunk[end_cut : end_cut + 1] == "\n":
                    end_cut += 1
                st["full_trace"] += chunk[:end_cut]
                st["context_trace"] += chunk[:end_cut]
                st["closed_think"] = True
                st["active_think"] = False
                st["needs_post"] = True
                n_closed += 1
                continue

            # Case 3: Hit EOS or token budget without a stop tag.
            st["full_trace"] += chunk
            st["context_trace"] += chunk
            st["active_think"] = False
            if comp.finish_reason == "length" or st["total_gen_tokens"] >= cfg.max_total_tokens:
                st["hit_budget"] = True

        rem_active = sum(1 for st in states if st["active_think"])
        print(
            f"  turn {turn}: active={len(runnable)} -> synced={n_synced}, pruned={n_pruned}, "
            f"closed_think={n_closed}, remaining={rem_active} ({time.time() - turn_t0:.1f}s)",
            flush=True,
        )

    # Phase 2: Generate post-`</think>` output using the pruned `context_trace`.
    post_queue = [st for st in states if st["needs_post"]]
    if post_queue:
        t_post = time.time()
        prompts = []
        params = []
        runnable_post = []
        for st in post_queue:
            tp = encode_prompt(tokenizer, st["base_prompt"] + st["context_trace"])
            p_len = len(tp["prompt_token_ids"])
            st["peak_context_tokens"] = max(st["peak_context_tokens"], p_len)
            avail = cfg.max_model_len - p_len
            if avail <= 0:
                st["hit_budget"] = True
                continue
            runnable_post.append(st)
            prompts.append(tp)
            params.append(
                SamplingParams(
                    temperature=cfg.temperature,
                    top_p=cfg.top_p,
                    max_tokens=min(256, avail),
                    stop_token_ids=stop_token_ids,
                    skip_special_tokens=False,
                    seed=rollout_seed(cfg.seed, st["idx"], st["rollout_idx"], cfg.k, 99),
                )
            )
        if runnable_post:
            outputs = llm.generate(prompts, params, use_tqdm=False)
            for st, req_out in zip(runnable_post, outputs, strict=True):
                comp = req_out.outputs[0]
                st["total_gen_tokens"] += len(comp.token_ids)
                if "<file_sync>" in comp.text or "</file_sync>" in comp.text:
                    st["hallucinated_file_sync"] += 1
                st["post_think_text"] = comp.text
                st["full_trace"] += comp.text
                st["context_trace"] += comp.text
        print(f"  post-</think>: completed {len(runnable_post)} samples ({time.time() - t_post:.1f}s)", flush=True)

    # Score every rollout identically to the baseline eval, plus draft-pruning stats.
    records: list[dict[str, Any]] = []
    for st in states:
        s = st["sample"]
        gt = s["metadata"]["final_answer"]
        trace = st["full_trace"]
        drafts = st["drafts"]
        post_clean = strip_eos_tokens(st["post_think_text"])
        opened_think = trace.startswith("<think>")
        clean_done = opened_think and st["closed_think"] and post_clean == "<done/>"

        think_body = trace.partition("</think>")[0]
        think_only = re.sub(r"<draft>.*?</draft>", "", think_body, flags=re.S)
        think_only = re.sub(r"<file_sync>.*?</file_sync>", "", think_only, flags=re.S)
        think_only = think_only.removeprefix("<think>\n").removeprefix("<think>").strip()
        total_cot_tokens = len(tokenizer.encode(think_only, add_special_tokens=False)) if think_only else 0
        draft_aware, harness_hits, _ = measure_meta_talk(think_only)

        verbatim_copies = 0
        has_substantive_rev = False
        if len(drafts) >= 2:
            for prev, curr in zip(drafts[:-1], drafts[1:], strict=True):
                if prev["content"].strip() == curr["content"].strip():
                    verbatim_copies += 1
                if is_substantive_revision(prev["content"], curr["content"]):
                    has_substantive_rev = True

        records.append(
            {
                "sample_id": s["sample_id"],
                "rollout_idx": st["rollout_idx"],
                "difficulty": s["metadata"]["difficulty"],
                "ground_truth": gt,
                "question": s["question"],
                "teacher_num_drafts": s["num_drafts"],
                "teacher_init_cot": s["initial_cot_tokens"],
                "teacher_total_cot": s["total_cot_tokens"],
                "teacher_draft_words": [d["word_count"] for d in s["drafts"]],
                "opened_think": opened_think,
                "closed_think": st["closed_think"],
                "clean_done": clean_done,
                "post_think_text": post_clean,
                "hit_budget": st["hit_budget"],
                "hallucinated_file_sync": st["hallucinated_file_sync"],
                "total_gen_tokens": st["total_gen_tokens"],
                "init_cot_tokens": st["init_cot_tokens"],
                "total_cot_tokens": total_cot_tokens,
                "num_drafts": len(drafts),
                "draft_word_traj": [d["words"] for d in drafts],
                "any_interm_tbd": any(d["has_tbd"] for d in drafts[:-1]) if len(drafts) >= 2 else False,
                "final_has_tbd": drafts[-1]["has_tbd"] if drafts else False,
                "any_scratchpad_leak": any(d["has_scratchpad_leak"] for d in drafts),
                "has_meta_confusion": has_meta_confusion(think_only),
                "draft_aware_hits": draft_aware,
                "harness_hits": harness_hits,
                "has_substantive_revision": has_substantive_rev,
                "num_verbatim_copies": verbatim_copies,
                "num_pruned_drafts": st["num_pruned_drafts"],
                "pruned_draft_tokens": st["pruned_draft_tokens"],
                "peak_context_tokens": st["peak_context_tokens"],
                "math_on_draft": verify_final_draft(drafts, gt),
                "math_on_post": check_math_match_verify(post_clean, gt, require_boxed=False) if post_clean else False,
                "drafts": drafts,
                "assistant_trace": trace,
                "context_trace": st["context_trace"],
            }
        )
    return records


def add_draft_prune_summary(summary: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """Attach draft-pruning diagnostics to the standard eval summary."""
    n = max(1, len(records))
    pruned = [r for r in records if r["num_pruned_drafts"] > 0]
    multi = [r for r in records if r["num_drafts"] >= 2]
    total_revs = sum(r["num_drafts"] - 1 for r in multi)
    summary["draft_prune"] = {
        "prune_mode": "delete_draft_keep_file_sync",
        "pruned_rollouts_pct": round(100.0 * len(pruned) / n, 2),
        "mean_pruned_drafts": round(sum(r["num_pruned_drafts"] for r in records) / n, 2),
        "mean_pruned_draft_tokens": round(sum(r["pruned_draft_tokens"] for r in records) / n, 1),
        "mean_pruned_draft_tokens_when_pruned": round(
            sum(r["pruned_draft_tokens"] for r in pruned) / max(1, len(pruned)), 1
        ),
        "mean_peak_context_tokens": round(sum(r["peak_context_tokens"] for r in records) / n, 1),
        "substantive_revision_pct_of_multi": round(
            100.0 * sum(r["has_substantive_revision"] for r in multi) / max(1, len(multi)), 2
        ),
        "verbatim_copy_pct_of_revs": round(
            100.0 * sum(r["num_verbatim_copies"] for r in multi) / max(1, total_revs), 2
        ),
    }
    return summary


def main() -> None:
    """Load benchmark samples and vLLM engine, run zero-shot draft-pruning rollouts, and save artifacts."""
    cfg = resolve_draft_prune_out_dir(parse_eval_args())
    if cfg.mode != "interleaved":
        raise ValueError("Draft pruning only applies to `--mode interleaved`.")

    samples = load_samples(cfg)
    if not samples:
        raise ValueError(f"No {cfg.benchmark} samples found for evaluation.")
    src_desc = cfg.split_manifest if cfg.benchmark == "deepmath" else BENCHMARK_DATASETS[cfg.benchmark][0]
    print(
        f"[draft_prune] Loaded {len(samples)} {cfg.benchmark} problems x k={cfg.k} "
        f"({len(samples) * cfg.k} rollouts) from {src_desc} (use_system_prompt={cfg.use_system_prompt})",
        flush=True,
    )

    t_load = time.time()
    tokenizer = AutoTokenizer.from_pretrained(cfg.model_dir)
    llm = LLM(
        model=cfg.model_dir,
        dtype="bfloat16",
        max_model_len=cfg.max_model_len,
        gpu_memory_utilization=cfg.gpu_memory_utilization,
        enable_prefix_caching=True,
    )
    print(f"Loaded vLLM engine for {cfg.model_dir} in {time.time() - t_load:.1f}s", flush=True)

    t0 = time.time()
    records = run_draft_prune_rollouts(llm, tokenizer, samples, cfg)
    wall_sec = time.time() - t0

    summary = add_draft_prune_summary(summarize_results(records, cfg, wall_sec), records)
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "eval_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    with (out_dir / "eval_traces.jsonl").open("w", encoding="utf-8") as fout:
        for rec in records:
            fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
    (out_dir / "eval_report.md").write_text(render_report(summary, records, cfg.md_limit), encoding="utf-8")

    print("\n=== DRAFT PRUNE EVAL SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved report to {out_dir / 'eval_report.md'}")


if __name__ == "__main__":
    main()
