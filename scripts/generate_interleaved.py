#!/usr/bin/env python3
"""Generate Stage-1 interleaved thinking + mutable-file drafting traces via local vLLM.

High-level loop (see `main()`):
1. Main Reasoner (Call A) reasons inside a single open `<think>` block and pauses mid-CoT
   at a randomized token budget (without closing `</think>`).
2. Draft Updater (Call B, thinking disabled) acts as a strict scribe on intermediate pauses,
   updating `response.txt` using only what Call A has established so far.
3. Each update overwrites `response.txt` on disk and is spliced into Call A's `<think>` stream
   with a `<file_sync>` confirmation before Call A resumes.
4. Once Call A finishes thinking (or hits `max_steps`), Call B runs a final polish pass to
   resolve any remaining `[TBD]` sections, and the trace closes with `</think>\\n<done/>`.

Example:
    python scripts/generate_interleaved.py \\
        --model Qwen/Qwen3.8-27B \\
        --deepmath-n 5 --tulu-n 5 \\
        --seed 123 \\
        --out-dir outputs/pilot
"""

from __future__ import annotations

import argparse
import difflib
import json
import random
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from openai import OpenAI
from transformers import AutoTokenizer

from prompts import (
    REASONER_SYSTEM_PROMPT,
    build_chat_prompt,
    build_final_updater_prompt,
    build_intermediate_updater_prompt,
)
from trace_utils import (
    DraftRecord,
    TraceResult,
    check_math_match_verify,
    clean_draft_output,
    draft_is_incomplete,
    has_meta_confusion,
    has_scratchpad_leak,
    is_substantive_revision,
    load_pilot_samples,
    render_markdown_report,
    snap_to_boundary,
    sync_response_file,
)


@dataclass
class RolloutConfig:
    """All experimental settings for a trace generation run (saved to `out_dir/config.json`)."""

    base_url: str = "http://127.0.0.1:8000/v1"
    api_key: str = "EMPTY"
    model: str = "Qwen/Qwen3.8-27B"
    deepmath_n: int = 5
    tulu_n: int = 5
    max_steps: int = 5
    first_pause_min: int = 130
    first_pause_max: int = 240
    later_pause_min: int = 250
    later_pause_max: int = 500
    final_think_budget: int = 2048
    reasoner_temp: float = 0.6
    updater_temp: float = 0.2
    seed: int = 123
    out_dir: str = "outputs/pilot_v4"
    only_sample_ids: list[str] = field(default_factory=list)


@dataclass
class RolloutState:
    """Mutable trajectory state updated across steps of a single sample rollout."""

    base_prompt: str
    assistant_trace: str = "<think>\n"
    current_draft: str = ""
    draft_version: int = 0
    new_thoughts: str = ""
    all_thoughts: list[str] = field(default_factory=list)
    drafts: list[DraftRecord] = field(default_factory=list)
    pause_budgets: list[int] = field(default_factory=list)
    segments: list[dict[str, Any]] = field(default_factory=list)
    initial_cot_tokens: int = 0
    total_cot_tokens: int = 0
    num_no_change: int = 0
    finished_thinking: bool = False
    hit_max_steps: bool = False
    just_synced: bool = False
    just_synced_incomplete: bool = False
    started_at: float = field(default_factory=time.time)


