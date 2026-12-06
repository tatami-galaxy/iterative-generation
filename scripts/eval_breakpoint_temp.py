#!/usr/bin/env python3
"""Evaluate Call B1 (Breakpoint Selector) at T=0 vs. Qwen3.8-27B default sampling.

High-level workflow (see `main()`):
1. Collect a frozen set of real Call-B1 inputs by running the exact Stage-1 rollout loop
   from `scripts/generate_interleaved.py` on sampled DeepMath prompts and logging every
   non-trivial Call-B1 decision (`len(candidates) >= 2` or `allow_end`).
2. Replay every frozen Call-B1 prompt under three decoding regimes:
   - `greedy`: `temperature=0.0` (exact current `generate_interleaved.py` setting)
   - `non_thinking_default`: Qwen3.8-27B official non-thinking defaults
     (`temperature=0.7, top_p=0.80, top_k=20, presence_penalty=1.5`), K draws/prompt
   - `thinking_default`: Qwen3.8-27B `generation_config.json` defaults
     (`temperature=1.0, top_p=0.95, top_k=20`), K draws/prompt
3. Compute parse/fallback rates, agreement rates, candidate/token shifts, and choice-token
   probabilities (via greedy logprobs).
4. Run a position-debiased blind A/B judge (thinking-enabled Qwen3.8-27B at official
   thinking defaults) on every unique disagreement pair `(greedy_pick, sampled_pick)` in
   both `(A, B)` and `(B, A)` orders, and write `summary.json` + `report.md`.

Example:
    uv run python -m scripts.eval_breakpoint_temp \
        --base-url http://127.0.0.1:8019/v1 \
        --model Qwen/Qwen3.8-27B \
        --num-problems 80 \
        --workers 32 \
        --out-dir outputs/eval_b1_temp
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import re
import time
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer

from .generate_interleaved import (
    RolloutConfig,
    RolloutState,
    append_thought_chunk,
    apply_and_sync_draft,
    generate_intermediate_draft,
    generate_think_chunk,
    get_post_sync_tag_ban_ids,
    get_step_budgets,
    init_rollout_state,
    should_apply_draft,
)
from .prompts import build_breakpoint_selector_prompt, build_chat_prompt
from .trace_utils import (
    build_cut_candidates,
    load_pilot_samples,
    snap_to_boundary,
    trim_trailing_fragment,
)


# Decoding regimes compared on every frozen Call-B1 prompt.
REGIMES: dict[str, dict[str, Any]] = {
    "greedy": {
        "temperature": 0.0,
        "num_draws": 1,
    },
    "non_thinking_default": {
        # Qwen/Qwen3.8-27B model card: Instruct / non-thinking mode recommended defaults.
        "temperature": 0.7,
        "top_p": 0.80,
        "top_k": 20,
        "presence_penalty": 1.5,
        "num_draws": 3,
    },
    "gen_config_default": {
        # Qwen/Qwen3.8-27B generation_config.json defaults.
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "num_draws": 3,
    },
}

# Thinking-enabled blind A/B judge prompt mirroring BREAKPOINT_SELECTOR_SYSTEM's exact rules.
AB_JUDGE_SYSTEM = """\
You are evaluating two candidate pause points (`Option A` vs `Option B`) for pausing an assistant's chain-of-thought so a partial draft of `response.txt` can be updated.

Criteria (same rules given to the breakpoint selector):
1. Prefer a cut point immediately AFTER a coherent reasoning milestone completes (setting up variables/equations, finishing an algebraic simplification or case, deriving an intermediate result, or completing a check).
2. Avoid cutting in the middle of a multi-line calculation, an unfinished case, or an unresolved sentence/derivation.
3. If the reasoning begins rehearsing or formatting a final answer (e.g., "Let's craft final:", "Final answer:", "Let's write up the solution"), strongly prefer cutting RIGHT BEFORE that rehearsal starts.
4. If one option is `END`, only prefer `END` when the reasoning cleanly concludes without needing an intermediate pause first and without redundant final-answer rehearsal.
5. If both options are equally good (or both are equally flawed) clean boundaries, choose `TIE`.

