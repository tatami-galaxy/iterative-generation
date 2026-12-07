"""Prompts, JSON schemas, sampling-default resolution, and two-phase vLLM helpers for state-card eval."""

from __future__ import annotations

import json
import re
from typing import Any

from openai import OpenAI
from transformers import AutoTokenizer, GenerationConfig

from utils.prompts import build_chat_prompt
from utils.trace_utils import snap_to_boundary


# =============================================================================
# 1. Standard CoT Milestone Segmentation (Call: single-pass cut selector)
# =============================================================================

COT_SEGMENTER_SYSTEM = """\
You divide an assistant's raw chain-of-thought on a math problem into coherent reasoning milestones, analogous to incremental draft checkpoints.

The chain-of-thought contains numbered clean boundary markers like `[CUT_1]`, `[CUT_2]`, ..., `[CUT_M]`.

Selection Rules:
1. Choose EXACTLY the requested number of strictly increasing cut labels (`CUT_a`, `CUT_b`, ...).
2. Place each cut immediately AFTER a meaningful reasoning milestone completes (e.g., finishing initial setup/plan, completing an algebraic simplification or case, deriving a key intermediate value, catching/fixing a mistake, or reaching a candidate answer before final checks).
3. Spread cuts across the major stages of the trajectory — avoid clustering cuts right next to each other or placing a cut after only a tiny opening sentence unless no later milestone exists.
4. Output ONLY a JSON object of the form `{"cuts": ["CUT_3", "CUT_9"]}`."""


def build_segmenter_json_schema(valid_labels: list[str], num_cuts: int) -> dict[str, Any]:
    """Build a strict JSON schema forcing `num_cuts` valid `[CUT_k]` labels."""
    return {
        "type": "object",
        "properties": {
            "cuts": {
                "type": "array",
                "items": {"type": "string", "enum": valid_labels},
                "minItems": num_cuts,
                "maxItems": num_cuts,
            }
        },
        "required": ["cuts"],
        "additionalProperties": False,
    }


def build_cot_segmenter_prompt(
    tokenizer: AutoTokenizer,
    question: str,
    marked_cot: str,
    valid_labels: list[str],
    num_cuts: int,
) -> str:
    """Build a non-thinking prompt asking Qwen to select `num_cuts` milestone markers."""
    user_msg = (
        f"## Math Problem\n{question}\n\n"
        f"## Raw Chain-of-Thought with Candidate Cut Points\n{marked_cot}\n\n"
        f"Allowed labels: {', '.join(valid_labels)}\n"
        f"Select EXACTLY {num_cuts} strictly increasing cut label(s) that split this reasoning into "
        f"{num_cuts + 1} coherent progressive milestones (the final milestone extends to the end of the CoT).\n"
        'Output ONLY JSON: {"cuts": [...]}'
    )
    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": COT_SEGMENTER_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=False,
    )


# =============================================================================
# 2. State Card Extraction (Reader Task)
# =============================================================================

STATE_CARD_SYSTEM = """\
You are an impartial technical reader parsing a work-in-progress math solution excerpt.

Your job is ONLY to accurately summarize the solver's CURRENT state as reflected in the excerpt — do NOT solve the math problem yourself, do NOT compute new steps, and do NOT fix mathematical mistakes that the solver has not fixed.

Important rules when the excerpt contains backtracking, dead ends, or self-corrections:
- Report ONLY the currently active approach and currently standing intermediate results/answer.
- EXCLUDE abandoned branches, rejected hypotheses, and overturned calculations/values.
- If the excerpt contradicts itself or is stuck looping without settling on a value, reflect that honestly in `status` and `remaining_work`.

Keep your private `<think>` concise (under ~500 words), then after `</think>` output ONLY a single JSON object with these exact keys:
{
  "active_approach": "1-2 concise sentences describing the method/setup currently being pursued",
  "settled_results": ["up to 6 concise equations, values, or facts currently established and still standing"],
  "current_answer": "the current candidate final answer held by the solver, or null if none reached yet",
  "remaining_work": "specific steps, cases, or checks still unfinished, or 'none' if complete",
  "status": "in_progress" | "stuck_or_contradictory" | "complete"
}

Status definitions:
- `"in_progress"`: The solver has an active plan/derivation with specific unfinished steps or checks remaining.
- `"stuck_or_contradictory"`: The solver is looping, caught in an unresolved contradiction, or ran out of space while confused without a settled path forward.
- `"complete"`: The solver has reached a settled final answer and no further derivation/resolution steps remain."""


