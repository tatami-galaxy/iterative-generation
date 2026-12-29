"""Multi-turn Stage-1 `<draft>` -> `<file_sync>` rollout function for TRL `GRPOTrainer` + vLLM.

Executes the exact live Stage-1 drafting loop using token-ID concatenation (no re-tokenization
of model-generated chunks) so vLLM prefix caching works seamlessly and `<file_sync>` spans get
exact token-level `env_mask = 0` masking in the GRPO policy loss.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import math
import re
from typing import Any

from transformers import PreTrainedTokenizerBase
import torch
from vllm import SamplingParams

from expts.sft.data import render_generation_prompt
from utils.trace_utils import (
    draft_is_incomplete,
    find_draft_open,
    has_meta_confusion,
    has_scratchpad_leak,
    is_substantive_revision,
)


def _extract_token_logprobs(token_ids: list[int], raw_logprobs: list[dict[int, Any]] | None) -> list[float]:
    """Extract the sampled token's log-probability for each generated token from vLLM output."""
    if not raw_logprobs:
        return [0.0] * len(token_ids)
    out: list[float] = []
    for tid, lp_dict in zip(token_ids, raw_logprobs, strict=True):
        if tid in lp_dict:
            lp = lp_dict[tid].logprob
        else:
            # Fallback to rank-1 entry if token_id key differs.
            lp = next(iter(lp_dict.values())).logprob
        out.append(0.0 if (lp is None or math.isnan(lp)) else float(lp))
    return out