Keep your `<think>` brief (under ~300 words). After `</think>`, output ONLY a single JSON object:
{"winner": "A" | "B" | "TIE", "reason": "one concise sentence explaining why"}"""


@dataclass
class EvalB1Config:
    """Reproducible settings for the Call-B1 temperature evaluation."""

    base_url: str = "http://127.0.0.1:8019/v1"
    api_key: str = "EMPTY"
    model: str = "Qwen/Qwen3.8-27B"
    num_problems: int = 80
    diff_min: float = 3.5
    diff_max: float = 5.5
    seed: int = 999
    workers: int = 32
    judge_think_budget: int = 1024
    out_dir: str = "outputs/eval_b1_temp"
    reuse_inputs: bool = False


def parse_args() -> EvalB1Config:
    """Parse CLI arguments into an `EvalB1Config`."""
    parser = argparse.ArgumentParser(description="Compare Call B1 at T=0 vs Qwen3.8-27B default sampling.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8019/v1")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--num-problems", type=int, default=80)
    parser.add_argument("--diff-min", type=float, default=3.5)
    parser.add_argument("--diff-max", type=float, default=5.5)
    parser.add_argument("--seed", type=int, default=999)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--judge-think-budget", type=int, default=1024)
    parser.add_argument("--out-dir", default="outputs/eval_b1_temp")
    parser.add_argument("--reuse-inputs", action="store_true", help="Reuse existing b1_inputs.jsonl in out_dir.")
    return EvalB1Config(**vars(parser.parse_args()))


def parse_cut_label(raw_text: str, valid_labels: set[str], allow_end: bool) -> tuple[str | None, str]:
    """Parse `(valid_label_or_None, extracted_token)` from raw Call-B1 output."""
    match = re.search(r"\b(CUT_\d+|END)\b", raw_text.strip())
    picked = match.group(1) if match else ""
    if picked == "END" and allow_end:
        return "END", picked
    if picked in valid_labels:
        return picked, picked
    return None, picked


def collect_b1_inputs_for_sample(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    rollout_cfg: RolloutConfig,
    sample: dict[str, Any],
    close_think_id: int | None,
    post_sync_tag_ban_ids: list[int],
) -> list[dict[str, Any]]:
    """Run one Stage-1 rollout and record every non-trivial Call-B1 prompt encountered."""
    state: RolloutState = init_rollout_state(tokenizer, sample["question"])
    recorded: list[dict[str, Any]] = []

    def run_and_log_b1(
        raw_text: str,
        win_min: int,
        win_max: int,
        allow_end: bool,
        step: int,
        trigger_case: str,
    ) -> tuple[str, str, bool]:
        marked_text, candidates = build_cut_candidates(raw_text, tokenizer, win_min, win_max)
        if not candidates:
            if allow_end:
                return trim_trailing_fragment(raw_text), "END", True
            return snap_to_boundary(raw_text), "fallback_snap", False

        # Skip single-option cases because Call B1 is never invoked there in production.
        if len(candidates) == 1 and not allow_end:
            label, pos, _ = candidates[0]
            return raw_text[:pos].rstrip(), label, False

        cand_labels = [c[0] for c in candidates]
        cand_map = {label: pos for label, pos, _ in candidates}
        prompt = build_breakpoint_selector_prompt(
            tokenizer=tokenizer,
            current_draft=state.current_draft,
            marked_reasoning=marked_text,
            candidate_labels=cand_labels,
            allow_end=allow_end,
            step=step,
        )
        recorded.append(
            {
                "input_id": f"{sample['sample_id']}_step{step}_idx{len(recorded)}",
                "sample_id": sample["sample_id"],
                "difficulty": sample["metadata"]["difficulty"],
                "step": step,
                "trigger_case": trigger_case,
                "allow_end": allow_end,
                "current_draft": state.current_draft,
                "marked_reasoning": marked_text,
                "candidates": [{"label": lb, "char_end": pos, "tokens": tok} for lb, pos, tok in candidates],
                "prompt": prompt,
            }
        )

        # Advance the rollout using the exact production T=0 selector so later steps stay in-distribution.
        resp = client.completions.create(
            model=rollout_cfg.model,
            prompt=prompt,
            max_tokens=16,
            temperature=0.0,
            stop=["<|im_end|>"],
        )
        raw_choice = (resp.choices[0].text or "").strip()
        picked, _ = parse_cut_label(raw_choice, set(cand_labels), allow_end)
        if picked == "END":
            return trim_trailing_fragment(raw_text), "END", True
        if picked is not None:
            return raw_text[: cand_map[picked]].rstrip(), picked, False
        fb_label, fb_pos, _ = candidates[len(candidates) // 2]
        return raw_text[:fb_pos].rstrip(), f"{fb_label}(fallback)", False

    for step in range(1, rollout_cfg.max_steps + 1):
        win_min, win_max, gen_budget = get_step_budgets(step, rollout_cfg)
        state.pause_budgets.append(gen_budget)

        raw_chunk, finish_reason, stop_reason = generate_think_chunk(
            client, rollout_cfg, state, gen_budget, close_think_id, post_sync_tag_ban_ids
        )
        state.just_synced = False
        state.just_synced_incomplete = False

        is_last_step = step == rollout_cfg.max_steps
        stopped_thinking = False
        hit_max = False

        # Mirror `resolve_think_step` from `generate_interleaved.py` verbatim.
        if stop_reason == "<draft>":
            kept = trim_trailing_fragment(raw_chunk)
            toks = len(tokenizer.encode(kept, add_special_tokens=False)) if kept else 0
            if not is_last_step and state.draft_version == 0 and toks > win_max:
                kept, cut_label, _ = run_and_log_b1(kept, win_min, win_max, False, step, "voluntary_draft_early")
            else:
                cut_label = "voluntary_draft"
                stopped_thinking = is_last_step
        elif stop_reason in ("</think>", "<|im_end|>") or finish_reason == "stop":
            trimmed = trim_trailing_fragment(raw_chunk)
            toks = len(tokenizer.encode(trimmed, add_special_tokens=False)) if trimmed else 0
            if is_last_step or toks <= win_max:
                kept, cut_label, stopped_thinking = trimmed, "natural_end", True
            else:
                kept, cut_label, stopped_thinking = run_and_log_b1(
                    trimmed, win_min, win_max, state.draft_version >= 1, step, "natural_stop_long"
                )
        elif is_last_step:
            kept, cut_label, hit_max = snap_to_boundary(raw_chunk), "max_budget_snap", True
        else:
            kept, cut_label, _ = run_and_log_b1(raw_chunk, win_min, win_max, False, step, "length_lookahead")

        append_thought_chunk(state, tokenizer, step, gen_budget, kept, finish_reason, stop_reason, cut_label)
        if stopped_thinking or hit_max:
            break

        draft_out = generate_intermediate_draft(client, tokenizer, rollout_cfg, sample["question"], state, step)
        if draft_out.truncated:
            if not state.assistant_trace.endswith("\n"):
                state.assistant_trace += "\n"
        elif should_apply_draft(draft_out, state.current_draft):
            apply_and_sync_draft(state, None, draft_out, step, trigger="pause", cut_label=cut_label)
        else:
            if not state.assistant_trace.endswith("\n"):
                state.assistant_trace += "\n"

    return recorded


def extract_choice_token_confidence(choice: Any) -> dict[str, Any]:
    """Extract top-1 probability and top-2 margin at the token that decides the cut label."""
    lp = getattr(choice, "logprobs", None)
    if lp is None or not getattr(lp, "tokens", None) or not getattr(lp, "top_logprobs", None):
        return {}

    # For `CUT_k`, the deciding token is the first digit after `CUT_`; for `END`, it is token 0.
    tokens: list[str] = list(lp.tokens)
    top_lps: list[dict[str, float] | None] = list(lp.top_logprobs)
    deciding_idx = 0
    for idx, tok in enumerate(tokens):
        if tok.strip().isdigit():
            deciding_idx = idx
            break

    dist = top_lps[deciding_idx] or {}
    sorted_items = sorted(dist.items(), key=lambda kv: kv[1], reverse=True)
    probs = [(tok, math.exp(val)) for tok, val in sorted_items]
    top1_prob = probs[0][1] if probs else 0.0
    top2_prob = probs[1][1] if len(probs) >= 2 else 0.0
    return {
        "deciding_token": tokens[deciding_idx],
        "top1_prob": round(top1_prob, 4),
        "top2_prob": round(top2_prob, 4),
        "margin": round(top1_prob - top2_prob, 4),
        "top3": [(t, round(p, 4)) for t, p in probs[:3]],
    }


def evaluate_one_b1_input(
    client: OpenAI,
    model: str,
    item: dict[str, Any],
    base_seed: int,
) -> dict[str, Any]:
    """Run all decoding regimes on one frozen Call-B1 prompt."""
    valid_labels = {c["label"] for c in item["candidates"]}
    allow_end = bool(item["allow_end"])
    out: dict[str, Any] = {
        "input_id": item["input_id"],
        "sample_id": item["sample_id"],
        "step": item["step"],
        "trigger_case": item["trigger_case"],
        "allow_end": allow_end,
        "num_candidates": len(item["candidates"]),
        "regimes": {},
    }

    for regime_name, rcfg in REGIMES.items():
        draws: list[dict[str, Any]] = []
        for draw_idx in range(rcfg["num_draws"]):
            kwargs: dict[str, Any] = {
                "model": model,
                "prompt": item["prompt"],
                "max_tokens": 16,
                "temperature": rcfg["temperature"],
                "stop": ["<|im_end|>"],
                "seed": base_seed + draw_idx * 1009,
            }
            if "top_p" in rcfg:
                kwargs["top_p"] = rcfg["top_p"]
            if "presence_penalty" in rcfg:
                kwargs["presence_penalty"] = rcfg["presence_penalty"]
            if "top_k" in rcfg:
                kwargs["extra_body"] = {"top_k": rcfg["top_k"]}
            if regime_name == "greedy":
                kwargs["logprobs"] = 5

            resp = client.completions.create(**kwargs)
            choice = resp.choices[0]
            raw = (choice.text or "").strip()
            valid_pick, extracted = parse_cut_label(raw, valid_labels, allow_end)
            draw_rec: dict[str, Any] = {
                "raw": raw,
                "extracted": extracted,
                "pick": valid_pick,
                "valid": valid_pick is not None,
            }
            if regime_name == "greedy":
                draw_rec["confidence"] = extract_choice_token_confidence(choice)
            draws.append(draw_rec)
        out["regimes"][regime_name] = draws

    return out


def judge_ab_single_order(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    model: str,
    item: dict[str, Any],
    opt_a: str,
    opt_b: str,
    think_budget: int,
    seed: int,
) -> dict[str, Any]:
    """Run one thinking-enabled blind A/B judgment using Qwen3.8-27B's official thinking defaults."""
    draft_display = item["current_draft"].strip() or "(empty — no draft written yet)"
    user_msg = (
        f"## Current `response.txt` (before step {item['step']})\n{draft_display}\n\n"
        f"## Reasoning Excerpt with Candidate Markers\n{item['marked_reasoning']}\n\n"
        f"## Compare These Two Cut Points\n"
        f"- Option A: `{opt_a}`\n"
        f"- Option B: `{opt_b}`\n\n"
        "Which option is the cleaner pause point according to the rules? "
        "After `</think>`, output ONLY the JSON object."
    )
    prompt = build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": AB_JUDGE_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=True,
    )

    # Use Qwen3.8-27B official thinking defaults (`temperature=1.0, top_p=0.95, top_k=20`).
    r_think = client.completions.create(
        model=model,
        prompt=prompt,
        max_tokens=think_budget,
        temperature=1.0,
        top_p=0.95,
        extra_body={"top_k": 20},
        stop=["</think>", "<|im_end|>"],
        seed=seed,
    )
    c_think = r_think.choices[0]
    think_raw = c_think.text or ""
    think_capped = c_think.finish_reason == "length"
    think_text = snap_to_boundary(think_raw) if think_capped else think_raw.rstrip()

    r_json = client.completions.create(
        model=model,
        prompt=prompt + think_text + "\n</think>\n\n",
        max_tokens=200,
        temperature=1.0,
        top_p=0.95,
        extra_body={"top_k": 20},
        stop=["<|im_end|>"],
        seed=seed + 1,
    )
    raw_json = (r_json.choices[0].text or "").strip()

    winner = "PARSE_FAIL"
    reason = ""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_json)
    m = re.search(r"\{.*\}", cleaned, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            w = str(obj.get("winner", "")).strip().upper()
            if w in ("A", "B", "TIE"):
                winner = w
                reason = str(obj.get("reason", "")).strip()
        except json.JSONDecodeError:
            pass

    return {
        "winner": winner,
        "reason": reason,
        "think_capped": think_capped,
        "think": think_text,
        "raw_json": raw_json,
    }


def judge_disagreement_pair(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    model: str,
    item: dict[str, Any],
    greedy_pick: str,
    other_pick: str,
    think_budget: int,
    seed: int,
) -> dict[str, Any]:
    """Judge `(greedy_pick, other_pick)` in both A/B orders to eliminate position bias."""
    fwd = judge_ab_single_order(client, tokenizer, model, item, greedy_pick, other_pick, think_budget, seed)
    rev = judge_ab_single_order(client, tokenizer, model, item, other_pick, greedy_pick, think_budget, seed + 17)

    # Map each single-order judgment back to {"greedy", "other", "tie", "fail"}.
    def map_fwd(w: str) -> str:
        return {"A": "greedy", "B": "other", "TIE": "tie"}.get(w, "fail")

    def map_rev(w: str) -> str:
        return {"A": "other", "B": "greedy", "TIE": "tie"}.get(w, "fail")

    v1 = map_fwd(fwd["winner"])
    v2 = map_rev(rev["winner"])

    # Combine swapped orders: require agreement (or one win + one tie); opposite wins cancel to position_flip.
    if "fail" in (v1, v2):
        combined = "parse_fail"
    elif v1 == v2:
        combined = v1
    elif {v1, v2} == {"greedy", "tie"}:
        combined = "greedy_weak"
    elif {v1, v2} == {"other", "tie"}:
        combined = "other_weak"
    else:
        combined = "position_flip"

    return {
        "input_id": item["input_id"],
        "greedy_pick": greedy_pick,
        "other_pick": other_pick,
        "fwd_mapped": v1,
        "rev_mapped": v2,
        "combined": combined,
        "fwd": fwd,
        "rev": rev,
    }


def summarize_eval(
    inputs: list[dict[str, Any]],
    results: list[dict[str, Any]],
    judgments: dict[tuple[str, str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate format validity, agreement, shift, confidence, and blind A/B win rates."""
    input_map = {it["input_id"]: it for it in inputs}
    greedy_confs = [
        r["regimes"]["greedy"][0]["confidence"]
        for r in results
        if r["regimes"]["greedy"][0].get("confidence")
    ]
    top1_probs = sorted(c["top1_prob"] for c in greedy_confs)

    def pct(k: int, n: int) -> float:
        return round(100.0 * k / max(1, n), 2)

    regime_stats: dict[str, Any] = {}
    for regime_name in REGIMES:
        total_draws = 0
        valid_draws = 0
        exact_agree_draws = 0
        self_unanimous = 0
        maj_agree = 0
        idx_diffs: list[int] = []
        tok_diffs: list[int] = []
        ab_counts: Counter[str] = Counter()
        ab_strict_counts: Counter[str] = Counter()

        for r in results:
            it = input_map[r["input_id"]]
            cand_idx = {c["label"]: i for i, c in enumerate(it["candidates"])}
            cand_tok = {c["label"]: c["tokens"] for c in it["candidates"]}
            greedy_pick = r["regimes"]["greedy"][0]["pick"]
            draws = r["regimes"][regime_name]

            picks = [d["pick"] for d in draws]
            valid_picks = [p for p in picks if p is not None]
            total_draws += len(draws)
            valid_draws += len(valid_picks)

            if len(draws) > 1 and len(set(picks)) == 1:
                self_unanimous += 1
            if valid_picks:
                maj_pick = Counter(valid_picks).most_common(1)[0][0]
                if maj_pick == greedy_pick:
                    maj_agree += 1

            for p in picks:
                if p == greedy_pick and greedy_pick is not None:
                    exact_agree_draws += 1
                elif p is not None and greedy_pick is not None:
                    if p in cand_idx and greedy_pick in cand_idx:
                        idx_diffs.append(abs(cand_idx[p] - cand_idx[greedy_pick]))
                        tok_diffs.append(abs(cand_tok[p] - cand_tok[greedy_pick]))
                    j = judgments.get((r["input_id"], greedy_pick, p))
                    if j is not None:
                        c = j["combined"]
                        ab_counts[c] += 1
                        if c in ("greedy", "greedy_weak"):
                            ab_strict_counts["greedy_win"] += 1
                        elif c in ("other", "other_weak"):
                            ab_strict_counts["sampled_win"] += 1
                        elif c in ("tie", "position_flip"):
                            ab_strict_counts["tie_or_flip"] += 1
                        else:
                            ab_strict_counts["parse_fail"] += 1

        n_prompts = len(results)
        disagree_draws = valid_draws - exact_agree_draws
        regime_stats[regime_name] = {
            "total_draws": total_draws,
            "valid_draws": valid_draws,
            "fallback_rate_pct": pct(total_draws - valid_draws, total_draws),
            "exact_agree_with_greedy_pct": pct(exact_agree_draws, total_draws),
            "majority_agree_with_greedy_pct": pct(maj_agree, n_prompts),
            "self_unanimous_across_draws_pct": pct(self_unanimous, n_prompts) if REGIMES[regime_name]["num_draws"] > 1 else 100.0,
            "disagreement_draws": disagree_draws,
            "mean_idx_shift_on_disagree": round(sum(idx_diffs) / len(idx_diffs), 2) if idx_diffs else 0.0,
            "mean_tok_shift_on_disagree": round(sum(tok_diffs) / len(tok_diffs), 1) if tok_diffs else 0.0,
            "ab_judge_detail": dict(ab_counts),
            "ab_judge_summary": dict(ab_strict_counts),
        }

    return {
        "num_b1_inputs": len(inputs),
        "unique_problems": len({it["sample_id"] for it in inputs}),
        "step_dist": dict(sorted(Counter(it["step"] for it in inputs).items())),
        "trigger_case_dist": dict(Counter(it["trigger_case"] for it in inputs)),
        "greedy_choice_confidence": {
            "n": len(top1_probs),
            "mean_top1_prob": round(sum(top1_probs) / max(1, len(top1_probs)), 4),
            "p25_top1_prob": top1_probs[len(top1_probs) // 4] if top1_probs else 0.0,
            "p50_top1_prob": top1_probs[len(top1_probs) // 2] if top1_probs else 0.0,
            "frac_gt_0.90_pct": pct(sum(p > 0.90 for p in top1_probs), len(top1_probs)),
            "frac_gt_0.99_pct": pct(sum(p > 0.99 for p in top1_probs), len(top1_probs)),
        },
        "regimes": regime_stats,
        "unique_disagreement_pairs_judged": len(judgments),
    }


def render_report(
    cfg: EvalB1Config,
    summary: dict[str, Any],
    inputs: list[dict[str, Any]],
    judgments: dict[tuple[str, str, str], dict[str, Any]],
) -> str:
    """Render a readable Markdown report with aggregate tables and inspectable disagreements."""
    input_map = {it["input_id"]: it for it in inputs}
    conf = summary["greedy_choice_confidence"]
    lines = [
        f"# Call B1 (Breakpoint Selector) Temperature Evaluation (`{cfg.model}`)",
        "",
        f"- **Frozen Call-B1 prompts:** {summary['num_b1_inputs']} across {summary['unique_problems']} DeepMath problems (`diff` in `[{cfg.diff_min}, {cfg.diff_max}]`, `seed={cfg.seed}`)",
        f"- **Step distribution:** `{summary['step_dist']}` | **Trigger cases:** `{summary['trigger_case_dist']}`",
        f"- **Greedy top-1 choice-token confidence:** mean=`{conf['mean_top1_prob']}`, p50=`{conf['p50_top1_prob']}`, `>0.90`=`{conf['frac_gt_0.90_pct']}%`, `>0.99`=`{conf['frac_gt_0.99_pct']}%`",
        "",
        "## Regime Comparison",
        "",
        "| Regime | Draws | Fallback | Agree w/ Greedy | Maj-of-3 Agree | Self-Unanimous | Disagree Draws | Mean Shift (idx / tok) | Blind A/B (Greedy / Sampled / Tie+Flip) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |",
    ]
    for name, st in summary["regimes"].items():
        ab = st["ab_judge_summary"]
        ab_str = (
            "-"
            if name == "greedy"
            else f"{ab.get('greedy_win', 0)} / {ab.get('sampled_win', 0)} / {ab.get('tie_or_flip', 0)}"
        )
        lines.append(
            f"| `{name}` | {st['total_draws']} | {st['fallback_rate_pct']}% | "
            f"{st['exact_agree_with_greedy_pct']}% | {st['majority_agree_with_greedy_pct']}% | "
            f"{st['self_unanimous_across_draws_pct']}% | {st['disagreement_draws']} | "
            f"{st['mean_idx_shift_on_disagree']} / {st['mean_tok_shift_on_disagree']} | {ab_str} |"
        )

    lines.extend(["", f"## Disagreement Pairs ({len(judgments)} unique pairs)", ""])
    for (iid, g_pick, o_pick), j in sorted(judgments.items())[:40]:
        it = input_map[iid]
        lines.extend(
            [
                f"### `{iid}` *(step={it['step']}, greedy=`{g_pick}` vs sampled=`{o_pick}` → verdict=`{j['combined']}`)*",
                f"- **Forward `(A={g_pick}, B={o_pick})`:** `{j['fwd_mapped']}` — {j['fwd']['reason']}",
                f"- **Swapped `(A={o_pick}, B={g_pick})`:** `{j['rev_mapped']}` — {j['rev']['reason']}",
                "",
                "<details><summary>Marked Reasoning Excerpt</summary>",
                "",
                "```text",
                it["marked_reasoning"],
                "```",
                "</details>",
                "",
            ]
        )
    return "\n".join(lines)


def main() -> None:
    """Collect Call-B1 inputs, replay T=0 vs Qwen defaults, judge disagreements, and save report."""
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "config.json").write_text(json.dumps(asdict(cfg), indent=2), encoding="utf-8")

    print(f"Loading tokenizer for {cfg.model}...", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(cfg.model)
    close_think_ids = tokenizer.encode("</think>", add_special_tokens=False)
    close_think_id = close_think_ids[0] if len(close_think_ids) == 1 else None
    post_sync_tag_ban_ids = get_post_sync_tag_ban_ids(tokenizer, close_think_id)

    http_client = httpx.Client(
        limits=httpx.Limits(max_connections=max(128, cfg.workers * 2), max_keepalive_connections=max(64, cfg.workers)),
        timeout=600.0,
    )
    client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key, http_client=http_client, max_retries=3)

    # 1. Collect (or reuse) frozen real Call-B1 prompts from live Stage-1 rollouts.
    inputs_path = out_dir / "b1_inputs.jsonl"
    if cfg.reuse_inputs and inputs_path.is_file():
        b1_inputs = [json.loads(line) for line in inputs_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        print(f"Reused {len(b1_inputs)} frozen Call-B1 inputs from {inputs_path}", flush=True)
    else:
        t0 = time.time()
        samples = load_pilot_samples(cfg.num_problems, 0, cfg.seed, cfg.diff_min, cfg.diff_max)
        rollout_cfg = RolloutConfig(
            base_url=cfg.base_url,
            api_key=cfg.api_key,
            model=cfg.model,
            deepmath_n=cfg.num_problems,
            diff_min=cfg.diff_min,
            diff_max=cfg.diff_max,
            seed=cfg.seed,
            workers=cfg.workers,
            save_files=False,
        )
        print(f"Collecting real Call-B1 inputs from {len(samples)} DeepMath rollouts...", flush=True)
        b1_inputs: list[dict[str, Any]] = []
        done = 0
        with ThreadPoolExecutor(max_workers=cfg.workers) as pool:
            futs = {
                pool.submit(
                    collect_b1_inputs_for_sample,
                    client,
                    tokenizer,
                    rollout_cfg,
                    s,
                    close_think_id,
                    post_sync_tag_ban_ids,
                ): s["sample_id"]
                for s in samples
            }
            for fut in as_completed(futs):
                done += 1
                try:
                    recs = fut.result()
                    b1_inputs.extend(recs)
                except Exception as exc:
                    print(f"  [WARN] rollout {futs[fut]} failed: {type(exc).__name__}: {exc}", flush=True)
                if done % 20 == 0 or done == len(samples):
                    print(f"  rollouts {done}/{len(samples)} -> {len(b1_inputs)} Call-B1 inputs ({time.time() - t0:.1f}s)", flush=True)

        b1_inputs.sort(key=lambda x: x["input_id"])
        with inputs_path.open("w", encoding="utf-8") as fout:
            for it in b1_inputs:
                fout.write(json.dumps(it, ensure_ascii=False) + "\n")
        print(f"Saved {len(b1_inputs)} Call-B1 inputs to {inputs_path}", flush=True)

    # 2. Replay all frozen Call-B1 inputs across greedy vs Qwen default regimes.
    t1 = time.time()
    print(f"Evaluating {len(b1_inputs)} Call-B1 prompts across {list(REGIMES)}...", flush=True)
    eval_results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=cfg.workers) as pool:
        futs = [
            pool.submit(evaluate_one_b1_input, client, cfg.model, it, cfg.seed + idx * 31)
            for idx, it in enumerate(b1_inputs)
        ]
        for fut in as_completed(futs):
            eval_results.append(fut.result())
    eval_results.sort(key=lambda x: x["input_id"])
    with (out_dir / "b1_eval_results.jsonl").open("w", encoding="utf-8") as fout:
        for r in eval_results:
            fout.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"Finished Call-B1 replay in {time.time() - t1:.1f}s", flush=True)

    # 3. Collect unique disagreement pairs `(input_id, greedy_pick, sampled_pick)` and run blind A/B judge.
    input_map = {it["input_id"]: it for it in b1_inputs}
    unique_pairs: set[tuple[str, str, str]] = set()
    for r in eval_results:
        g_pick = r["regimes"]["greedy"][0]["pick"]
        if g_pick is None:
            continue
        for regime_name in REGIMES:
            if regime_name == "greedy":
                continue
            for d in r["regimes"][regime_name]:
                if d["pick"] is not None and d["pick"] != g_pick:
                    unique_pairs.add((r["input_id"], g_pick, d["pick"]))

    t2 = time.time()
    sorted_pairs = sorted(unique_pairs)
    print(f"Running position-debiased blind A/B judge on {len(sorted_pairs)} unique disagreement pairs...", flush=True)
    judgments: dict[tuple[str, str, str], dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=cfg.workers) as pool:
        futs = {
            pool.submit(
                judge_disagreement_pair,
                client,
                tokenizer,
                cfg.model,
                input_map[iid],
                g_pick,
                o_pick,
                cfg.judge_think_budget,
                cfg.seed + idx * 73,
            ): (iid, g_pick, o_pick)
            for idx, (iid, g_pick, o_pick) in enumerate(sorted_pairs)
        }
        done_j = 0
        for fut in as_completed(futs):
            key = futs[fut]
            judgments[key] = fut.result()
            done_j += 1
            if done_j % 25 == 0 or done_j == len(sorted_pairs):
                print(f"  judged {done_j}/{len(sorted_pairs)} pairs ({time.time() - t2:.1f}s)", flush=True)

    with (out_dir / "ab_judgments.jsonl").open("w", encoding="utf-8") as fout:
        for key in sorted_pairs:
            fout.write(json.dumps(judgments[key], ensure_ascii=False) + "\n")

    # 4. Summarize metrics and write human-readable Markdown report.
    summary = summarize_eval(b1_inputs, eval_results, judgments)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out_dir / "report.md").write_text(render_report(cfg, summary, b1_inputs, judgments), encoding="utf-8")

    http_client.close()
    print("\n=== CALL-B1 TEMPERATURE EVAL SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved report to {out_dir / 'report.md'}")


if __name__ == "__main__":
    main()