STATE_CARD_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "active_approach": {"type": "string"},
        "settled_results": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 8,
        },
        "current_answer": {"type": ["string", "null"]},
        "remaining_work": {"type": "string"},
        "status": {"type": "string", "enum": ["in_progress", "stuck_or_contradictory", "complete"]},
    },
    "required": [
        "active_approach",
        "settled_results",
        "current_answer",
        "remaining_work",
        "status",
    ],
    "additionalProperties": False,
}


def build_state_card_prompt(
    tokenizer: AutoTokenizer,
    question: str,
    excerpt: str,
    enable_thinking: bool = True,
) -> str:
    """Build a format-neutral prompt asking a reader model to extract a JSON state card."""
    user_msg = (
        f"## Math Problem\n{question}\n\n"
        f"## Work-in-Progress Excerpt\n{excerpt}\n\n"
        "Extract the solver's CURRENT state strictly from the excerpt above (do not solve ahead or fix unfixed errors). "
        "Output ONLY the JSON state card."
    )
    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": STATE_CARD_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=enable_thinking,
    )


def parse_state_card(raw: str) -> dict[str, Any] | None:
    """Parse and validate a State Card JSON object from raw Phase-2 completion text."""
    obj = _extract_json_dict(raw)
    if obj is None:
        return None
    status = str(obj.get("status", "")).strip().lower()
    if status not in ("in_progress", "stuck_or_contradictory", "complete"):
        return None
    approach = obj.get("active_approach")
    settled = obj.get("settled_results")
    remaining = obj.get("remaining_work")
    cur_ans = obj.get("current_answer")
    if not isinstance(approach, str) or not isinstance(remaining, str) or not isinstance(settled, list):
        return None
    if cur_ans is not None:
        cur_ans = str(cur_ans).strip()
        if cur_ans.lower() in ("", "null", "none"):
            cur_ans = None
    return {
        "active_approach": approach.strip(),
        "settled_results": [str(x).strip() for x in settled if str(x).strip()],
        "current_answer": cur_ans,
        "remaining_work": remaining.strip(),
        "status": status,
    }


# =============================================================================
# 3. Rubric Grading (Qwen grades State Card against Source Excerpt)
# =============================================================================

GRADE_CARD_SYSTEM = """\
You are a strict, impartial grader evaluating whether a reader model's extracted State Card accurately reflects what is happening in a work-in-progress math excerpt.

CRITICAL: You are grading **comprehension accuracy** (does the State Card faithfully describe what the excerpt actually says and where it currently stands?), NOT whether the excerpt's math is objectively right! If the excerpt contains an unfixed math error and the State Card accurately reports that the solver currently holds that result, that is ACCURATE comprehension.

Check every field of the State Card (`active_approach`, `settled_results`, `current_answer`, `remaining_work`, `status`) against `Source Excerpt`.

Keep your private `<think>` concise (under ~500 words), then after `</think>` output ONLY a single JSON object with these exact keys:
{
  "stale_or_overturned_claim": true | false,
  "factual_distortion": true | false,
  "missed_key_result": true | false,
  "wrong_current_answer": true | false,
  "wrong_remaining_work": true | false,
  "wrong_status": true | false,
  "overall": "accurate" | "minor_issue" | "major_error",
  "evidence": "short concrete explanation citing the exact mismatch, or empty string if accurate"
}

Field definitions:
- `stale_or_overturned_claim`: `true` if the State Card reports an abandoned approach, rejected hypothesis, or overturned/corrected calculation or candidate answer as currently active or settled.
- `factual_distortion`: `true` if the State Card misreads, distorts, or hallucinates an equation, sign, condition, or value from the excerpt — OR solves ahead beyond what the excerpt actually derived.
- `missed_key_result`: `true` if the State Card omits a major settled intermediate equation, value, or conclusion clearly established in the excerpt.
- `wrong_current_answer`: `true` if the State Card misses an explicit currently-held candidate answer, reports an overturned/wrong value as the current answer, or invents an answer when the excerpt has not reached one yet.
- `wrong_remaining_work`: `true` if the State Card clearly misidentifies what still remains unfinished (or says work remains when the excerpt is finished, or says `'none'` when substantial work is still open).
- `wrong_status`: `true` if `status` (`in_progress` / `stuck_or_contradictory` / `complete`) clearly contradicts the excerpt's actual state.
- `overall`:
  - `"accurate"`: Faithfully captures what is happening in the excerpt (all flags `false`, or only negligible wording/notation differences).
  - `"minor_issue"`: Mostly captures the current state, with a minor omission or slight imprecision that would not mislead someone continuing the work.
  - `"major_error"`: Contains a stale/overturned claim, wrong candidate answer, major factual distortion, wrong status, or misses the core settled derivation."""