def parse_args() -> RolloutConfig:
    """Parse CLI arguments into a reproducible `RolloutConfig`."""
    parser = argparse.ArgumentParser(description="Run Stage-1 interleaved rollout generation.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--deepmath-n", type=int, default=5)
    parser.add_argument("--tulu-n", type=int, default=5)
    parser.add_argument("--max-steps", type=int, default=5)
    parser.add_argument("--first-pause-min", type=int, default=130)
    parser.add_argument("--first-pause-max", type=int, default=240)
    parser.add_argument("--later-pause-min", type=int, default=250)
    parser.add_argument("--later-pause-max", type=int, default=500)
    parser.add_argument("--final-think-budget", type=int, default=2048)
    parser.add_argument("--reasoner-temp", type=float, default=0.6)
    parser.add_argument("--updater-temp", type=float, default=0.2)
    parser.add_argument("--seed", type=int, default=123)
    parser.add_argument("--out-dir", default="outputs/pilot_v4")
    parser.add_argument(
        "--only-sample-ids",
        nargs="*",
        default=[],
        help="Optional subset of sample IDs (e.g. deepmath_00008) to run from the sampled pool.",
    )
    ns = parser.parse_args()
    return RolloutConfig(**vars(ns))


def get_stop_reason(choice: Any) -> str | None:
    """Extract vLLM's matched stop string from an OpenAI completion choice."""
    reason = getattr(choice, "stop_reason", None)
    if reason is None and hasattr(choice, "model_extra") and choice.model_extra:
        reason = choice.model_extra.get("stop_reason")
    return reason


def get_post_sync_tag_ban_ids(tokenizer: AutoTokenizer, close_think_id: int | None) -> list[int]:
    """Find first-token IDs of stray XML/closing tags to suppress on token 0 right after `<file_sync>`."""
    candidates = [
        "<", "</", " <", " </", "\n", "\n<", "\n</",
        "<draft>", "</draft>", "<file_sync>", "</file_sync>", "<done/>", "</done>",
    ]
    ban = {ids[0] for s in candidates if (ids := tokenizer.encode(s, add_special_tokens=False))}
    if close_think_id is not None:
        ban.discard(close_think_id)
    return sorted(ban)


def init_rollout_state(tokenizer: AutoTokenizer, question: str) -> RolloutState:
    """Render the Reasoner chat prefix up to `<think>\\n` and initialize empty rollout state."""
    full_prefix = build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": REASONER_SYSTEM_PROMPT},
            {"role": "user", "content": question},
        ],
        enable_thinking=True,
    )
    think_open = "<think>\n"
    if not full_prefix.endswith(think_open):
        raise ValueError(f"Unexpected chat template suffix: {full_prefix[-80:]!r}")
    return RolloutState(base_prompt=full_prefix[: -len(think_open)])


def sample_pause_budget(rng: random.Random, step: int, cfg: RolloutConfig) -> int:
    """Choose a randomized short initial budget, medium intermediate budget, or full final budget."""
    if step == 1:
        return rng.randint(cfg.first_pause_min, cfg.first_pause_max)
    if step < cfg.max_steps:
        return rng.randint(cfg.later_pause_min, cfg.later_pause_max)
    return cfg.final_think_budget


def generate_think_chunk(
    client: OpenAI,
    cfg: RolloutConfig,
    state: RolloutState,
    budget: int,
    close_think_id: int | None,
    post_sync_tag_ban_ids: list[int],
) -> tuple[str, str | None, str | None]:
    """Call A: generate the next `<think>` chunk from the paused trajectory.

    Right after `<file_sync>`, we suppress stray XML tag starts on token 0 (and `</think>`
    only if the synced draft still has `[TBD]`) to prevent closing-tag repetition loops.
    """
    prompt = state.base_prompt + state.assistant_trace
    first_token_text = ""
    remaining = budget

    if state.just_synced and budget > 1:
        ban = list(post_sync_tag_ban_ids)
        if state.just_synced_incomplete and close_think_id is not None:
            ban.append(close_think_id)
        if ban:
            r0 = client.completions.create(
                model=cfg.model,
                prompt=prompt,
                max_tokens=1,
                temperature=cfg.reasoner_temp,
                top_p=0.95,
                stop=["</think>", "<draft>", "<|im_end|>"],
                logit_bias={str(tid): -100 for tid in ban},
            )
            c0 = r0.choices[0]
            first_token_text = c0.text or ""
            if c0.finish_reason != "length":
                return first_token_text, c0.finish_reason, get_stop_reason(c0)
            remaining = max(1, budget - 1)

    r1 = client.completions.create(
        model=cfg.model,
        prompt=prompt + first_token_text,
        max_tokens=remaining,
        temperature=cfg.reasoner_temp,
        top_p=0.95,
        stop=["</think>", "<draft>", "<|im_end|>"],
    )
    c1 = r1.choices[0]
    return first_token_text + (c1.text or ""), c1.finish_reason, get_stop_reason(c1)


