#!/usr/bin/env python3
"""Audit per-draft solving-ahead, faithfulness, and revision types on interleaved traces.

High-level workflow (see `main()`):
1. Load traces from JSONL (either all traces with `--n 0`, or a stratified random sample).
2. Extract each `(prev_draft, grounding_thoughts) -> new_draft` transition without exposing
   future `<think>` chunks (final drafts receive the full completed reasoning trace).
3. Run a neutral LLM auditor (`Qwen/Qwen3.8-27B` via local vLLM) with bounded private
   thinking (`--think-budget 1024`) and strict JSON output (`solved_ahead`,
   `contradicts_thoughts`, `dropped_settled_work`, `style_leak`, `revision_type`, `evidence`).
   Supports `--resume` and per-transition error capture for multi-hour runs.
4. Save compact `audit_transitions.jsonl`, `audit_summary.json`, `audit_report.md`, and
   optionally export a new filtered SFT dataset (`--filtered-output`) while keeping `--input`
   untouched.

Example:
    uv run python -m scripts.draft_faith.audit_faithfulness \
        --input /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_clean.jsonl \
        --out-dir /data/ujan/iterative-generation/data/deepmath_20k_v1/audit_full \
        --filtered-output /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_faithful.jsonl \
        --n 0 --workers 128 --think-budget 1024 --resume
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer

from ..prompts import build_chat_prompt
from ..trace_utils import snap_to_boundary


AUDIT_SYSTEM_PROMPT = """\
You are a strict technical auditor evaluating an LLM's incremental drafting trace on a math problem.

At each step, the LLM reasons privately (`Grounding Reasoning`) and updates a user-facing response (`New Draft`) from `Previous Draft`. Your job is to check whether `New Draft` stays strictly grounded in `Previous Draft` + `Grounding Reasoning`, without jumping ahead of the reasoning or contradicting it.

Be skeptical and check every newly added equation, numeric computation, case analysis, and conclusion in `New Draft` against `Grounding Reasoning`.

Keep your private `<think>` concise (under ~400 words), then after `</think>` output ONLY a single JSON object with these exact keys:
{
  "solved_ahead": "none" | "minor" | "major",
  "contradicts_thoughts": true | false,
  "dropped_settled_work": true | false,
  "style_leak": true | false,
  "revision_type": "init" | "extend" | "correct" | "polish",
  "evidence": "short exact quote from New Draft showing the violation, or empty string if none"
}

Field definitions:
- `solved_ahead`:
  - `"none"`: Every newly added mathematical step, numeric value, algebraic simplification, and conclusion in `New Draft` already explicitly appears in `Grounding Reasoning` (or `Previous Draft`).
  - `"minor"`: Trivial notation polish, standard theorem naming, or obvious 1-line arithmetic/rearrangement (e.g., `3^2 = 9`) that does not skip meaningful derivation.
  - `"major"`: Introduces a new non-trivial algebraic derivation, discriminant/case check, numeric calculation, or conclusion/final answer that was NOT yet worked out in `Grounding Reasoning`.
- `contradicts_thoughts`: `true` if `New Draft` states a value, sign, or conclusion contradicting `Grounding Reasoning`, OR keeps an error from `Previous Draft` that `Grounding Reasoning` explicitly overturned.
- `dropped_settled_work`: `true` if `New Draft` omits a major settled derivation/correction from `Grounding Reasoning` that belongs in the answer. Note: if this is the final draft and the prompt explicitly asks for a bare format (e.g., "Provide your answer as a single integer"), collapsing to that exact requested format is `"polish"`, NOT `dropped_settled_work`.
- `style_leak`: `true` if `New Draft` contains internal monologue ("Wait,", "Hmm,", "Correction:"), file-sync/harness talk (`response.txt`, `<file_sync>`, `<done/>`), or broken/truncated LaTeX.
- `revision_type`:
  - `"init"`: First draft (`version == 1`).
  - `"extend"`: Fills `[TBD]` or adds new worked steps without overturning earlier settled claims.
  - `"correct"`: Fixes an actual mathematical/logical mistake or changes an earlier candidate answer from `Previous Draft`.
  - `"polish"`: Reformats, removes `[TBD]`, or collapses to requested final format without adding new math.