def _generate_chunk_batch(
    trainer: Any,
    prompt_token_ids_list: list[list[int]],
    max_tokens_list: list[int],
    stop: list[str] | None,
) -> list[dict[str, Any]]:
    """Run one batched vLLM generation step (supports both `colocate` and `server` modes)."""
    vg = trainer.vllm_generation
    top_k = trainer.top_k if (trainer.top_k is not None and trainer.top_k > 0) else -1
    min_p = trainer.min_p if trainer.min_p is not None else 0.0

    if vg.mode == "colocate":
        vllm_inputs = [{"prompt_token_ids": ids} for ids in prompt_token_ids_list]
        params = [
            SamplingParams(
                n=1,
                temperature=trainer.temperature,
                top_p=trainer.top_p,
                top_k=top_k,
                min_p=min_p,
                repetition_penalty=trainer.repetition_penalty,
                max_tokens=max_tok,
                stop=stop,
                include_stop_str_in_output=bool(stop),
                skip_special_tokens=False,
                logprobs=0,
            )
            for max_tok in max_tokens_list
        ]
        outputs = vg.llm.generate(vllm_inputs, sampling_params=params, use_tqdm=False)
        results: list[dict[str, Any]] = []
        for req_out in outputs:
            comp = req_out.outputs[0]
            tids = list(comp.token_ids)
            results.append(
                {
                    "token_ids": tids,
                    "logprobs": _extract_token_logprobs(tids, comp.logprobs),
                    "finish_reason": comp.finish_reason,
                    "stop_reason": getattr(comp, "stop_reason", None),
                }
            )
        return results

    if vg.mode == "server":
        client = vg.vllm_client
        url = f"{client.base_url}/v1/completions"

        def call_one(args: tuple[list[int], int]) -> dict[str, Any]:
            p_ids, max_tok = args
            payload: dict[str, Any] = {
                "model": client.model,
                "prompt": p_ids,
                "n": 1,
                "temperature": trainer.temperature,
                "top_p": trainer.top_p,
                "top_k": top_k,
                "min_p": min_p,
                "repetition_penalty": trainer.repetition_penalty,
                "max_tokens": max_tok,
                "logprobs": 0,
                "skip_special_tokens": False,
                "return_token_ids": True,
                "return_tokens_as_token_ids": True,
            }
            if stop:
                payload["stop"] = stop
                payload["include_stop_str_in_output"] = True
            choice = client._post(url, json=payload)["choices"][0]
            tids = list(choice["token_ids"])
            raw_lps = (choice.get("logprobs") or {}).get("token_logprobs")
            if raw_lps and len(raw_lps) == len(tids):
                lps = [0.0 if (x is None or math.isnan(x)) else float(x) for x in raw_lps]
            else:
                lps = [0.0] * len(tids)
            return {
                "token_ids": tids,
                "logprobs": lps,
                "finish_reason": choice.get("finish_reason"),
                "stop_reason": choice.get("stop_reason"),
            }

        workers = min(64, max(1, len(prompt_token_ids_list)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(call_one, zip(prompt_token_ids_list, max_tokens_list, strict=True)))

    raise ValueError(f"Unsupported vllm_mode for Stage-1 rollout: {vg.mode!r}")


def _finalize_rollout_meta(
    st: dict[str, Any],
    tokenizer: PreTrainedTokenizerBase,
) -> dict[str, Any]:
    """Compute per-rollout drafting, revision, and protocol hygiene metadata."""
    trace = st["trace_text"]
    drafts: list[dict[str, Any]] = st["drafts"]
    post_clean = re.sub(r"<\|im_end\|>|</s>|<\|endoftext\|>", "", st["post_think_text"]).strip()
    opened_think = trace.startswith("<think>")
    clean_done = opened_think and st["closed_think"] and post_clean == "<done/>"

    think_body = trace.partition("</think>")[0]
    think_only = re.sub(r"<draft>.*?</draft>", "", think_body, flags=re.S)
    think_only = re.sub(r"<file_sync>.*?</file_sync>", "", think_only, flags=re.S)
    think_only = think_only.removeprefix("<think>\n").removeprefix("<think>").strip()
    total_cot_tokens = len(tokenizer.encode(think_only, add_special_tokens=False)) if think_only else 0

    num_drafts = len(drafts)
    has_substantive_rev = False
    verbatim_copies = 0
    if num_drafts >= 2:
        for prev, curr in zip(drafts[:-1], drafts[1:], strict=True):
            if prev["content"].strip() == curr["content"].strip():
                verbatim_copies += 1
            if is_substantive_revision(prev["content"], curr["content"]):
                has_substantive_rev = True

    return {
        "drafts": drafts,
        "num_drafts": num_drafts,
        "draft_word_traj": [d["words"] for d in drafts],
        "post_clean": post_clean,
        "trace_text": trace,
        "opened_think": opened_think,
        "closed_think": st["closed_think"],
        "clean_done": clean_done,
        "hit_budget": st["hit_budget"],
        "hallucinated_file_sync": st["hallucinated_file_sync"],
        "any_interm_tbd": any(d["has_tbd"] for d in drafts[:-1]) if num_drafts >= 2 else False,
        "final_has_tbd": drafts[-1]["has_tbd"] if drafts else False,
        "any_scratchpad_leak": any(d["has_scratchpad_leak"] for d in drafts),
        "has_meta_confusion": has_meta_confusion(think_only),
        "has_substantive_revision": has_substantive_rev,
        "num_verbatim_copies": verbatim_copies,
        "init_cot_tokens": st["init_cot_tokens"],
        "total_cot_tokens": total_cot_tokens,
        "total_gen_tokens": st["model_gen_tokens"],
        "total_completion_tokens": len(st["completion_ids"]),
    }


def make_stage1_rollout_func(
    max_drafts: int = 8,
    mask_file_sync: bool = True,
):
    """Build a TRL `rollout_func(prompts, trainer)` running live Stage-1 `<file_sync>` rollouts."""

    def stage1_rollout_func(prompts: list[list[dict[str, str]]], trainer: Any) -> dict[str, Any]:
        if not trainer.use_vllm:
            raise ValueError("Stage-1 rollout_func requires `use_vllm=True`.")

        tokenizer: PreTrainedTokenizerBase = trainer.processing_class
        max_comp_len: int = trainer.max_completion_length
        vg = trainer.vllm_generation
        eos_id = tokenizer.eos_token_id if tokenizer.eos_token_id is not None else 0

        # 1. Render each chat prompt once into token IDs (add_special_tokens=False avoids double-BOS).
        states: list[dict[str, Any]] = []
        for msgs in prompts:
            rendered = render_generation_prompt(tokenizer, msgs)
            p_ids = tokenizer.encode(rendered, add_special_tokens=False)
            states.append(
                {
                    "prompt_ids": p_ids,
                    "completion_ids": [],
                    "logprobs": [],
                    "env_mask": [],
                    "trace_text": "",
                    "drafts": [],
                    "model_gen_tokens": 0,
                    "init_cot_tokens": None,
                    "hallucinated_file_sync": 0,
                    "closed_think": False,
                    "post_think_text": "",
                    "hit_budget": False,
                    "active_think": True,
                    "needs_post": False,
                }
            )

        # Wake colocated vLLM once across the entire multi-turn rollout, then sleep again in `finally`.
        if vg.mode == "colocate" and vg.enable_sleep_mode:
            if vg._llm_weights_sleeping:
                vg.sync_weights()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            vg.llm.wake_up(tags=["kv_cache"])

        try:
            # 2. Phase 1: Interleaved `<think>` + `<draft>...</draft>` -> `<file_sync>` loop.
            for _turn in range(1, max_drafts + 2):
                runnable: list[dict[str, Any]] = []
                batch_prompts: list[list[int]] = []
                batch_budgets: list[int] = []
                for st in states:
                    if not st["active_think"]:
                        continue
                    rem = max_comp_len - len(st["completion_ids"])
                    if rem <= 0:
                        st["hit_budget"] = True
                        st["active_think"] = False
                        continue
                    runnable.append(st)
                    batch_prompts.append(st["prompt_ids"] + st["completion_ids"])
                    batch_budgets.append(rem)

                if not runnable:
                    break

                chunks = _generate_chunk_batch(
                    trainer=trainer,
                    prompt_token_ids_list=batch_prompts,
                    max_tokens_list=batch_budgets,
                    stop=["</draft>", "</think>"],
                )

                for st, ch in zip(runnable, chunks, strict=True):
                    c_ids: list[int] = ch["token_ids"]
                    c_lps: list[float] = ch["logprobs"]
                    # Decode exact token IDs (vLLM's `comp.text` strips trailing `\n` from BPE token `>\n`).
                    chunk_decoded = tokenizer.decode(c_ids, skip_special_tokens=False)

                    st["completion_ids"].extend(c_ids)
                    st["logprobs"].extend(c_lps)
                    st["env_mask"].extend([1] * len(c_ids))
                    st["model_gen_tokens"] += len(c_ids)
                    st["trace_text"] += chunk_decoded

                    if "<file_sync>" in chunk_decoded or "</file_sync>" in chunk_decoded:
                        st["hallucinated_file_sync"] += 1

                    idx_draft_end = chunk_decoded.find("</draft>")
                    idx_think_end = chunk_decoded.find("</think>")

                    # Case 1: Model closed `</draft>` inside `<think>` -> overwrite response.txt & inject `<file_sync>`.
                    if idx_draft_end != -1 and (idx_think_end == -1 or idx_draft_end < idx_think_end):
                        # Only this generation can contain a new draft since the last sync.
                        open_idx = find_draft_open(chunk_decoded, idx_draft_end)
                        draft_content = (
                            chunk_decoded[open_idx + len("<draft>") : idx_draft_end].strip() if open_idx != -1 else ""
                        )

                        if st["init_cot_tokens"] is None:
                            first_d = st["trace_text"].find("<draft>")
                            if first_d != -1:
                                cot_prefix = (
                                    st["trace_text"][:first_d].removeprefix("<think>\n").removeprefix("<think>")
                                )
                                st["init_cot_tokens"] = len(
                                    tokenizer.encode(cot_prefix.strip(), add_special_tokens=False)
                                )

                        if draft_content and len(st["drafts"]) < max_drafts:
                            ver = len(st["drafts"]) + 1
                            words = len(draft_content.split())
                            sep = "" if st["trace_text"].endswith("\n") else "\n"
                            sync_text = f"{sep}<file_sync>response.txt updated (version {ver}, {words} words).</file_sync>\n"
                            sync_ids = tokenizer.encode(sync_text, add_special_tokens=False)

                            # Record the completed draft even if no token budget remains for another turn.
                            st["drafts"].append(
                                {
                                    "version": ver,
                                    "words": words,
                                    "has_tbd": draft_is_incomplete(draft_content),
                                    "has_scratchpad_leak": has_scratchpad_leak(draft_content),
                                    "content": draft_content,
                                }
                            )
                            if len(st["completion_ids"]) + len(sync_ids) <= max_comp_len:
                                st["completion_ids"].extend(sync_ids)
                                st["logprobs"].extend([0.0] * len(sync_ids))
                                st["env_mask"].extend(([0] if mask_file_sync else [1]) * len(sync_ids))
                                st["trace_text"] += sync_text
                            else:
                                st["hit_budget"] = True
                                st["active_think"] = False
                        elif len(st["drafts"]) >= max_drafts:
                            st["hit_budget"] = True
                            st["active_think"] = False

                        if len(st["completion_ids"]) >= max_comp_len:
                            st["hit_budget"] = True
                            st["active_think"] = False
                        continue

                    # Case 2: Model emitted `</think>` -> queue for post-`</think>` completion (`<done/>` or answer).
                    if idx_think_end != -1:
                        st["closed_think"] = True
                        st["active_think"] = False
                        st["needs_post"] = True
                        continue

                    # Case 3: Hit EOS or token budget without a stop tag.
                    st["active_think"] = False
                    if ch["finish_reason"] == "length" or len(st["completion_ids"]) >= max_comp_len:
                        st["hit_budget"] = True

            # 3. Phase 2: Generate post-`</think>` output using remaining budget (supports `<done/>` and Option B full answers).
            post_queue: list[dict[str, Any]] = []
            post_prompts: list[list[int]] = []
            post_budgets: list[int] = []
            for st in states:
                if not st["needs_post"]:
                    continue
                rem = max_comp_len - len(st["completion_ids"])
                if rem <= 0:
                    st["hit_budget"] = True
                    continue
                post_queue.append(st)
                post_prompts.append(st["prompt_ids"] + st["completion_ids"])
                post_budgets.append(rem)

            if post_queue:
                post_chunks = _generate_chunk_batch(
                    trainer=trainer,
                    prompt_token_ids_list=post_prompts,
                    max_tokens_list=post_budgets,
                    stop=None,
                )
                for st, ch in zip(post_queue, post_chunks, strict=True):
                    p_ids: list[int] = ch["token_ids"]
                    p_lps: list[float] = ch["logprobs"]
                    post_decoded = tokenizer.decode(p_ids, skip_special_tokens=False)

                    st["completion_ids"].extend(p_ids)
                    st["logprobs"].extend(p_lps)
                    st["env_mask"].extend([1] * len(p_ids))
                    st["model_gen_tokens"] += len(p_ids)
                    st["post_think_text"] = post_decoded
                    st["trace_text"] += post_decoded

                    if "<file_sync>" in post_decoded or "</file_sync>" in post_decoded:
                        st["hallucinated_file_sync"] += 1
                    if ch["finish_reason"] == "length":
                        st["hit_budget"] = True
        finally:
            if vg.mode == "colocate" and vg.enable_sleep_mode:
                vg.llm.sleep(level=2)
                vg._llm_weights_sleeping = True

        # 4. Guard against empty completion edge cases and assemble TRL output dict.
        prompt_ids_out: list[list[int]] = []
        completion_ids_out: list[list[int]] = []
        logprobs_out: list[list[float]] = []
        env_mask_out: list[list[int]] = []
        rollout_meta_out: list[dict[str, Any]] = []

        for st in states:
            if not st["completion_ids"]:
                st["completion_ids"] = [eos_id]
                st["logprobs"] = [0.0]
                st["env_mask"] = [0]
            prompt_ids_out.append(st["prompt_ids"])
            completion_ids_out.append(st["completion_ids"])
            logprobs_out.append(st["logprobs"])
            env_mask_out.append(st["env_mask"])
            rollout_meta_out.append(_finalize_rollout_meta(st, tokenizer))

        return {
            "prompt_ids": prompt_ids_out,
            "completion_ids": completion_ids_out,
            "logprobs": logprobs_out,
            "env_mask": env_mask_out,
            "rollout_meta": rollout_meta_out,
        }

    return stage1_rollout_func