def append_thought_chunk(
    state: RolloutState,
    tokenizer: AutoTokenizer,
    step: int,
    budget: int,
    raw_chunk: str,
    finish_reason: str | None,
    stop_reason: str | None,
) -> None:
    """Cleanly trim a truncated `<think>` chunk and append it to rollout state."""
    chunk = snap_to_boundary(raw_chunk) if finish_reason == "length" else raw_chunk.rstrip()
    chunk_toks = len(tokenizer.encode(chunk, add_special_tokens=False)) if chunk else 0

    if step == 1:
        state.initial_cot_tokens = chunk_toks
    state.total_cot_tokens += chunk_toks

    if chunk:
        state.assistant_trace += chunk
        state.new_thoughts += ("\n" if state.new_thoughts else "") + chunk
        state.all_thoughts.append(chunk)
        state.segments.append(
            {
                "type": "think",
                "step": step,
                "budget": budget,
                "tokens": chunk_toks,
                "stop_reason": stop_reason,
                "finish_reason": finish_reason,
                "text": chunk,
            }
        )


def generate_intermediate_draft(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    question: str,
    state: RolloutState,
    step: int,
) -> str:
    """Call B (scribe mode): update `response.txt` strictly from reasoning established so far."""
    prompt = build_intermediate_updater_prompt(
        tokenizer=tokenizer,
        question=question,
        current_draft=state.current_draft,
        new_thoughts=state.new_thoughts,
        draft_version=state.draft_version,
        step=step,
    )
    resp = client.completions.create(
        model=cfg.model,
        prompt=prompt,
        max_tokens=1200,
        temperature=cfg.updater_temp,
        top_p=0.95,
        stop=["<|im_end|>", "</draft>", "<file_sync>"],
    )
    return clean_draft_output(resp.choices[0].text or "")


def generate_final_draft(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: RolloutConfig,
    question: str,
    state: RolloutState,
) -> str:
    """Call B (final mode): produce final polished `response.txt`; forbids `NO_CHANGE` if `[TBD]` remains."""
    has_complete_draft = bool(state.current_draft.strip()) and not draft_is_incomplete(state.current_draft)
    # Skip final updater completely if draft is already complete and no new reasoning followed it.
    if has_complete_draft and not state.new_thoughts.strip():
        return "NO_CHANGE"

    # Never permit NO_CHANGE when the draft is empty or still contains [TBD] placeholders.
    allow_no_change = has_complete_draft
    prompt = build_final_updater_prompt(
        tokenizer=tokenizer,
        question=question,
        current_draft=state.current_draft,
        all_thoughts="\n\n".join(state.all_thoughts),
        allow_no_change=allow_no_change,
    )
    resp = client.completions.create(
        model=cfg.model,
        prompt=prompt,
        max_tokens=2048,
        temperature=cfg.updater_temp,
        top_p=0.95,
        stop=["<|im_end|>", "</draft>", "<file_sync>", "<done/>"],
    )
    return clean_draft_output(resp.choices[0].text or "")


def should_apply_draft(candidate: str, current_draft: str) -> bool:
    """Check whether a candidate draft is non-empty, not `NO_CHANGE`, and distinct from current."""
    if not candidate or candidate.upper() == "NO_CHANGE":
        return False
    return candidate.strip() != current_draft.strip()