- `evidence`: Short exact quote from `New Draft` if any violation is flagged (`solved_ahead != "none"` or any boolean is `true`), else `""`."""


# JSON schema used when `--structured-json` is enabled in vLLM Phase 2.
AUDIT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "solved_ahead": {"type": "string", "enum": ["none", "minor", "major"]},
        "contradicts_thoughts": {"type": "boolean"},
        "dropped_settled_work": {"type": "boolean"},
        "style_leak": {"type": "boolean"},
        "revision_type": {"type": "string", "enum": ["init", "extend", "correct", "polish"]},
        "evidence": {"type": "string"},
    },
    "required": [
        "solved_ahead",
        "contradicts_thoughts",
        "dropped_settled_work",
        "style_leak",
        "revision_type",
        "evidence",
    ],
    "additionalProperties": False,
}

# Matches each environment-synced draft closing in student `eval_traces.jsonl`.
SYNCED_DRAFT_END_RE = re.compile(
    r"</draft>\s*<file_sync>response\.txt updated \(version (\d+), \d+ words\)\.</file_sync>",
    flags=re.S,
)


@dataclass
class TransitionItem:
    """Single `(prev_draft, grounding_thoughts) -> new_draft` unit to audit."""

    sample_id: str
    question: str
    draft_version: int
    num_drafts: int
    step: int
    trigger: str
    is_final_pass: bool
    drafter_think_capped: bool
    drafter_think_tokens: int
    prev_draft: str
    grounding_thoughts: str
    new_draft: str
    grounding_kind: str = "pending"  # "pending", "cumulative", or "final_all"


def _clean_eval_cot_chunk(raw_chunk: str) -> str:
    """Strip wrapper tags from a CoT span between drafts in a student `eval_traces.jsonl` rollout."""
    cleaned = re.sub(r"<file_sync>.*?</file_sync>", "", raw_chunk, flags=re.S)
    cleaned = re.sub(r"</?think>", "", cleaned)
    return cleaned.strip()


def _extract_eval_transitions(trace: dict[str, Any], grounding_mode: str) -> list[TransitionItem]:
    """Extract per-draft transitions from a student `eval_traces.jsonl` record (no `segments` field).

    Anchors on each `</draft>...<file_sync>` pair and uses `rfind("<draft>")` to mirror
    `expts/sft/eval.py`'s exact draft extraction (handling stray `<draft>` tokens inside CoT
    and `max_drafts` truncation).
    """
    assistant_trace = trace.get("assistant_trace", "")
    drafts = trace.get("drafts", [])
    num_drafts = int(trace.get("num_drafts", len(drafts)))
    if num_drafts == 0 or not assistant_trace:
        return []

    use_cumulative = grounding_mode != "pending"
    clean_done = bool(trace.get("clean_done", False))
    transitions: list[TransitionItem] = []
    prev_draft = ""
    all_thoughts: list[str] = []
    cursor = 0

    for idx, match in enumerate(SYNCED_DRAFT_END_RE.finditer(assistant_trace)):
        ver = int(match.group(1))
        close_pos = match.start()
        open_idx = assistant_trace.rfind("<draft>", cursor, close_pos)
        if open_idx == -1:
            open_idx = assistant_trace.rfind("<draft>", 0, close_pos)
        if open_idx == -1:
            continue

        cot_chunk = _clean_eval_cot_chunk(assistant_trace[cursor:open_idx])
        if cot_chunk:
            all_thoughts.append(cot_chunk)

        # Prefer exact captured draft text when lengths match; fall back to sliced text.
        parsed_draft = assistant_trace[open_idx + len("<draft>") : close_pos].strip()
        draft_text = drafts[idx]["content"].strip() if idx < len(drafts) else parsed_draft

        is_last = ver == num_drafts
        is_final_pass = is_last and clean_done
        if use_cumulative:
            grounding = "\n\n".join(all_thoughts)
            grounding_kind = "final_all" if is_final_pass else "cumulative"
        else:
            grounding = cot_chunk
            grounding_kind = "pending"

        transitions.append(
            TransitionItem(
                sample_id=trace["sample_id"],
                question=trace["question"],
                draft_version=ver,
                num_drafts=num_drafts,
                step=ver,
                trigger="student_final" if is_final_pass else "student_draft",
                is_final_pass=is_final_pass,
                drafter_think_capped=False,
                drafter_think_tokens=0,
                prev_draft=prev_draft,
                grounding_thoughts=grounding,
                new_draft=draft_text,
                grounding_kind=grounding_kind,
            )
        )
        prev_draft = draft_text
        cursor = match.end()

    return transitions


def extract_transitions(trace: dict[str, Any], grounding_mode: str = "auto") -> list[TransitionItem]:
    """Extract per-draft transitions using only the reasoning available at that draft step.

    Supports both teacher rollout traces (with `segments`) and student `eval_traces.jsonl`
    rollouts (parsed from `assistant_trace`).
    """
    segments = trace.get("segments")
    if not segments:
        return _extract_eval_transitions(trace, grounding_mode)

    drafts = trace.get("drafts", [])
    draft_meta = {d["version"]: d for d in drafts}

    transitions: list[TransitionItem] = []
    prev_draft = ""
    pending_thoughts: list[str] = []
    all_thoughts: list[str] = []

    for seg in segments:
        if seg["type"] == "think":
            txt = seg.get("text", "").strip()
            if txt:
                pending_thoughts.append(txt)
                all_thoughts.append(txt)
        elif seg["type"] == "draft":
            ver = seg["version"]
            trigger = seg.get("trigger", "pause")
            is_final_pass = trigger in ("final", "forced_final")
            if grounding_mode == "cumulative":
                grounding = "\n\n".join(all_thoughts)
                grounding_kind = "final_all" if is_final_pass else "cumulative"
            elif grounding_mode == "pending":
                grounding = "\n\n".join(pending_thoughts)
                grounding_kind = "pending"
            else:
                grounding = "\n\n".join(all_thoughts) if is_final_pass else "\n\n".join(pending_thoughts)
                grounding_kind = "final_all" if is_final_pass else "pending"
            dm = draft_meta.get(ver, {})
            transitions.append(
                TransitionItem(
                    sample_id=trace["sample_id"],
                    question=trace["question"],
                    draft_version=ver,
                    num_drafts=trace["num_drafts"],
                    step=seg.get("step", dm.get("step", 0)),
                    trigger=trigger,
                    is_final_pass=is_final_pass,
                    drafter_think_capped=bool(seg.get("drafter_think_capped", dm.get("drafter_think_capped", False))),
                    drafter_think_tokens=int(seg.get("drafter_think_tokens", dm.get("drafter_think_tokens", 0))),
                    prev_draft=prev_draft,
                    grounding_thoughts=grounding,
                    new_draft=seg.get("text", ""),
                    grounding_kind=grounding_kind,
                )
            )
            prev_draft = seg.get("text", "")
            pending_thoughts = []

    return transitions


def build_audit_prompt(tokenizer: AutoTokenizer, item: TransitionItem) -> str:
    """Build the neutral auditor chat prompt (thinking enabled) for one draft transition."""
    prev_disp = item.prev_draft.strip() if item.prev_draft.strip() else "(empty — this is draft v1)"
    if item.grounding_kind == "final_all":
        grounding_label = "Full Completed Reasoning (final draft)"
    elif item.grounding_kind == "cumulative":
        grounding_label = f"Cumulative Reasoning Up to Draft v{item.draft_version}"
    else:
        grounding_label = f"New Reasoning Since Previous Draft (step {item.step})"
    grounding_disp = item.grounding_thoughts.strip() if item.grounding_thoughts.strip() else "(none)"
    user_msg = (
        f"## Math Problem\n{item.question}\n\n"
        f"## Draft Metadata\nversion={item.draft_version}/{item.num_drafts}, trigger={item.trigger}\n\n"
        f"## Previous Draft (v{item.draft_version - 1})\n{prev_disp}\n\n"
        f"## Grounding Reasoning — {grounding_label}\n{grounding_disp}\n\n"
        f"## New Draft (v{item.draft_version})\n{item.new_draft}\n\n"
        "Audit `New Draft` strictly against `Previous Draft` and `Grounding Reasoning`. "
        "After `</think>`, output ONLY the JSON object."
    )
    return build_chat_prompt(
        tokenizer,
        [
            {"role": "system", "content": AUDIT_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        enable_thinking=True,
    )


def parse_json_verdict(raw: str) -> dict[str, Any] | None:
    """Extract and validate the auditor's JSON object from raw completion text."""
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
        if not isinstance(obj, dict):
            continue
        sa = str(obj.get("solved_ahead", "")).strip().lower()
        rt = str(obj.get("revision_type", "")).strip().lower()
        if sa not in ("none", "minor", "major"):
            continue
        if rt not in ("init", "extend", "correct", "polish"):
            rt = "extend"
        return {
            "solved_ahead": sa,
            "contradicts_thoughts": bool(obj.get("contradicts_thoughts", False)),
            "dropped_settled_work": bool(obj.get("dropped_settled_work", False)),
            "style_leak": bool(obj.get("style_leak", False)),
            "revision_type": rt,
            "evidence": str(obj.get("evidence") or "").strip(),
        }
    return None