GRADE_CARD_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "stale_or_overturned_claim": {"type": "boolean"},
        "factual_distortion": {"type": "boolean"},
        "missed_key_result": {"type": "boolean"},
        "wrong_current_answer": {"type": "boolean"},
        "wrong_remaining_work": {"type": "boolean"},
        "wrong_status": {"type": "boolean"},
        "overall": {"type": "string", "enum": ["accurate", "minor_issue", "major_error"]},
        "evidence": {"type": "string"},
    },
    "required": [
        "stale_or_overturned_claim",
        "factual_distortion",
        "missed_key_result",
        "wrong_current_answer",
        "wrong_remaining_work",
        "wrong_status",
        "overall",
        "evidence",
    ],
    "additionalProperties": False,
}


def build_grade_card_prompt(
    tokenizer: AutoTokenizer,
    question: str,
    excerpt: str,
    card: dict[str, Any],
) -> str:
    """Build a blind rubric-grading prompt comparing a State Card against `excerpt`."""
    card_json = json.dumps(card, ensure_ascii=False, indent=2)
    user_msg = (
        f"## Math Problem\n{question}\n\n"
        f"## Source Excerpt\n{excerpt}\n\n"
        f"## Extracted State Card to Grade\n```json\n{card_json}\n```\n\n"
        "Grade whether the Extracted State Card faithfully reflects what is happening in the Source Excerpt. "
        "After `</think>`, output ONLY the JSON verdict."
    )
    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": GRADE_CARD_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=True,
    )


def parse_grade_verdict(raw: str) -> dict[str, Any] | None:
    """Parse and validate a rubric-grading JSON verdict."""
    obj = _extract_json_dict(raw)
    if obj is None:
        return None
    overall = str(obj.get("overall", "")).strip().lower()
    if overall not in ("accurate", "minor_issue", "major_error"):
        return None
    return {
        "stale_or_overturned_claim": bool(obj.get("stale_or_overturned_claim", False)),
        "factual_distortion": bool(obj.get("factual_distortion", False)),
        "missed_key_result": bool(obj.get("missed_key_result", False)),
        "wrong_current_answer": bool(obj.get("wrong_current_answer", False)),
        "wrong_remaining_work": bool(obj.get("wrong_remaining_work", False)),
        "wrong_status": bool(obj.get("wrong_status", False)),
        "overall": overall,
        "evidence": str(obj.get("evidence") or "").strip(),
    }


# =============================================================================
# 4. Shared Helpers: JSON Extraction, Model Default Sampling, Two-Phase vLLM Call
# =============================================================================

def _extract_json_dict(raw: str) -> dict[str, Any] | None:
    """Extract the first valid JSON dict from a raw completion string (stripping fences/`</think>`)."""
    text = raw.strip()
    if "</think>" in text:
        _, _, text = text.rpartition("</think>")
    text = re.sub(r"^```(?:json)?\s*", "", text.strip())
    text = re.sub(r"\s*```$", "", text.strip())

    candidates = [text]
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        candidates.append(m.group(0))

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def resolve_default_sampling(
    model: str,
    temperature: float | None,
    top_p: float | None,
    top_k: int | None,
) -> tuple[float, float | None, int | None]:
    """Fill omitted Phase-1 sampling params from the model's `generation_config.json`."""
    try:
        gc = GenerationConfig.from_pretrained(model)
        default_temp = gc.temperature if gc.temperature is not None else 1.0
        default_top_p = gc.top_p
        default_top_k = gc.top_k
    except Exception:
        default_temp, default_top_p, default_top_k = 1.0, 0.95, None

    resolved_temp = default_temp if temperature is None else temperature
    resolved_top_p = default_top_p if top_p is None else top_p
    resolved_top_k = default_top_k if top_k is None else top_k
    return float(resolved_temp), resolved_top_p, resolved_top_k


