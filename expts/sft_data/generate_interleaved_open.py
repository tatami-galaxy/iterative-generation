#!/usr/bin/env python3
"""Generate Stage-1 interleaved traces with open-ended, freely editable working drafts (no `[TBD]`).

Keeps `generate_interleaved.py` untouched and reuses its model-format detection, lookahead
chunking, breakpoint selection, and two-phase drafter execution with three open-ended changes:
1. Uses open-ended (no `[TBD]`) prompts framing `response.txt` as a provisional working draft
   that evolves into the clean user-facing final response.
2. Keys the 32-token post-`<file_sync>` close-think guard off `trigger == "pause"` rather than
   `[TBD]` presence, since intermediate working drafts do not use `[TBD]` placeholders.
3. Always runs the final Call-B2 pass so rough working notes / open questions in the last
   intermediate draft are synthesized into a clean final response (allowing `NO_CHANGE` only
   when `current_draft` is non-empty and already clean/final).

Example:
    HF_HOME=/data/ujan/hf_cache uv run python -m expts.sft_data.generate_interleaved_open \\
        --base-url http://127.0.0.1:8015/v1 \\
        --model meta-models/Muse-Glimmer-1.5-30B \\
        --deepmath-n 10 --tulu-n 0 --final-think-budget 16384 \\
        --seed 123 \\
        --out-dir /data/ujan/iterative-generation/outputs/muse_glimmer_open_pilot10
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace
import difflib
import json
from pathlib import Path
import time
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer

from expts.sft_data.generate_interleaved import (
    DraftOutput,
    ModelFormat,
    RolloutConfig,
    RolloutState,
    append_thought_chunk,
    build_run_summary,
    build_trace_result,
    call_drafter,
    detect_model_format,
    generate_think_chunk,
    get_step_budgets,
    init_rollout_state,
    load_completed_sample_ids,
    parse_args,
    resolve_sampling_defaults,
    resolve_think_step,
    should_apply_draft,
)
from utils.prompts import (
    REASONER_OPEN_SYSTEM_PROMPT,
    REASONER_OPEN_SYSTEM_PROMPT_CHANNEL,
    build_open_final_updater_prompt,
    build_open_intermediate_updater_prompt,
)
from utils.trace_utils import (
    DraftRecord,
    TraceResult,
    draft_is_incomplete,
    has_plan_scaffolding,
    has_scratchpad_leak,
    is_substantive_revision,
    load_pilot_samples,
    render_markdown_report,
    sync_response_file,
)


def with_open_reasoner_prompt(fmt: ModelFormat) -> ModelFormat:
    """Return a copy of `fmt` using the open-ended (no `[TBD]`) reasoner system prompt."""
    prompt = REASONER_OPEN_SYSTEM_PROMPT if fmt.uses_think_tags else REASONER_OPEN_SYSTEM_PROMPT_CHANNEL
    return replace(fmt, reasoner_system_prompt=prompt)


def generate_open_intermediate_draft(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    question: str,
    state: RolloutState,
    step: int,
) -> DraftOutput:
    """Call B2 (open working-draft mode): freely update `response.txt` without `[TBD]` or solving ahead."""
    prompt = build_open_intermediate_updater_prompt(
        tokenizer=tokenizer,
        question=question,
        current_draft=state.current_draft,
        new_thoughts=state.new_thoughts,
        draft_version=state.draft_version,
        step=step,
        uses_think_tags=fmt.uses_think_tags,
        reasoning_effort=(cfg.drafter_effort if fmt.supports_reasoning_effort else None),
    )
    return call_drafter(client, tokenizer, cfg, fmt, prompt)


def generate_open_final_draft(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    question: str,
    state: RolloutState,
) -> DraftOutput:
    """Call B2 (open final mode): always inspect `current_draft` and synthesize a clean final response."""
    # Without `[TBD]`, an intermediate working draft may still contain rough notes or open questions
    # even when `new_thoughts` is empty, so always invoke Call B2 to judge or finalize.
    allow_no_change = (
        bool(state.current_draft.strip())
        and not draft_is_incomplete(state.current_draft)
        and not has_plan_scaffolding(state.current_draft)
    )
    prompt = build_open_final_updater_prompt(
        tokenizer=tokenizer,
        question=question,
        current_draft=state.current_draft,
        all_thoughts="\n\n".join(state.all_thoughts),
        allow_no_change=allow_no_change,
        uses_think_tags=fmt.uses_think_tags,
        reasoning_effort=(cfg.drafter_effort if fmt.supports_reasoning_effort else None),
    )
    return call_drafter(client, tokenizer, cfg, fmt, prompt)


def apply_and_sync_open_draft(
    state: RolloutState,
    sample_dir: Path | None,
    draft_out: DraftOutput,
    step: int,
    trigger: str,
    cut_label: str = "",
    close_trace: bool = False,
) -> None:
    """Sync `draft_out.text` to `response.txt`, splice `<draft>` + `<file_sync>`, and set post-sync guard."""
    content = draft_out.text
    sim = difflib.SequenceMatcher(None, state.current_draft, content).ratio() if state.current_draft else 0.0
    revised = is_substantive_revision(state.current_draft, content)
    leak = has_scratchpad_leak(content)

    state.draft_version += 1
    words, sync_tag = sync_response_file(sample_dir, state.draft_version, content)

    suffix = "\n</think>\n<done/>" if close_trace else "\n"
    draft_block = f"\n<draft>\n{content}\n</draft>\n{sync_tag}"
    state.model_trace += draft_block + "\n"
    state.assistant_trace += draft_block + suffix

    state.drafts.append(
        DraftRecord(
            version=state.draft_version,
            step=step,
            trigger=trigger,
            word_count=words,
            similarity_to_prev=round(sim, 3),
            is_revision=revised,
            has_scratchpad_leak=leak,
            content=content,
            cut_label=cut_label,
            drafter_think=draft_out.think,
            drafter_think_tokens=draft_out.think_tokens,
            drafter_think_capped=draft_out.think_capped,
            truncated=draft_out.truncated,
        )
    )
    state.segments.append(
        {
            "type": "draft",
            "version": state.draft_version,
            "step": step,
            "trigger": trigger,
            "words": words,
            "is_revision": revised,
            "has_scratchpad_leak": leak,
            "sync_tag": sync_tag,
            "cut_label": cut_label,
            "drafter_think": draft_out.think,
            "drafter_think_tokens": draft_out.think_tokens,
            "drafter_think_capped": draft_out.think_capped,
            "text": content,
        }
    )
    state.current_draft = content
    state.new_thoughts = ""
    state.just_synced = True
    # Key the 32-token close-think guard off forced mid-reasoning pauses instead of `[TBD]` presence.
    state.just_synced_incomplete = (trigger == "pause") or draft_is_incomplete(content)


def rollout_sample_open(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    fmt: ModelFormat,
    sample: dict[str, Any],
    files_root: Path | None,
) -> RolloutState:
    """Run one complete open-ended (no `[TBD]`) Stage-1 interleaved rollout (thread-safe)."""
    sample_dir = (files_root / sample["sample_id"]) if files_root is not None else None
    state = init_rollout_state(tokenizer, sample["question"], cfg, fmt)

    # --- Interleaved think -> B1 cut-point -> open B2 working-draft -> file_sync loop ---
    for step in range(1, cfg.max_steps + 1):
        win_min, win_max, gen_budget = get_step_budgets(step, cfg)
        state.pause_budgets.append(gen_budget)

        # Call A: generate the next private-reasoning lookahead chunk.
        raw_chunk, finish_reason, stop_reason = generate_think_chunk(client, cfg, fmt, state, gen_budget)
        state.just_synced = False
        state.just_synced_incomplete = False

        # Call B1 (when needed): select a clean semantic boundary inside `[win_min, win_max]`.
        kept_chunk, cut_label, stopped_thinking, hit_max = resolve_think_step(
            client, tokenizer, cfg, fmt, state, raw_chunk, finish_reason, stop_reason, win_min, win_max, step
        )
        append_thought_chunk(state, tokenizer, step, gen_budget, kept_chunk, finish_reason, stop_reason, cut_label)

        if stopped_thinking:
            state.finished_thinking = True
            break
        if hit_max:
            state.hit_max_steps = True
            break

        # Call B2 (open working-draft mode): update `response.txt` without `[TBD]` or solving ahead.
        # Treat as `pause` if Call B1 forced an earlier cut before a late voluntary `<draft>`.
        trigger = "voluntary_draft" if (stop_reason == "<draft>" and cut_label == "voluntary_draft") else "pause"
        draft_out = generate_open_intermediate_draft(client, tokenizer, cfg, fmt, sample["question"], state, step)
        if draft_out.truncated:
            state.any_draft_truncated = True
            if not state.assistant_trace.endswith("\n"):
                state.model_trace += "\n"
                state.assistant_trace += "\n"
        elif should_apply_draft(draft_out, state.current_draft):
            apply_and_sync_open_draft(state, sample_dir, draft_out, step, trigger=trigger, cut_label=cut_label)
        else:
            state.num_no_change += 1
            if not state.assistant_trace.endswith("\n"):
                state.model_trace += "\n"
                state.assistant_trace += "\n"

    # --- Final polish pass (Call B2): turn working notes into clean final response & close trace ---
    final_out = generate_open_final_draft(client, tokenizer, cfg, fmt, sample["question"], state)
    if final_out.truncated:
        state.any_draft_truncated = True
        state.assistant_trace += "\n</think>\n<done/>"
    elif should_apply_draft(final_out, state.current_draft):
        final_trigger = "final" if state.finished_thinking else "forced_final"
        apply_and_sync_open_draft(
            state,
            sample_dir,
            final_out,
            step=len(state.pause_budgets),
            trigger=final_trigger,
            cut_label="final",
            close_trace=True,
        )
    else:
        state.assistant_trace += "\n</think>\n<done/>"

    return state


def main() -> None:
    """Run open-ended (no `[TBD]`) Stage-1 interleaved rollout generation across sampled prompts."""
    # 1. Parse CLI args, detect model format, swap in open-ended reasoner prompt, and save config.
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files_root: Path | None = (out_dir / "files") if cfg.save_files else None
    if files_root is not None:
        files_root.mkdir(parents=True, exist_ok=True)

    print(f"Loading tokenizer for {cfg.model}...", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(cfg.model)
    fmt = with_open_reasoner_prompt(detect_model_format(tokenizer))
    resolve_sampling_defaults(cfg, fmt)
    cfg_payload = {**asdict(cfg), "draft_style": "open_no_tbd"}
    (out_dir / "config.json").write_text(json.dumps(cfg_payload, indent=2), encoding="utf-8")
    print(
        f"Style=open_no_tbd | Format={fmt.name} | close_think={fmt.close_think_token!r} (id={fmt.close_think_id}) | "
        f"sampling: reasoner_T={cfg.reasoner_temp}, updater_T={cfg.updater_temp}, top_p={cfg.top_p}, top_k={cfg.top_k} | "
        f"effort: reasoner={cfg.reasoner_effort}, drafter={cfg.drafter_effort}",
        flush=True,
    )

    # 2. Sample prompts and initialize the local vLLM OpenAI client.
    print(
        f"Sampling {cfg.deepmath_n} DeepMath [{cfg.diff_min}, {cfg.diff_max}] + {cfg.tulu_n} Tulu-IF prompts (seed={cfg.seed})...",
        flush=True,
    )
    samples = load_pilot_samples(cfg.deepmath_n, cfg.tulu_n, cfg.seed, cfg.diff_min, cfg.diff_max)
    if cfg.only_sample_ids:
        wanted = set(cfg.only_sample_ids)
        samples = [s for s in samples if s["sample_id"] in wanted]

    jsonl_path = out_dir / "traces.jsonl"
    errors_path = out_dir / "errors.jsonl"
    md_path = out_dir / "traces.md"

    if cfg.resume:
        already_done = load_completed_sample_ids(jsonl_path)
        if already_done:
            samples = [s for s in samples if s["sample_id"] not in already_done]
            print(f"Resuming: skipping {len(already_done)} already-completed sample(s).", flush=True)

    workers = max(1, min(cfg.workers, len(samples))) if samples else 1
    http_client = httpx.Client(
        limits=httpx.Limits(
            max_connections=max(128, workers * 2),
            max_keepalive_connections=max(64, workers),
        ),
        timeout=600.0,
    )
    client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key, http_client=http_client, max_retries=3)
    print(
        f"Running {len(samples)} prompts with {workers} worker(s) "
        f"(save_files={cfg.save_files}, md_limit={cfg.md_limit}, resume={cfg.resume}).",
        flush=True,
    )

    # 3. Execute rollouts concurrently, scoring `math_verify` on the main thread (SIGALRM-safe).
    completed: list[TraceResult] = []
    completion_times: list[float] = []
    preview_results: list[TraceResult] = []
    error_count = 0
    valid_count = 0
    tbd_leak_drafts = 0
    total_drafts = 0
    wall_start = time.time()

    jsonl_mode = "a" if (cfg.resume and jsonl_path.exists()) else "w"
    with jsonl_path.open(jsonl_mode, encoding="utf-8") as fout:

        def record_completion(sample: dict[str, Any], state: RolloutState) -> None:
            nonlocal valid_count, tbd_leak_drafts, total_drafts
            res = build_trace_result(sample, state)
            fout.write(json.dumps(asdict(res), ensure_ascii=False) + "\n")
            fout.flush()

            completed.append(res)
            completion_times.append(time.time())
            if res.sft_valid:
                valid_count += 1
            total_drafts += len(res.drafts)
            tbd_hits = sum(1 for d in res.drafts if draft_is_incomplete(d.content))
            tbd_leak_drafts += tbd_hits
            if cfg.md_limit > 0 and len(preview_results) < cfg.md_limit:
                preview_results.append(res)

            elapsed_wall = time.time() - wall_start
            rate_min = (len(completed) / elapsed_wall * 60) if elapsed_wall > 0 else 0.0
            word_traj = "->".join(f"{d.word_count}w" for d in res.drafts)
            b2_toks = sum(d.drafter_think_tokens for d in res.drafts)
            b2_caps = sum(1 for d in res.drafts if d.drafter_think_capped)
            tbd_flag = f" | tbd_leak={tbd_hits}" if tbd_hits else ""
            print(
                f"[{len(completed)}/{len(samples)} | {rate_min:.1f}/min | valid={valid_count}] "
                f"{res.sample_id} ({res.elapsed_sec}s) | cot={res.initial_cot_tokens}/{res.total_cot_tokens}tok | "
                f"b2={b2_toks}tok(caps={b2_caps}) | drafts={res.num_drafts} ({word_traj}) | "
                f"math={res.answer_match} | valid={res.sft_valid} {res.reject_reasons or ''}{tbd_flag}",
                flush=True,
            )

        def record_error(sample: dict[str, Any], exc: Exception) -> None:
            nonlocal error_count
            error_count += 1
            err_rec = {"sample_id": sample["sample_id"], "error": f"{type(exc).__name__}: {exc}"}
            with errors_path.open("a", encoding="utf-8") as ferr:
                ferr.write(json.dumps(err_rec, ensure_ascii=False) + "\n")
            print(f"[ERROR] {sample['sample_id']}: {err_rec['error']}", flush=True)

        if workers == 1:
            for sample in samples:
                try:
                    state = rollout_sample_open(client, tokenizer, cfg, fmt, sample, files_root)
                    record_completion(sample, state)
                except Exception as exc:
                    record_error(sample, exc)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_to_sample = {
                    pool.submit(rollout_sample_open, client, tokenizer, cfg, fmt, sample, files_root): sample
                    for sample in samples
                }
                for fut in as_completed(future_to_sample):
                    sample = future_to_sample[fut]
                    try:
                        state = fut.result()
                    except Exception as exc:
                        record_error(sample, exc)
                        continue
                    record_completion(sample, state)

    # 4. Write Markdown preview and summary.json (including intermediate `[TBD]` leak count).
    wall_sec = time.time() - wall_start
    if cfg.md_limit > 0 and preview_results:
        md_path.write_text(render_markdown_report(preview_results, cfg.model), encoding="utf-8")

    summary = build_run_summary(cfg, completed, completion_times, wall_sec, error_count, jsonl_path)
    summary["draft_style"] = "open_no_tbd"
    summary["tbd_leak_drafts"] = f"{tbd_leak_drafts}/{total_drafts}"
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    http_client.close()

    print("\n=== RUN SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved JSONL to {jsonl_path}")
    if cfg.md_limit > 0 and preview_results:
        print(f"Saved Markdown preview ({len(preview_results)} traces) to {md_path}")


if __name__ == "__main__":
    main()