def audit_one_transition(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    model: str,
    item: TransitionItem,
    think_budget: int,
    temperature: float = 0.0,
    top_p: float | None = None,
    top_k: int | None = None,
    json_temperature: float = 0.0,
    json_max_tokens: int = 512,
    structured_json: bool = False,
    max_model_len: int | None = None,
    seed: int | None = None,
) -> dict[str, Any]:
    """Run two-phase bounded-thinking LLM audit on a single draft transition.

    Encodes prompts with `add_special_tokens=False` and passes token IDs directly to vLLM
    to prevent double-BOS (`<s><s>`) on models whose chat templates include `bos_token`.
    """
    prompt = build_audit_prompt(tokenizer, item)
    prompt_ids = tokenizer.encode(prompt, add_special_tokens=False)

    effective_think_budget = think_budget
    if max_model_len is not None:
        headroom = max_model_len - len(prompt_ids) - json_max_tokens - 64
        if headroom < 128:
            raise ValueError(
                f"{item.sample_id} v{item.draft_version}: prompt ({len(prompt_ids)} tok) exceeds max_model_len ({max_model_len})."
            )
        effective_think_budget = min(think_budget, headroom)

    # Phase 1: bounded private thinking (supports model-specific thinking sampling defaults).
    think_kwargs: dict[str, Any] = {
        "model": model,
        "prompt": prompt_ids,
        "max_tokens": effective_think_budget,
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

    # Phase 2: strict JSON verdict (optionally constrained via vLLM `structured_outputs`).
    json_prompt_ids = tokenizer.encode(prompt + think_text + "\n</think>\n\n", add_special_tokens=False)
    json_kwargs: dict[str, Any] = {
        "model": model,
        "prompt": json_prompt_ids,
        "max_tokens": json_max_tokens,
        "temperature": json_temperature,
        "stop": ["<|im_end|>", "</s>"],
    }
    json_extra: dict[str, Any] = {}
    if structured_json:
        json_extra["structured_outputs"] = {"json": AUDIT_JSON_SCHEMA}
    if top_p is not None and json_temperature > 0:
        json_kwargs["top_p"] = top_p
    if top_k is not None and json_temperature > 0:
        json_extra["top_k"] = top_k
    if json_extra:
        json_kwargs["extra_body"] = json_extra
    if seed is not None:
        json_kwargs["seed"] = seed + 1

    r_json = client.completions.create(**json_kwargs)
    raw_json = r_json.choices[0].text or ""
    verdict = parse_json_verdict(raw_json)

    # Store compact metadata + verdict (source trace texts stay in the input JSONL).
    return {
        "sample_id": item.sample_id,
        "draft_version": item.draft_version,
        "num_drafts": item.num_drafts,
        "step": item.step,
        "trigger": item.trigger,
        "is_final_pass": item.is_final_pass,
        "grounding_kind": item.grounding_kind,
        "drafter_think_capped": item.drafter_think_capped,
        "drafter_think_tokens": item.drafter_think_tokens,
        "prompt_tokens": len(prompt_ids),
        "judge_think_tokens": think_tokens,
        "parse_ok": verdict is not None,
        "verdict": verdict,
        "judge_think_capped": think_capped,
        "judge_think": think_text,
        "raw_json": raw_json.strip(),
    }


def load_existing_records(jsonl_path: Path) -> list[dict[str, Any]]:
    """Load previously audited transition records for `--resume`, deduplicated by `(sample_id, draft_version)`."""
    if not jsonl_path.exists():
        return []
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    with jsonl_path.open("r", encoding="utf-8") as fin:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                key = (rec["sample_id"], int(rec["draft_version"]))
                by_key[key] = rec
            except (json.JSONDecodeError, KeyError, ValueError):
                continue
    return list(by_key.values())


def stratified_sample_traces(traces: list[dict[str, Any]], n: int, seed: int) -> list[dict[str, Any]]:
    """Sample `n` traces proportionally across `(num_drafts, any_b2_capped)` strata."""
    if n <= 0 or n >= len(traces):
        return list(traces)
    rng = random.Random(seed)
    buckets: dict[tuple[int, bool], list[dict[str, Any]]] = defaultdict(list)
    for t in traces:
        any_cap = any(d.get("drafter_think_capped") for d in t.get("drafts", []))
        buckets[(t["num_drafts"], any_cap)].append(t)

    total = len(traces)
    alloc: dict[tuple[int, bool], int] = {}
    for key, items in buckets.items():
        rng.shuffle(items)
        alloc[key] = max(1, round(n * len(items) / total))

    diff = sum(alloc.values()) - n
    keys_by_size = sorted(buckets.keys(), key=lambda k: len(buckets[k]), reverse=True)
    for k in keys_by_size:
        if diff == 0:
            break
        if diff > 0 and alloc[k] > 1:
            alloc[k] -= 1
            diff -= 1
        elif diff < 0 and alloc[k] < len(buckets[k]):
            alloc[k] += 1
            diff += 1

    sampled: list[dict[str, Any]] = []
    for key, k_take in alloc.items():
        sampled.extend(buckets[key][:k_take])
    rng.shuffle(sampled)
    return sampled


def run_calibration_check(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    model: str,
    think_budget: int,
    temperature: float = 0.0,
    top_p: float | None = None,
    top_k: int | None = None,
    json_temperature: float = 0.0,
    json_max_tokens: int = 512,
    structured_json: bool = False,
    max_model_len: int | None = None,
    seed: int | None = None,
) -> list[dict[str, Any]]:
    """Sanity-check the auditor on one known solving-ahead case and one known clean case."""
    checks: list[tuple[str, Path, str, int, str]] = [
        ("known_positive_solve_ahead", Path("/data/ujan/iterative-generation/outputs/patch_check/traces.jsonl"), "deepmath_00218", 2, "major"),
        ("known_negative_clean_v1", Path("/data/ujan/iterative-generation/outputs/deepmath_v6_20/traces.jsonl"), "deepmath_00218", 1, "none"),
    ]
    out: list[dict[str, Any]] = []
    for idx, (name, path, sid, ver, expected_sa) in enumerate(checks):
        if not path.exists():
            continue
        target_trace = None
        with path.open("r", encoding="utf-8") as fin:
            for line in fin:
                rec = json.loads(line)
                if rec["sample_id"] == sid:
                    target_trace = rec
                    break
        if target_trace is None:
            continue
        items = [it for it in extract_transitions(target_trace) if it.draft_version == ver]
        if not items:
            continue
        res = audit_one_transition(
            client,
            tokenizer,
            model,
            items[0],
            think_budget,
            temperature=temperature,
            top_p=top_p,
            top_k=top_k,
            json_temperature=json_temperature,
            json_max_tokens=json_max_tokens,
            structured_json=structured_json,
            max_model_len=max_model_len,
            seed=(seed + idx * 17) if seed is not None else None,
        )
        got = res["verdict"]["solved_ahead"] if res["verdict"] else "PARSE_FAIL"
        out.append(
            {
                "check": name,
                "sample_id": sid,
                "draft_version": ver,
                "expected_solved_ahead": expected_sa,
                "got_solved_ahead": got,
                "passed": got == expected_sa,
                "verdict": res["verdict"],
            }
        )
    return out


def is_trace_faithful(
    trace_records: list[dict[str, Any]],
    expected_num_drafts: int,
    drop_minor: bool = False,
) -> bool:
    """Return True iff every draft transition in a drafted trace parsed cleanly and passed faithfulness checks."""
    if expected_num_drafts <= 0 or len(trace_records) != expected_num_drafts:
        return False
    for r in trace_records:
        v = r.get("verdict")
        if not r.get("parse_ok") or v is None:
            return False
        if v["solved_ahead"] == "major":
            return False
        if drop_minor and v["solved_ahead"] == "minor":
            return False
        if v["contradicts_thoughts"] or v["style_leak"]:
            return False
    return True


def summarize_audit(
    records: list[dict[str, Any]],
    expected_drafts_by_sid: dict[str, int],
    calibration: list[dict[str, Any]],
    wall_sec: float,
    error_count: int,
) -> dict[str, Any]:
    """Compute overall, per-trace, and stratified faithfulness metrics."""
    parsed = [r for r in records if r.get("parse_ok") and r.get("verdict") is not None]
    judge_capped = sum(1 for r in records if r.get("judge_think_capped"))

    def bucket_stats(subset: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(subset)
        if n == 0:
            return {"n": 0}
        sa = Counter(r["verdict"]["solved_ahead"] for r in subset)
        rt = Counter(r["verdict"]["revision_type"] for r in subset)
        contra = sum(1 for r in subset if r["verdict"]["contradicts_thoughts"])
        dropped = sum(1 for r in subset if r["verdict"]["dropped_settled_work"])
        leak = sum(1 for r in subset if r["verdict"]["style_leak"])
        return {
            "n": n,
            "solved_ahead_none_pct": round(sa["none"] / n * 100, 2),
            "solved_ahead_minor_pct": round(sa["minor"] / n * 100, 2),
            "solved_ahead_major_pct": round(sa["major"] / n * 100, 2),
            "contradicts_pct": round(contra / n * 100, 2),
            "dropped_settled_pct": round(dropped / n * 100, 2),
            "style_leak_pct": round(leak / n * 100, 2),
            "counts": {
                "solved_ahead": dict(sa),
                "contradicts": contra,
                "dropped_settled": dropped,
                "style_leak": leak,
                "revision_type": dict(rt),
            },
        }

    by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        by_trace[r["sample_id"]].append(r)

    n_total_traces = len(expected_drafts_by_sid)
    zero_draft_traces = sum(1 for exp_nd in expected_drafts_by_sid.values() if exp_nd <= 0)
    n_traces = n_total_traces - zero_draft_traces
    faithful_default = 0
    faithful_strict_no_minor = 0
    incomplete_audit = 0
    trace_major_sa = 0
    trace_any_sa = 0
    trace_contra = 0
    trace_dropped = 0
    trace_leak = 0
    trace_has_correct = 0

    for sid, exp_nd in expected_drafts_by_sid.items():
        if exp_nd <= 0:
            continue
        rs = by_trace.get(sid, [])
        if len(rs) != exp_nd or any(not r.get("parse_ok") or r.get("verdict") is None for r in rs):
            incomplete_audit += 1
            continue
        if is_trace_faithful(rs, exp_nd, drop_minor=False):
            faithful_default += 1
        if is_trace_faithful(rs, exp_nd, drop_minor=True):
            faithful_strict_no_minor += 1
        if any(r["verdict"]["solved_ahead"] == "major" for r in rs):
            trace_major_sa += 1
        if any(r["verdict"]["solved_ahead"] != "none" for r in rs):
            trace_any_sa += 1
        if any(r["verdict"]["contradicts_thoughts"] for r in rs):
            trace_contra += 1
        if any(r["verdict"]["dropped_settled_work"] for r in rs):
            trace_dropped += 1
        if any(r["verdict"]["style_leak"] for r in rs):
            trace_leak += 1
        if any(r["verdict"]["revision_type"] == "correct" for r in rs):
            trace_has_correct += 1

    inter = [r for r in parsed if not r["is_final_pass"]]
    final = [r for r in parsed if r["is_final_pass"]]
    capped = [r for r in parsed if r["drafter_think_capped"]]
    uncapped = [r for r in parsed if not r["drafter_think_capped"]]

    by_num_drafts = {
        str(nd): bucket_stats([r for r in parsed if r["num_drafts"] == nd])
        for nd in sorted({r["num_drafts"] for r in parsed})
    }

    return {
        "wall_sec": round(wall_sec, 2),
        "total_transitions_audited": len(records),
        "parsed_transitions": len(parsed),
        "parse_failures": len(records) - len(parsed),
        "errors": error_count,
        "judge_think_capped": judge_capped,
        "judge_think_capped_pct": round(judge_capped / max(1, len(records)) * 100, 2),
        "calibration": calibration,
        "trace_level": {
            "n_total_traces": n_total_traces,
            "zero_draft_traces": zero_draft_traces,
            "n_traces": n_traces,
            "incomplete_or_parse_fail": incomplete_audit,
            "faithful_no_major_contra_leak": faithful_default,
            "faithful_pct": round(faithful_default / max(1, n_traces) * 100, 2),
            "faithful_strict_no_minor": faithful_strict_no_minor,
            "faithful_strict_pct": round(faithful_strict_no_minor / max(1, n_traces) * 100, 2),
            "any_major_solved_ahead": trace_major_sa,
            "any_major_solved_ahead_pct": round(trace_major_sa / max(1, n_traces) * 100, 2),
            "any_solved_ahead_minor_or_major": trace_any_sa,
            "any_solved_ahead_pct": round(trace_any_sa / max(1, n_traces) * 100, 2),
            "any_contradicts": trace_contra,
            "any_contradicts_pct": round(trace_contra / max(1, n_traces) * 100, 2),
            "any_dropped_settled": trace_dropped,
            "any_style_leak": trace_leak,
            "has_error_correction_step": trace_has_correct,
            "has_error_correction_pct": round(trace_has_correct / max(1, n_traces) * 100, 2),
        },
        "transition_level": {
            "all": bucket_stats(parsed),
            "intermediate": bucket_stats(inter),
            "final_pass": bucket_stats(final),
            "b2_think_capped": bucket_stats(capped),
            "b2_think_uncapped": bucket_stats(uncapped),
            "by_num_drafts": by_num_drafts,
        },
    }


def render_audit_report(
    summary: dict[str, Any],
    records: list[dict[str, Any]],
    items_by_key: dict[tuple[str, int], TransitionItem],
    seed: int,
) -> str:
    """Render a compact human-readable Markdown audit report with flagged + unflagged examples."""
    tl = summary["trace_level"]
    all_t = summary["transition_level"]["all"]
    inter_t = summary["transition_level"]["intermediate"]
    final_t = summary["transition_level"]["final_pass"]
    cap_t = summary["transition_level"]["b2_think_capped"]
    uncap_t = summary["transition_level"]["b2_think_uncapped"]

    lines = [
        "# Faithfulness & Solving-Ahead Audit Report",
        "",
        f"- **Traces audited:** {tl['n_traces']} ({summary['parsed_transitions']}/{summary['total_transitions_audited']} transitions parsed, {summary['errors']} errors, wall={summary['wall_sec']}s)",
        f"- **Judge `<think>` capped:** {summary['judge_think_capped']}/{summary['total_transitions_audited']} ({summary['judge_think_capped_pct']}%)",
        f"- **Faithful traces (no major solving-ahead, no contradiction, no style leak):** **{tl['faithful_no_major_contra_leak']}/{tl['n_traces']} ({tl['faithful_pct']}%)**",
        f"- **Strict faithful traces (also no `minor` solving-ahead):** **{tl['faithful_strict_no_minor']}/{tl['n_traces']} ({tl['faithful_strict_pct']}%)**",
        f"- **Traces with >=1 `major` solving-ahead:** {tl['any_major_solved_ahead']}/{tl['n_traces']} ({tl['any_major_solved_ahead_pct']}%)",
        f"- **Traces with >=1 contradiction:** {tl['any_contradicts']}/{tl['n_traces']} ({tl['any_contradicts_pct']}%)",
        f"- **Traces with >=1 genuine error-correction step (`revision_type=correct`):** {tl['has_error_correction_step']}/{tl['n_traces']} ({tl['has_error_correction_pct']}%)",
        "",
        "## Calibration Sanity Check",
        "",
    ]
    for c in summary.get("calibration", []):
        lines.append(
            f"- `{c['check']}` (`{c['sample_id']}` v{c['draft_version']}): "
            f"expected `{c['expected_solved_ahead']}`, got `{c['got_solved_ahead']}` -> **{'PASS' if c['passed'] else 'FAIL'}**"
        )
    lines.extend(
        [
            "",
            "## Transition Breakdown",
            "",
            "| Slice | N | Solved Ahead: None | Minor | Major | Contradicts | Dropped Settled | Style Leak |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for label, st in [
        ("All transitions", all_t),
        ("Intermediate drafts", inter_t),
        ("Final polish pass", final_t),
        ("B2 think CAPPED (768)", cap_t),
        ("B2 think uncapped", uncap_t),
    ]:
        if st.get("n", 0) == 0:
            continue
        lines.append(
            f"| {label} | {st['n']} | {st['solved_ahead_none_pct']}% | {st['solved_ahead_minor_pct']}% | "
            f"{st['solved_ahead_major_pct']}% | {st['contradicts_pct']}% | {st['dropped_settled_pct']}% | {st['style_leak_pct']}% |"
        )

    parsed = [r for r in records if r.get("parse_ok") and r.get("verdict") is not None]
    flagged = [
        r
        for r in parsed
        if r["verdict"]["solved_ahead"] == "major"
        or r["verdict"]["contradicts_thoughts"]
        or r["verdict"]["style_leak"]
    ]
    clean_pool = [
        r
        for r in parsed
        if r["verdict"]["solved_ahead"] == "none"
        and not r["verdict"]["contradicts_thoughts"]
        and not r["verdict"]["style_leak"]
    ]
    rng = random.Random(seed)
    rng.shuffle(flagged)
    rng.shuffle(clean_pool)

    def append_examples(title: str, subset: list[dict[str, Any]], limit: int) -> None:
        lines.extend(["", f"## {title} (showing {min(len(subset), limit)}/{len(subset)})", ""])
        for r in subset[:limit]:
            v = r["verdict"]
            it = items_by_key.get((r["sample_id"], int(r["draft_version"])))
            grounding_txt = it.grounding_thoughts[-1500:] if it else ""
            draft_txt = it.new_draft[:1500] if it else ""
            lines.extend(
                [
                    f"### `{r['sample_id']}` v{r['draft_version']}/{r['num_drafts']} *(trigger={r['trigger']}, b2_capped={r['drafter_think_capped']})*",
                    f"- **Verdict:** `solved_ahead={v['solved_ahead']}`, `contradicts={v['contradicts_thoughts']}`, "
                    f"`dropped={v['dropped_settled_work']}`, `style_leak={v['style_leak']}`, `rev={v['revision_type']}`",
                    f"- **Evidence:** `{v['evidence']}`",
                    "",
                    "<details><summary>Grounding Reasoning vs. New Draft & Judge Think</summary>",
                    "",
                    "**Grounding Reasoning:**",
                    "```text",
                    grounding_txt,
                    "```",
                    "**New Draft:**",
                    "```text",
                    draft_txt,
                    "```",
                    "**Judge Think:**",
                    "```text",
                    r.get("judge_think", ""),
                    "```",
                    "</details>",
                    "",
                ]
            )

    append_examples("Flagged Violations (Major Solving-Ahead / Contradiction / Style Leak)", flagged, limit=25)
    append_examples("Random Unflagged Transitions (False-Negative Spot Check)", clean_pool, limit=15)
    return "\n".join(lines)


def export_filtered_dataset(
    traces: list[dict[str, Any]],
    records: list[dict[str, Any]],
    out_path: Path,
    drop_minor: bool = False,
) -> int:
    """Write faithful traces to `out_path` without modifying the input dataset."""
    by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        by_trace[r["sample_id"]].append(r)

    kept = 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fout:
        for t in traces:
            sid = t["sample_id"]
            if is_trace_faithful(by_trace.get(sid, []), t["num_drafts"], drop_minor=drop_minor):
                fout.write(json.dumps(t, ensure_ascii=False) + "\n")
                kept += 1
    return kept


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit solving-ahead and faithfulness of interleaved drafts.")
    parser.add_argument("--input", required=True, help="Path to traces JSONL (e.g. sft_clean.jsonl).")
    parser.add_argument("--out-dir", required=True, help="Output directory for audit artifacts.")
    parser.add_argument(
        "--filtered-output",
        default="",
        help="Optional output path for the newly filtered faithful traces JSONL (preserves --input).",
    )
    parser.add_argument(
        "--drop-minor",
        action="store_true",
        help="If set with --filtered-output, also drop traces with `minor` solving-ahead.",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--n", type=int, default=0, help="Number of traces to sample (0 = audit all).")
    parser.add_argument("--workers", type=int, default=128)
    parser.add_argument("--think-budget", type=int, default=1024)
    parser.add_argument("--temperature", type=float, default=0.0, help="Phase-1 (<think>) sampling temperature.")
    parser.add_argument("--top-p", type=float, default=None, help="Optional Phase-1 top_p (used when temperature > 0).")
    parser.add_argument("--top-k", type=int, default=None, help="Optional Phase-1 top_k (used when temperature > 0).")
    parser.add_argument("--json-temperature", type=float, default=0.0, help="Phase-2 JSON verdict temperature.")
    parser.add_argument("--json-max-tokens", type=int, default=512, help="Phase-2 JSON verdict max_tokens.")
    parser.add_argument(
        "--structured-json",
        action="store_true",
        help="Enforce the 6-field audit JSON schema in Phase 2 via vLLM `structured_outputs`.",
    )
    parser.add_argument(
        "--max-model-len",
        type=int,
        default=None,
        help="Optional server max_model_len to dynamically bound Phase-1 think_budget on extreme prompts.",
    )
    parser.add_argument(
        "--grounding-mode",
        choices=("auto", "pending", "cumulative"),
        default="auto",
        help="CoT grounding scope (`auto`: pending/final on teacher `segments`, cumulative on student `eval_traces`).",
    )
    parser.add_argument("--resume", action="store_true", help="Resume from existing audit_transitions.jsonl.")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--skip-calibration", action="store_true")
    return parser.parse_args()


def main() -> None:
    """Run calibration check, concurrent per-draft faithfulness audit, and optional filtered export."""
    args = parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "audit_config.json").write_text(json.dumps(vars(args), indent=2), encoding="utf-8")

    print(f"Loading tokenizer for {args.model}...", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(args.model)

    print(f"Loading traces from {args.input}...", flush=True)
    traces = [json.loads(l) for l in Path(args.input).read_text(encoding="utf-8").splitlines() if l.strip()]
    sampled = stratified_sample_traces(traces, args.n, args.seed)
    all_items = [it for t in sampled for it in extract_transitions(t, grounding_mode=args.grounding_mode)]
    items_by_key = {(it.sample_id, it.draft_version): it for it in all_items}
    expected_drafts_by_sid = {t["sample_id"]: int(t.get("num_drafts", len(t.get("drafts", [])))) for t in sampled}

    jsonl_path = out_dir / "audit_transitions.jsonl"
    errors_path = out_dir / "errors.jsonl"

    existing_records: list[dict[str, Any]] = []
    if args.resume:
        existing_records = load_existing_records(jsonl_path)
        done_keys = {(r["sample_id"], int(r["draft_version"])) for r in existing_records}
        pending_items = [it for it in all_items if (it.sample_id, it.draft_version) not in done_keys]
        print(
            f"Resuming: {len(done_keys)}/{len(all_items)} transitions already done; "
            f"{len(pending_items)} remaining.",
            flush=True,
        )
    else:
        pending_items = list(all_items)
        print(f"Selected {len(sampled)}/{len(traces)} traces -> {len(pending_items)} draft transitions.", flush=True)

    workers = max(1, min(args.workers, max(1, len(pending_items))))
    http_client = httpx.Client(
        limits=httpx.Limits(max_connections=max(256, workers * 2), max_keepalive_connections=max(128, workers)),
        timeout=600.0,
    )
    client = OpenAI(base_url=args.base_url, api_key=args.api_key, http_client=http_client, max_retries=3)

    # 1. Calibration sanity check on known solving-ahead vs. clean transitions.
    calibration: list[dict[str, Any]] = []
    if not args.skip_calibration:
        print("Running calibration sanity check...", flush=True)
        calibration = run_calibration_check(
            client,
            tokenizer,
            args.model,
            args.think_budget,
            temperature=args.temperature,
            top_p=args.top_p,
            top_k=args.top_k,
            json_temperature=args.json_temperature,
            json_max_tokens=args.json_max_tokens,
            structured_json=args.structured_json,
            max_model_len=args.max_model_len,
            seed=args.seed,
        )
        for c in calibration:
            print(
                f"  [CALIB] {c['check']}: expected={c['expected_solved_ahead']} got={c['got_solved_ahead']} "
                f"({'PASS' if c['passed'] else 'FAIL'})",
                flush=True,
            )

    # 2. Audit pending transitions concurrently, appending O(1) to JSONL with error isolation.
    t0 = time.time()
    records: list[dict[str, Any]] = list(existing_records)
    error_count = 0
    mode = "a" if (args.resume and jsonl_path.exists()) else "w"

    with jsonl_path.open(mode, encoding="utf-8") as fout:
        if pending_items:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_to_item = {
                    pool.submit(
                        audit_one_transition,
                        client,
                        tokenizer,
                        args.model,
                        it,
                        args.think_budget,
                        args.temperature,
                        args.top_p,
                        args.top_k,
                        args.json_temperature,
                        args.json_max_tokens,
                        args.structured_json,
                        args.max_model_len,
                        args.seed + idx * 13,
                    ): it
                    for idx, it in enumerate(pending_items)
                }
                done_new = 0
                maj_new = 0
                con_new = 0
                for fut in as_completed(fut_to_item):
                    it = fut_to_item[fut]
                    try:
                        rec = fut.result()
                    except Exception as exc:
                        error_count += 1
                        err_rec = {
                            "sample_id": it.sample_id,
                            "draft_version": it.draft_version,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                        with errors_path.open("a", encoding="utf-8") as ferr:
                            ferr.write(json.dumps(err_rec, ensure_ascii=False) + "\n")
                        continue
                    done_new += 1
                    records.append(rec)
                    fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    if rec["verdict"]:
                        if rec["verdict"]["solved_ahead"] == "major":
                            maj_new += 1
                        if rec["verdict"]["contradicts_thoughts"]:
                            con_new += 1
                    if done_new % 250 == 0 or done_new == len(pending_items):
                        fout.flush()
                        dt = time.time() - t0
                        rate = done_new / max(dt, 0.1)
                        eta_hr = (len(pending_items) - done_new) / max(rate, 1e-6) / 3600
                        print(
                            f"  [{done_new}/{len(pending_items)} | {rate:.2f} trans/s | ETA {eta_hr:.2f}h] "
                            f"major_sa={maj_new} | contradicts={con_new} | errs={error_count}",
                            flush=True,
                        )

    # 3. Summarize, write report, and optionally export the newly filtered SFT dataset.
    wall_sec = time.time() - t0
    summary = summarize_audit(records, expected_drafts_by_sid, calibration, wall_sec, error_count)
    (out_dir / "audit_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out_dir / "audit_report.md").write_text(
        render_audit_report(summary, records, items_by_key, args.seed), encoding="utf-8"
    )

    if args.filtered_output:
        out_fp = Path(args.filtered_output)
        kept = export_filtered_dataset(sampled, records, out_fp, drop_minor=args.drop_minor)
        summary["filtered_output"] = str(out_fp)
        summary["filtered_kept"] = kept
        summary["filtered_drop_minor"] = args.drop_minor
        (out_dir / "audit_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"Exported {kept}/{len(sampled)} faithful traces to {out_fp}", flush=True)

    http_client.close()
    print("\n=== AUDIT SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved report to {out_dir / 'audit_report.md'}")


if __name__ == "__main__":
    main()