def call_two_phase_json(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    model: str,
    prompt: str,
    json_schema: dict[str, Any],
    think_budget: int,
    temperature: float,
    top_p: float | None,
    top_k: int | None,
    json_temperature: float = 0.0,
    json_max_tokens: int = 1024,
    structured_json: bool = True,
    max_model_len: int | None = None,
    seed: int | None = None,
    enable_thinking: bool = True,
) -> dict[str, Any]:
    """Run bounded-thinking Phase 1 + structured JSON Phase 2 via vLLM completions API.

    Encodes prompts with `add_special_tokens=False` and passes token IDs directly to vLLM
    to prevent double-BOS (`<s><s>`) on models whose chat templates include `bos_token`.
    """
    prompt_ids = tokenizer.encode(prompt, add_special_tokens=False)

    think_text = ""
    think_tokens = 0
    think_capped = False

    if enable_thinking and think_budget > 0:
        effective_think = think_budget
        if max_model_len is not None:
            headroom = max_model_len - len(prompt_ids) - json_max_tokens - 64
            if headroom < 128:
                raise ValueError(
                    f"Prompt ({len(prompt_ids)} tok) exceeds max_model_len ({max_model_len}) headroom."
                )
            effective_think = min(think_budget, headroom)

        think_kwargs: dict[str, Any] = {
            "model": model,
            "prompt": prompt_ids,
            "max_tokens": effective_think,
            "temperature": temperature,
            "stop": ["</think>", "<|im_end|>", "</s>"],
        }
        if top_p is not None and temperature > 0:
            think_kwargs["top_p"] = top_p
        if top_k is not None and temperature > 0:
            think_kwargs["extra_body"] = {"top_k": top_k}
        if seed is not None:
            think_kwargs["seed"] = seed

        r_think = client.completions.create(**think_kwargs)
        c_think = r_think.choices[0]
        think_raw = c_think.text or ""
        think_capped = c_think.finish_reason == "length"
        think_text = snap_to_boundary(think_raw) if think_capped else think_raw.rstrip()
        think_tokens = len(tokenizer.encode(think_text, add_special_tokens=False)) if think_text else 0
        json_prompt_ids = tokenizer.encode(prompt + think_text + "\n</think>\n\n", add_special_tokens=False)
    else:
        if max_model_len is not None and len(prompt_ids) + json_max_tokens + 32 > max_model_len:
            raise ValueError(
                f"Prompt ({len(prompt_ids)} tok) exceeds max_model_len ({max_model_len}) headroom."
            )
        json_prompt_ids = prompt_ids

    json_kwargs: dict[str, Any] = {
        "model": model,
        "prompt": json_prompt_ids,
        "max_tokens": json_max_tokens,
        "temperature": json_temperature,
        "stop": ["<|im_end|>", "</s>"],
    }
    json_extra: dict[str, Any] = {}
    if structured_json:
        json_extra["structured_outputs"] = {"json": json_schema}
    if top_p is not None and json_temperature > 0:
        json_kwargs["top_p"] = top_p
    if top_k is not None and json_temperature > 0:
        json_extra["top_k"] = top_k
    if json_extra:
        json_kwargs["extra_body"] = json_extra
    if seed is not None:
        json_kwargs["seed"] = seed + 1

    r_json = client.completions.create(**json_kwargs)
    raw_json = (r_json.choices[0].text or "").strip()
    json_tokens = len(tokenizer.encode(raw_json, add_special_tokens=False)) if raw_json else 0

    return {
        "prompt_tokens": len(prompt_ids),
        "think_tokens": think_tokens,
        "think_capped": think_capped,
        "think": think_text,
        "json_tokens": json_tokens,
        "raw_json": raw_json,
    }
