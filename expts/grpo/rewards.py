"""Pure-outcome math reward and step-level drafting-collapse diagnostics for Stage-1 GRPO."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from utils.trace_utils import check_math_match_verify


def _median(vals: list[float | int]) -> float:
    """Return the exact median of a non-empty numeric list."""
    ordered = sorted(vals)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return float(ordered[mid])
    return 0.5 * (float(ordered[mid - 1]) + float(ordered[mid]))


def score_single_rollout(
    meta: dict[str, Any],
    ground_truth: str,
    reward_mode: str,
) -> tuple[float, bool, bool]:
    """Compute `(reward, math_on_draft, math_on_post)` under `draft_only` (A) or `draft_or_post` (B)."""
    drafts = meta["drafts"]
    final_draft = drafts[-1]["content"] if drafts else ""
    post_clean = meta["post_clean"]

    math_on_draft = check_math_match_verify(final_draft, ground_truth) if final_draft else False
    math_on_post = check_math_match_verify(post_clean, ground_truth) if post_clean else False

    if reward_mode == "draft_only":
        reward = 1.0 if math_on_draft else 0.0
    elif reward_mode == "draft_or_post":
        passed = math_on_draft if final_draft else math_on_post
        reward = 1.0 if passed else 0.0
    else:
        raise ValueError(f"Unknown reward_mode: {reward_mode!r}")

    return reward, math_on_draft, math_on_post


def make_outcome_reward_func(
    reward_mode: str,
    eval_dump_dir: Path | None = None,
    get_mode: Callable[[], str] | None = None,
    get_process_index: Callable[[], int] | None = None,
):
    """Build a TRL reward function computing pure outcome reward and logging collapse diagnostics.

    TRL averages values emitted via `log_metric(name, val)` across all processes weighted by count,
    so logging once per applicable rollout produces exact global means across multi-GPU batches.
    """

    def outcome_reward(
        completions: list[Any],
        ground_truth: list[str],
        rollout_meta: list[dict[str, Any]],
        sample_id: list[str] | None = None,
        question: list[str] | None = None,
        difficulty: list[float] | None = None,
        trainer_state: Any = None,
        log_metric: Callable[[str, float], None] | None = None,
        **kwargs: Any,
    ) -> list[float]:
        rewards: list[float] = []
        init_cots: list[int] = []
        init_fracs: list[float] = []
        gen_lens: list[int] = []
        eval_records: list[dict[str, Any]] = []

        for idx, (gt, meta) in enumerate(zip(ground_truth, rollout_meta, strict=True)):
            reward, math_draft, math_post = score_single_rollout(meta, gt, reward_mode)
            rewards.append(reward)

            num_drafts = int(meta["num_drafts"])
            has_draft = num_drafts >= 1
            is_multi = num_drafts >= 2
            init_cot = meta["init_cot_tokens"]
            total_cot = int(meta["total_cot_tokens"])
            gen_toks = int(meta["total_gen_tokens"])
            gen_lens.append(gen_toks)

            if log_metric is not None:
                # 1. Core collapse trackers (logged per rollout -> exact global mean across GPUs).
                log_metric("drafting/any_draft_rate", float(has_draft))
                log_metric("drafting/multi_draft_rate", float(is_multi))
                log_metric("drafting/single_draft_rate", float(num_drafts == 1))
                log_metric("drafting/zero_draft_rate", float(num_drafts == 0))
                log_metric("drafting/mean_num_drafts", float(num_drafts))

                if init_cot is not None:
                    frac = min(1.0, float(init_cot) / max(1, total_cot))
                    init_cots.append(int(init_cot))
                    init_fracs.append(frac)
                    log_metric("drafting/init_cot_tokens_mean", float(init_cot))
                    log_metric("drafting/init_cot_fraction_mean", frac)

                if is_multi:
                    log_metric("drafting/interm_tbd_rate", float(meta["any_interm_tbd"]))
                    log_metric("drafting/substantive_revision_rate", float(meta["has_substantive_revision"]))
                    n_revs = num_drafts - 1
                    log_metric("drafting/verbatim_copy_rate", float(meta["num_verbatim_copies"]) / n_revs)

                # 2. Outcome & protocol hygiene trackers.
                log_metric("outcome/math_pass_on_draft", float(math_draft))
                log_metric("outcome/math_pass_on_post", float(math_post))
                if meta["clean_done"]:
                    log_metric("outcome/math_pass_among_clean_done", reward)

                log_metric("hygiene/clean_done_rate", float(meta["clean_done"]))
                log_metric("hygiene/hit_budget_rate", float(meta["hit_budget"]))
                log_metric("hygiene/final_has_tbd_rate", float(meta["final_has_tbd"]))
                log_metric("hygiene/hallucinated_file_sync_rate", float(meta["hallucinated_file_sync"] > 0))
                log_metric("hygiene/scratchpad_leak_rate", float(meta["any_scratchpad_leak"]))

                # 3. Token length trackers.
                log_metric("length/total_gen_tokens_mean", float(gen_toks))
                log_metric("length/total_cot_tokens_mean", float(total_cot))

            if eval_dump_dir is not None and get_mode is not None and get_mode() == "eval":
                eval_records.append(
                    {
                        "sample_id": sample_id[idx] if sample_id is not None else f"eval_{idx}",
                        "difficulty": difficulty[idx] if difficulty is not None else None,
                        "ground_truth": gt,
                        "question": question[idx] if question is not None else "",
                        "reward_mode": reward_mode,
                        "reward": reward,
                        "math_on_draft": math_draft,
                        "math_on_post": math_post,
                        "opened_think": meta["opened_think"],
                        "closed_think": meta["closed_think"],
                        "clean_done": meta["clean_done"],
                        "post_think_text": meta["post_clean"],
                        "hit_budget": meta["hit_budget"],
                        "hallucinated_file_sync": meta["hallucinated_file_sync"],
                        "total_gen_tokens": gen_toks,
                        "init_cot_tokens": init_cot,
                        "total_cot_tokens": total_cot,
                        "num_drafts": num_drafts,
                        "draft_word_traj": meta["draft_word_traj"],
                        "any_interm_tbd": meta["any_interm_tbd"],
                        "final_has_tbd": meta["final_has_tbd"],
                        "any_scratchpad_leak": meta["any_scratchpad_leak"],
                        "has_meta_confusion": meta["has_meta_confusion"],
                        "drafts": meta["drafts"],
                        "assistant_trace": meta["trace_text"],
                    }
                )

        if log_metric is not None:
            if init_cots:
                log_metric("drafting/init_cot_tokens_p50", _median(init_cots))
                log_metric("drafting/init_cot_fraction_p50", _median(init_fracs))
            if gen_lens:
                log_metric("length/total_gen_tokens_p50", _median(gen_lens))

        # Persist eval rollouts per step/rank in `eval_traces.jsonl`-compatible schema for offline audits.
        if eval_records and eval_dump_dir is not None:
            step = getattr(trainer_state, "global_step", 0)
            rank = get_process_index() if get_process_index is not None else 0
            eval_dump_dir.mkdir(parents=True, exist_ok=True)
            out_path = eval_dump_dir / f"step_{step:05d}_rank{rank}.jsonl"
            with out_path.open("a", encoding="utf-8") as fout:
                for rec in eval_records:
                    fout.write(json.dumps(rec, ensure_ascii=False) + "\n")

        return rewards

    outcome_reward.__name__ = f"outcome_{reward_mode}"
    return outcome_reward