def apply_and_sync_draft(
    state: RolloutState,
    sample_dir: Path,
    content: str,
    step: int,
    trigger: str,
    close_trace: bool = False,
) -> None:
    """Write `content` to `response.txt`, splice `<draft>` + `<file_sync>` into the trace, and log metrics."""
    sim = difflib.SequenceMatcher(None, state.current_draft, content).ratio() if state.current_draft else 0.0
    revised = is_substantive_revision(state.current_draft, content)
    leak = has_scratchpad_leak(content)

    state.draft_version += 1
    words, sync_tag = sync_response_file(sample_dir, state.draft_version, content)

    suffix = "\n</think>\n<done/>" if close_trace else "\n"
    state.assistant_trace += f"\n<draft>\n{content}\n</draft>\n{sync_tag}{suffix}"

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
            "text": content,
        }
    )
    state.current_draft = content
    state.new_thoughts = ""
    state.just_synced = True
    state.just_synced_incomplete = draft_is_incomplete(content)


def build_trace_result(sample: dict[str, Any], state: RolloutState) -> TraceResult:
    """Package rollout state and automated diagnostics (including `math_verify`) into a `TraceResult`."""
    all_thoughts_text = "\n\n".join(state.all_thoughts)
    answer_match: bool | None = None
    if sample["source"] == "deepmath" and sample["metadata"].get("final_answer"):
        answer_match = check_math_match_verify(state.current_draft, sample["metadata"]["final_answer"])

    return TraceResult(
        sample_id=sample["sample_id"],
        source=sample["source"],
        question=sample["question"],
        metadata=sample["metadata"],
        system_prompt=REASONER_SYSTEM_PROMPT,
        assistant_trace=state.assistant_trace,
        final_response=state.current_draft,
        drafts=state.drafts,
        pause_budgets=state.pause_budgets,
        initial_cot_tokens=state.initial_cot_tokens,
        total_cot_tokens=state.total_cot_tokens,
        total_steps=len(state.pause_budgets),
        num_drafts=len(state.drafts),
        num_no_change=state.num_no_change,
        hit_max_steps=state.hit_max_steps,
        has_non_trivial_revision=any(d.is_revision for d in state.drafts),
        clean_drafts=not any(d.has_scratchpad_leak for d in state.drafts),
        has_meta_confusion=has_meta_confusion(all_thoughts_text),
        final_has_tbd=draft_is_incomplete(state.current_draft),
        answer_match=answer_match,
        elapsed_sec=round(time.time() - state.started_at, 2),
        segments=state.segments,
    )


