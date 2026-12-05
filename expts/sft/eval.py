#!/usr/bin/env python3
"""Evaluate a Stage-1 SFT checkpoint in a live `<file_sync>` drafting loop using vLLM.

High-level workflow (see `main()`):
1. Load held-out validation traces from `split_manifest.json` + `data_path`.
2. Load the checkpoint into an offline vLLM `LLM` engine (`enable_prefix_caching=True`).
3. Run multi-turn interactive Stage-1 rollouts across all samples simultaneously:
   - Stop on `</draft>` or `</think>` inside `<think>` (`skip_special_tokens=False`).
   - Whenever a sample closes `</draft>`, overwrite `response.txt` in memory, inject
     `<file_sync>response.txt updated (version V, W words).</file_sync>\\n`, and continue.
   - Whenever a sample closes `</think>`, run a final short completion to check for `<done/>`.
4. Score drafting behavior, `<file_sync>` hallucination, `[TBD]` usage, clean termination,
   and `math_verify` accuracy on the final synced `response.txt`, writing `eval_summary.json`,
   `eval_traces.jsonl`, and `eval_report.md`.

Example:
    CUDA_VISIBLE_DEVICES=0 uv run python -m expts.sft.eval \
        --model-dir /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-run-1/final \
        --num-samples 50
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
import json
import re
import time
from pathlib import Path
from typing import Any

from transformers import AutoTokenizer
from vllm import LLM, SamplingParams
from vllm.inputs import TokensPrompt

from scripts.prompts import REASONER_SYSTEM_PROMPT
from scripts.trace_utils import (
    check_math_match_verify,
    draft_is_incomplete,
    has_meta_confusion,
    has_scratchpad_leak,
    measure_meta_talk,
)


@dataclass
class EvalConfig:
    """Reproducible settings for vLLM-backed Stage-1 live-draft or standard-CoT evaluation."""

    model_dir: str
    mode: str = "interleaved"  # "interleaved" (Stage-1 <file_sync> loop) or "standard" (plain think-then-answer)
    use_system_prompt: bool | None = None  # None -> infer from run_config.json (fallback True for interleaved)
    data_path: str = ""
    split_manifest: str = ""
    out_dir: str = ""
    num_samples: int = 50
    max_model_len: int = 16384
    gpu_memory_utilization: float = 0.85
    max_total_tokens: int = 8192
    max_drafts: int = 8
    temperature: float = 0.6
    top_p: float = 0.95
    seed: int = 42
    md_limit: int = 15


def resolve_paths(cfg: EvalConfig) -> EvalConfig:
    """Infer `data_path`, `split_manifest`, and `out_dir` from `run_config.json` beside `model_dir` or `split_manifest`."""
    model_path = Path(cfg.model_dir)
    run_dir = model_path.parent
    manifest_dir = Path(cfg.split_manifest).parent if cfg.split_manifest else run_dir
    run_cfg_path = run_dir / "run_config.json"
    if not run_cfg_path.is_file():
        run_cfg_path = manifest_dir / "run_config.json"
    run_cfg = json.loads(run_cfg_path.read_text(encoding="utf-8")) if run_cfg_path.is_file() else {}

    if cfg.mode == "standard":
        cfg.use_system_prompt = False
    elif cfg.use_system_prompt is None:
        cfg.use_system_prompt = bool(run_cfg.get("data", {}).get("use_system_prompt", True))

    if not cfg.data_path:
        cfg.data_path = run_cfg.get("data", {}).get(
            "data_path", "/data/ujan/iterative-generation/data/deepmath_20k_v1/sft_filtered.jsonl"
        )
    if not cfg.split_manifest:
        candidate = run_dir / "split_manifest.json"
        if candidate.is_file():
            cfg.split_manifest = str(candidate)
    if not cfg.out_dir:
        mode_tag = "_standard" if cfg.mode == "standard" else ("" if cfg.use_system_prompt else "_nosys")
        cfg.out_dir = str(manifest_dir / "eval" / f"{model_path.name}{mode_tag}_val{cfg.num_samples}_s{cfg.seed}")
    return cfg


def load_val_samples(data_path: Path, split_manifest: str, num_samples: int) -> list[dict[str, Any]]:
    """Load the first `num_samples` held-out validation traces from `split_manifest.json`."""
    if not split_manifest or not Path(split_manifest).is_file():
        raise FileNotFoundError(f"split_manifest.json not found: {split_manifest!r}")
    manifest = json.loads(Path(split_manifest).read_text(encoding="utf-8"))
    val_ids: list[str] = manifest["val_ids"]
    wanted = set(val_ids[:num_samples] if num_samples > 0 else val_ids)

    by_id: dict[str, dict[str, Any]] = {}
    with data_path.open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec["sample_id"] in wanted:
                by_id[rec["sample_id"]] = rec
            if len(by_id) == len(wanted):
                break
    return [by_id[sid] for sid in val_ids if sid in by_id]


def encode_prompt(tokenizer: AutoTokenizer, text: str) -> TokensPrompt:
    """Encode a rendered prompt with `add_special_tokens=False` to avoid double-BOS in vLLM."""
    return TokensPrompt(prompt_token_ids=tokenizer.encode(text, add_special_tokens=False))


def run_standard_rollouts(
    llm: LLM,
    tokenizer: AutoTokenizer,
    samples: list[dict[str, Any]],
    cfg: EvalConfig,
) -> list[dict[str, Any]]:
    """Run standard think-then-answer baseline rollouts (no drafting prompt or `<file_sync>` loop)."""
    t0 = time.time()
    prompts: list[TokensPrompt] = []
    params: list[SamplingParams] = []
    for idx, s in enumerate(samples):
        prompt = tokenizer.apply_chat_template(
            [{"role": "user", "content": s["question"]}],
            tokenize=False,
            add_generation_prompt=True,
        )
        prompts.append(encode_prompt(tokenizer, prompt))
        params.append(
            SamplingParams(
                temperature=cfg.temperature,
                top_p=cfg.top_p,
                max_tokens=cfg.max_total_tokens,
                skip_special_tokens=False,
                seed=cfg.seed + idx * 100,
            )
        )

    outputs = llm.generate(prompts, params, use_tqdm=False)
    print(f"  standard baseline: generated {len(samples)} samples ({time.time() - t0:.1f}s)", flush=True)

    records: list[dict[str, Any]] = []
    for s, req_out in zip(samples, outputs, strict=True):
        comp = req_out.outputs[0]
        trace = comp.text
        gt = s["metadata"]["final_answer"]
        hit_budget = comp.finish_reason == "length"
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

        total_cot_tokens = len(tokenizer.encode(think_only, add_special_tokens=False)) if think_only else 0
        finished = (not hit_budget) and bool(post_clean)
        records.append(
            {
                "sample_id": s["sample_id"],
                "difficulty": s["metadata"]["difficulty"],
                "ground_truth": gt,
                "question": s["question"],
                "teacher_num_drafts": s["num_drafts"],
                "teacher_init_cot": s["initial_cot_tokens"],
                "teacher_total_cot": s["total_cot_tokens"],
                "teacher_draft_words": [d["word_count"] for d in s["drafts"]],
                "opened_think": opened_think,
                "closed_think": closed_think,
                "clean_done": finished,
                "post_think_text": post_clean,
                "hit_budget": hit_budget,
                "hallucinated_file_sync": 0,
                "total_gen_tokens": len(comp.token_ids),
                "init_cot_tokens": None,
                "total_cot_tokens": total_cot_tokens,
                "num_drafts": 0,
                "draft_word_traj": [],
                "any_interm_tbd": False,
                "final_has_tbd": False,
                "any_scratchpad_leak": False,
                "has_meta_confusion": False,
                "draft_aware_hits": 0,
                "harness_hits": 0,
                "math_on_draft": False,
                "math_on_post": check_math_match_verify(post_clean, gt) if post_clean else False,
                "drafts": [],
                "assistant_trace": trace,
            }
        )
    return records


def run_vllm_rollouts(
    llm: LLM,
    tokenizer: AutoTokenizer,
    samples: list[dict[str, Any]],
    cfg: EvalConfig,
) -> list[dict[str, Any]]:
    """Run live Stage-1 `<file_sync>` rollouts across all samples via vLLM continuous batching."""
    states: list[dict[str, Any]] = []
    for idx, s in enumerate(samples):
        messages = [{"role": "user", "content": s["question"]}]
        if cfg.use_system_prompt:
            messages.insert(0, {"role": "system", "content": REASONER_SYSTEM_PROMPT})
        base_prompt = tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
        )
        states.append(
            {
                "idx": idx,
                "sample": s,
                "base_prompt": base_prompt,
                "assistant_trace": "",
                "drafts": [],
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

    # Phase 1: Interleaved `<think>` + `<draft>...</draft>` -> `<file_sync>` loop.
    for turn in range(1, cfg.max_drafts + 2):
        active = [st for st in states if st["active_think"]]
        if not active:
            break

        turn_t0 = time.time()
        prompts: list[TokensPrompt] = []
        params: list[SamplingParams] = []
        runnable: list[dict[str, Any]] = []
        for st in active:
            rem = cfg.max_total_tokens - st["total_gen_tokens"]
            if rem <= 32:
                st["hit_budget"] = True
                st["active_think"] = False
                continue
            runnable.append(st)
            prompts.append(encode_prompt(tokenizer, st["base_prompt"] + st["assistant_trace"]))
            params.append(
                SamplingParams(
                    temperature=cfg.temperature,
                    top_p=cfg.top_p,
                    max_tokens=rem,
                    stop=["</draft>", "</think>"],
                    include_stop_str_in_output=True,
                    skip_special_tokens=False,
                    seed=cfg.seed + st["idx"] * 100 + turn,
                )
            )
        if not runnable:
            break

        outputs = llm.generate(prompts, params, use_tqdm=False)

        n_synced = 0
        n_closed = 0
        for st, req_out in zip(runnable, outputs, strict=True):
            comp = req_out.outputs[0]
            chunk = comp.text
            n_toks = len(comp.token_ids)
            st["total_gen_tokens"] += n_toks
            if "<file_sync>" in chunk or "</file_sync>" in chunk:
                st["hallucinated_file_sync"] += 1

            idx_draft_end = chunk.find("</draft>")
            idx_think_end = chunk.find("</think>")

            # Case 1: Model closed a `<draft>` inside `<think>` -> sync `response.txt` and resume.
            if idx_draft_end != -1 and (idx_think_end == -1 or idx_draft_end < idx_think_end):
                end_cut = idx_draft_end + len("</draft>")
                if chunk[end_cut : end_cut + 1] == "\n":
                    end_cut += 1
                kept = chunk[:end_cut]
                # Search across the full accumulated trace in case `<draft>` opened on an earlier turn.
                full_with_kept = st["assistant_trace"] + kept
                close_pos = full_with_kept.rfind("</draft>")
                open_idx = full_with_kept.rfind("<draft>", 0, close_pos)
                draft_content = full_with_kept[open_idx + len("<draft>") : close_pos].strip() if open_idx != -1 else ""

                st["assistant_trace"] = full_with_kept
                if st["init_cot_tokens"] is None:
                    first_d = st["assistant_trace"].find("<draft>")
                    if first_d != -1:
                        cot_prefix = st["assistant_trace"][:first_d].removeprefix("<think>\n").removeprefix("<think>")
                        st["init_cot_tokens"] = len(tokenizer.encode(cot_prefix.strip(), add_special_tokens=False))

                if draft_content and len(st["drafts"]) < cfg.max_drafts:
                    ver = len(st["drafts"]) + 1
                    words = len(draft_content.split())
                    sep = "" if st["assistant_trace"].endswith("\n") else "\n"
                    st["assistant_trace"] += (
                        f"{sep}<file_sync>response.txt updated (version {ver}, {words} words).</file_sync>\n"
                    )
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

            # Case 2: Model emitted `</think>` -> queue for post-`</think>` completion (`<done/>`).
            if idx_think_end != -1:
                end_cut = idx_think_end + len("</think>")
                if chunk[end_cut : end_cut + 1] == "\n":
                    end_cut += 1
                st["assistant_trace"] += chunk[:end_cut]
                st["closed_think"] = True
                st["active_think"] = False
                st["needs_post"] = True
                n_closed += 1
                continue

            # Case 3: Hit EOS or total token budget without a stop tag.
            st["assistant_trace"] += chunk
            st["active_think"] = False
            if comp.finish_reason == "length" or st["total_gen_tokens"] >= cfg.max_total_tokens:
                st["hit_budget"] = True

        rem_active = sum(1 for st in states if st["active_think"])
        print(
            f"  turn {turn}: active={len(runnable)} -> synced={n_synced}, closed_think={n_closed}, remaining={rem_active} ({time.time() - turn_t0:.1f}s)",
            flush=True,
        )

    # Phase 2: Generate post-`</think>` output for all sequences that closed `</think>`.
    post_queue = [st for st in states if st["needs_post"]]
    if post_queue:
        t_post = time.time()
        prompts = [encode_prompt(tokenizer, st["base_prompt"] + st["assistant_trace"]) for st in post_queue]
        params = [
            SamplingParams(
                temperature=cfg.temperature,
                top_p=cfg.top_p,
                max_tokens=256,
                skip_special_tokens=False,
                seed=cfg.seed + st["idx"] * 100 + 99,
            )
            for st in post_queue
        ]
        outputs = llm.generate(prompts, params, use_tqdm=False)
        for st, req_out in zip(post_queue, outputs, strict=True):
            comp = req_out.outputs[0]
            st["total_gen_tokens"] += len(comp.token_ids)
            if "<file_sync>" in comp.text or "</file_sync>" in comp.text:
                st["hallucinated_file_sync"] += 1
            st["post_think_text"] = comp.text
            st["assistant_trace"] += comp.text
        print(f"  post-</think>: completed {len(post_queue)} samples ({time.time() - t_post:.1f}s)", flush=True)

    # Score every rollout.
    records: list[dict[str, Any]] = []
    for st in states:
        s = st["sample"]
        gt = s["metadata"]["final_answer"]
        trace = st["assistant_trace"]
        drafts = st["drafts"]
        final_draft = drafts[-1]["content"] if drafts else ""
        post_clean = re.sub(r"<\|im_end\|>|</s>", "", st["post_think_text"]).strip()
        opened_think = trace.startswith("<think>")
        clean_done = opened_think and st["closed_think"] and post_clean == "<done/>"

        think_body = trace.partition("</think>")[0]
        think_only = re.sub(r"<draft>.*?</draft>", "", think_body, flags=re.S)
        think_only = re.sub(r"<file_sync>.*?</file_sync>", "", think_only, flags=re.S)
        think_only = think_only.removeprefix("<think>\n").removeprefix("<think>").strip()
        total_cot_tokens = len(tokenizer.encode(think_only, add_special_tokens=False))
        draft_aware, harness_hits, _ = measure_meta_talk(think_only)

        records.append(
            {
                "sample_id": s["sample_id"],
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
                "math_on_draft": check_math_match_verify(final_draft, gt) if final_draft else False,
                "math_on_post": check_math_match_verify(post_clean, gt) if post_clean else False,
                "drafts": drafts,
                "assistant_trace": trace,
            }
        )
    return records


def summarize_results(records: list[dict[str, Any]], cfg: EvalConfig, wall_sec: float) -> dict[str, Any]:
    """Compute aggregate drafting behavior, protocol hygiene, and math accuracy metrics."""
    n = len(records)
    pct = lambda k, d=n: round(k / max(1, d) * 100, 2)

    multi = [r for r in records if r["num_drafts"] >= 2]
    init_cots = sorted(r["init_cot_tokens"] for r in records if r["init_cot_tokens"] is not None)
    tot_cots = sorted(r["total_cot_tokens"] for r in records)
    tot_gens = sorted(r["total_gen_tokens"] for r in records)
    t_init = sorted(r["teacher_init_cot"] for r in records)
    t_tot = sorted(r["teacher_total_cot"] for r in records)

    def quantiles(vals: list[int]) -> dict[str, float]:
        if not vals:
            return {}
        m = len(vals)
        return {
            "mean": round(sum(vals) / m, 1),
            "p25": vals[m // 4],
            "p50": vals[m // 2],
            "p75": vals[(3 * m) // 4],
            "p90": vals[int(m * 0.9)],
        }

    return {
        "config": asdict(cfg),
        "n_samples": n,
        "wall_sec": round(wall_sec, 1),
        "opened_think_pct": pct(sum(r["opened_think"] for r in records)),
        "closed_think_pct": pct(sum(r["closed_think"] for r in records)),
        "any_draft_pct": pct(sum(r["num_drafts"] >= 1 for r in records)),
        "multi_draft_pct": pct(len(multi)),
        "mean_num_drafts": round(sum(r["num_drafts"] for r in records) / max(1, n), 2),
        "teacher_mean_num_drafts": round(sum(r["teacher_num_drafts"] for r in records) / max(1, n), 2),
        "num_drafts_dist": dict(sorted(Counter(r["num_drafts"] for r in records).items())),
        "interm_tbd_pct_of_multi": pct(sum(r["any_interm_tbd"] for r in multi), len(multi)),
        "final_has_tbd_pct": pct(sum(r["final_has_tbd"] for r in records)),
        "clean_drafts_pct": pct(sum(not r["any_scratchpad_leak"] for r in records)),
        "hallucinated_file_sync_pct": pct(sum(r["hallucinated_file_sync"] > 0 for r in records)),
        "clean_done_pct": pct(sum(r["clean_done"] for r in records)),
        "hit_budget_pct": pct(sum(r["hit_budget"] for r in records)),
        "meta_confusion_pct": pct(sum(r["has_meta_confusion"] for r in records)),
        "math_pass_on_draft": sum(r["math_on_draft"] for r in records),
        "math_pass_on_draft_pct": pct(sum(r["math_on_draft"] for r in records)),
        "math_pass_on_post": sum(r["math_on_post"] for r in records),
        "math_pass_on_post_pct": pct(sum(r["math_on_post"] for r in records)),
        "math_pass_among_multi_draft_pct": pct(sum(r["math_on_draft"] for r in multi), len(multi)),
        "math_pass_among_clean_done_pct": pct(
            sum((r["math_on_post"] if cfg.mode == "standard" else r["math_on_draft"]) for r in records if r["clean_done"]),
            sum(r["clean_done"] for r in records),
        ),
        "student_init_cot_tokens": quantiles(init_cots),
        "teacher_init_cot_tokens": quantiles(t_init),
        "student_total_cot_tokens": quantiles(tot_cots),
        "student_total_gen_tokens": quantiles(tot_gens),
        "teacher_total_cot_tokens": quantiles(t_tot),
    }


def render_report(summary: dict[str, Any], records: list[dict[str, Any]], md_limit: int) -> str:
    """Render a compact Markdown report with aggregate metrics, per-sample table, and trace previews."""
    cfg = summary["config"]
    is_std = cfg.get("mode") == "standard"
    math_key = "math_on_post" if is_std else "math_on_draft"
    math_cnt = summary["math_pass_on_post"] if is_std else summary["math_pass_on_draft"]
    math_pct = summary["math_pass_on_post_pct"] if is_std else summary["math_pass_on_draft_pct"]
    model_path = Path(cfg["model_dir"])
    lines = [
        f"# Evaluation (`{model_path.parent.name}/{model_path.name}`, mode=`{cfg.get('mode', 'interleaved')}`, system_prompt=`{cfg.get('use_system_prompt', True)}`)",
        "",
        f"- **Held-out val samples:** {summary['n_samples']} (wall={summary['wall_sec']}s)",
        f"- **Opened `<think>`:** {summary['opened_think_pct']}% | **Closed `</think>`:** {summary['closed_think_pct']}% | **Any `<draft>`:** {summary['any_draft_pct']}% | **Multi-draft (`>=2`):** **{summary['multi_draft_pct']}%** (mean={summary['mean_num_drafts']} vs teacher={summary['teacher_mean_num_drafts']})",
        f"- **Draft count dist:** `{summary['num_drafts_dist']}`",
        f"- **Init CoT before draft v1 (tok):** student={summary['student_init_cot_tokens']} vs teacher={summary['teacher_init_cot_tokens']}",
        f"- **Total CoT (tok):** student={summary['student_total_cot_tokens']} vs teacher={summary['teacher_total_cot_tokens']}",
        f"- **Total generated (tok):** student={summary['student_total_gen_tokens']}",
        f"- **Protocol hygiene:** interm `[TBD]` (of multi)={summary['interm_tbd_pct_of_multi']}% | final `[TBD]`={summary['final_has_tbd_pct']}% | clean drafts={summary['clean_drafts_pct']}% | hallucinated `<file_sync>`={summary['hallucinated_file_sync_pct']}% | clean finish={summary['clean_done_pct']}% | hit budget={summary['hit_budget_pct']}%",
        f"- **Math (`math_verify`):** **{math_cnt}/{summary['n_samples']} ({math_pct}%)** *(among finished: {summary['math_pass_among_clean_done_pct']}%)*",
        "",
        "## Per-Sample Summary",
        "",
        "| Sample ID | Diff | Teacher Drafts | Student Init/Tot CoT | Student Drafts (words) | Mid `[TBD]` | Fin `[TBD]` | Leak | H-Sync | Done? | Math |",
        "| :--- | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in records:
        sw = "→".join(f"{w}w" for w in r["draft_word_traj"]) if r["draft_word_traj"] else "none"
        init_s = str(r["init_cot_tokens"]) if r["init_cot_tokens"] is not None else "-"
        done_s = "Yes" if r["clean_done"] else ("BUDG" if r["hit_budget"] else "No")
        lines.append(
            f"| `{r['sample_id']}` | {r['difficulty']} | {r['teacher_num_drafts']} | "
            f"{init_s} / {r['total_cot_tokens']} | {r['num_drafts']} ({sw}) | "
            f"{'Yes' if r['any_interm_tbd'] else 'No'} | {'YES' if r['final_has_tbd'] else 'No'} | "
            f"{'LEAK' if r['any_scratchpad_leak'] else 'No'} | {r['hallucinated_file_sync']} | {done_s} | "
            f"{'PASS' if r[math_key] else 'FAIL'} |"
        )

    for r in records[:md_limit]:
        lines.extend(
            [
                "",
                "---",
                "",
                f"## `{r['sample_id']}` *(diff={r['difficulty']}, gt=`{r['ground_truth']}`, drafts={r['num_drafts']}, done={r['clean_done']}, math={r[math_key]})*",
                "",
                f"**Question:** {r['question']}",
                "",
                "```text",
                r["assistant_trace"],
                "```",
            ]
        )
    return "\n".join(lines)


def parse_args() -> EvalConfig:
    """Parse CLI arguments into an `EvalConfig`."""
    parser = argparse.ArgumentParser(description="Evaluate Stage-1 SFT or standard-CoT baseline via vLLM.")
    parser.add_argument("--model-dir", required=True, help="Path to checkpoint/final dir or HuggingFace model ID.")
    parser.add_argument("--mode", choices=("interleaved", "standard"), default="interleaved")
    parser.add_argument(
        "--use-system-prompt",
        "--system-prompt",
        dest="use_system_prompt",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include REASONER_SYSTEM_PROMPT in interleaved mode (defaults to run_config.json or True).",
    )
    parser.add_argument("--data-path", default="", help="Optional traces JSONL (defaults to run_config.json).")
    parser.add_argument("--split-manifest", default="", help="Optional split_manifest.json (defaults to run dir).")
    parser.add_argument("--out-dir", default="", help="Output directory for eval artifacts.")
    parser.add_argument("--num-samples", type=int, default=50, help="Number of val samples (0 = all val).")
    parser.add_argument("--max-model-len", type=int, default=16384)
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.85)
    parser.add_argument("--max-total-tokens", type=int, default=8192)
    parser.add_argument("--max-drafts", type=int, default=8)
    parser.add_argument("--temperature", type=float, default=0.6)
    parser.add_argument("--top-p", type=float, default=0.95)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--md-limit", type=int, default=15)
    ns = parser.parse_args()
    return resolve_paths(EvalConfig(**vars(ns)))


def main() -> None:
    """Load held-out val samples and vLLM engine, run rollouts, and save summary + report."""
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    samples = load_val_samples(Path(cfg.data_path), cfg.split_manifest, cfg.num_samples)
    print(
        f"Loaded {len(samples)} held-out val samples from {cfg.split_manifest} "
        f"(mode={cfg.mode}, use_system_prompt={cfg.use_system_prompt})",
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
    if cfg.mode == "standard":
        records = run_standard_rollouts(llm, tokenizer, samples, cfg)
    else:
        records = run_vllm_rollouts(llm, tokenizer, samples, cfg)
    wall_sec = time.time() - t0

    summary = summarize_results(records, cfg, wall_sec)
    (out_dir / "eval_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    with (out_dir / "eval_traces.jsonl").open("w", encoding="utf-8") as fout:
        for r in records:
            fout.write(json.dumps(r, ensure_ascii=False) + "\n")
    (out_dir / "eval_report.md").write_text(render_report(summary, records, cfg.md_limit), encoding="utf-8")

    print("\n=== EVAL SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved report to {out_dir / 'eval_report.md'}")


if __name__ == "__main__":
    main()