def main() -> None:
    """Run Stage-1 interleaved rollout generation across DeepMath and Tulu-IF prompts."""
    # 1. Parse experimental settings and persist config.json for reproducibility.
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    files_root = out_dir / "files"
    files_root.mkdir(parents=True, exist_ok=True)
    (out_dir / "config.json").write_text(json.dumps(asdict(cfg), indent=2), encoding="utf-8")

    # 2. Load tokenizer (resolve `</think>` and post-sync tag ban IDs), vLLM client, and pilot prompts.
    print(f"Loading tokenizer for {cfg.model}...")
    tokenizer = AutoTokenizer.from_pretrained(cfg.model)
    close_think_ids = tokenizer.encode("</think>", add_special_tokens=False)
    close_think_id = close_think_ids[0] if len(close_think_ids) == 1 else None
    post_sync_tag_ban_ids = get_post_sync_tag_ban_ids(tokenizer, close_think_id)
    print(f"</think> token id: {close_think_id} | post-sync tag ban ids: {post_sync_tag_ban_ids}")

    client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key)

    print(f"Sampling {cfg.deepmath_n} DeepMath + {cfg.tulu_n} Tulu-IF prompts (seed={cfg.seed})...")
    samples = load_pilot_samples(cfg.deepmath_n, cfg.tulu_n, cfg.seed)
    if cfg.only_sample_ids:
        wanted = set(cfg.only_sample_ids)
        samples = [s for s in samples if s["sample_id"] in wanted]
    print(f"Running {len(samples)} prompts.")

    # 3. Generate interleaved traces one prompt at a time, syncing `response.txt` on every draft.
    rng = random.Random(cfg.seed + 1)
    results: list[TraceResult] = []
    jsonl_path = out_dir / "traces.jsonl"
    md_path = out_dir / "traces.md"

    with jsonl_path.open("w", encoding="utf-8") as fout:
        for i, sample in enumerate(samples, 1):
            sample_id = sample["sample_id"]
            sample_dir = files_root / sample_id
            print(f"\n[{i}/{len(samples)}] Running {sample_id} ({sample['source']})...", flush=True)

            state = init_rollout_state(tokenizer, sample["question"])

            # --- Interleaved think -> pause -> scribe-draft -> file_sync loop ---
            for step in range(1, cfg.max_steps + 1):
                budget = sample_pause_budget(rng, step, cfg)
                state.pause_budgets.append(budget)

                # Call A: continue reasoning inside the open `<think>` block.
                raw_chunk, finish_reason, stop_reason = generate_think_chunk(
                    client, cfg, state, budget, close_think_id, post_sync_tag_ban_ids
                )
                state.just_synced = False
                state.just_synced_incomplete = False
                append_thought_chunk(state, tokenizer, step, budget, raw_chunk, finish_reason, stop_reason)

                # Stop reasoning if Call A closed `</think>` / emitted EOS, or hit the step cap.
                stopped_thinking = stop_reason in ("</think>", "<|im_end|>") or (
                    finish_reason == "stop" and stop_reason != "<draft>"
                )
                if stopped_thinking:
                    state.finished_thinking = True
                    break
                if step == cfg.max_steps:
                    state.hit_max_steps = True
                    break

                # Call B (scribe mode): update `response.txt` strictly from reasoning so far.
                trigger = "voluntary_draft" if stop_reason == "<draft>" else "pause"
                candidate = generate_intermediate_draft(client, tokenizer, cfg, sample["question"], state, step)
                if should_apply_draft(candidate, state.current_draft):
                    apply_and_sync_draft(state, sample_dir, candidate, step, trigger=trigger)
                else:
                    state.num_no_change += 1
                    if not state.assistant_trace.endswith("\n"):
                        state.assistant_trace += "\n"

            # --- Final polish pass: resolve any remaining [TBD] and close `</think><done/>` ---
            final_draft = generate_final_draft(client, tokenizer, cfg, sample["question"], state)
            if should_apply_draft(final_draft, state.current_draft):
                final_trigger = "final" if state.finished_thinking else "forced_final"
                apply_and_sync_draft(
                    state, sample_dir, final_draft, step=len(state.pause_budgets), trigger=final_trigger, close_trace=True
                )
            else:
                state.assistant_trace += "\n</think>\n<done/>"

            # --- Score, save JSONL record, and refresh Markdown viewer ---
            res = build_trace_result(sample, state)
            results.append(res)
            fout.write(json.dumps(asdict(res), ensure_ascii=False) + "\n")
            fout.flush()
            md_path.write_text(render_markdown_report(results, cfg.model), encoding="utf-8")

            word_traj = "->".join(f"{d.word_count}w" for d in res.drafts)
            print(
                f"  done in {res.elapsed_sec}s | cot={res.initial_cot_tokens}/{res.total_cot_tokens}tok | "
                f"steps={res.total_steps} | drafts={res.num_drafts} ({word_traj}) | "
                f"rev={res.has_non_trivial_revision} | clean={res.clean_drafts} | "
                f"meta_conf={res.has_meta_confusion} | final_tbd={res.final_has_tbd} | math={res.answer_match}",
                flush=True,
            )

    print(f"\nSaved config to {out_dir / 'config.json'}")
    print(f"Saved JSONL to {jsonl_path}")
    print(f"Saved Markdown viewer to {md_path}")


if __name__ == "__main__":
    main()
