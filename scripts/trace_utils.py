"""Data structures, text diagnostics, dataset sampling, verification, and reporting helpers."""

from __future__ import annotations

import difflib
import json
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from datasets import load_dataset
from math_verify import ExprExtractionConfig, LatexExtractionConfig, parse as mv_parse, verify as mv_verify


# Patterns for automated trace quality checks.
SCRATCHPAD_PATTERNS = re.compile(
    r"(?:\bwait,\s|\bhmm\b|\blet(?:'s| us) double[- ]check\b|\blet me check\b|"
    r"(?:^|\n|\.\s+|\(\s*)actually,\s|this doesn't seem|not correct\.)",
    re.IGNORECASE,
)

META_CONFUSION_PATTERNS = re.compile(
    r"(?:not real file|may not actually execute|since we are qwen|evaluator expects|benchmark requiring|"
    r"in this interface|final channel|output final text\?|include final outside|should final just be done|"
    r"user might need answer|output <done/> only\?|</done>)",
    re.IGNORECASE,
)

INCOMPLETE_DRAFT_PATTERNS = re.compile(
    r"(?:\bTBD\b|\bTODO\b|\[[^\]]*\b(?:tbd|todo|in progress)\b[^\]]*\])",
    re.IGNORECASE,
)

OPEN_ENDED_MATH_PREFIXES = (
    "prove ",
    "show that",
    "verify that",
    "demonstrate that",
    "construct ",
    "given a segment",
    "provide an example",
    "give an example",
    "explain why",
)


@dataclass
class DraftRecord:
    """Single synced version of `response.txt` emitted during a rollout."""

    version: int
    step: int
    trigger: str  # "pause", "voluntary_draft", "final", "forced_final"
    word_count: int
    similarity_to_prev: float
    is_revision: bool
    has_scratchpad_leak: bool
    content: str


@dataclass
class TraceResult:
    """Complete record of one interleaved rollout, ready for JSONL and Markdown export."""

    sample_id: str
    source: str
    question: str
    metadata: dict[str, Any]
    system_prompt: str
    assistant_trace: str
    final_response: str
    drafts: list[DraftRecord] = field(default_factory=list)
    pause_budgets: list[int] = field(default_factory=list)
    initial_cot_tokens: int = 0
    total_cot_tokens: int = 0
    total_steps: int = 0
    num_drafts: int = 0
    num_no_change: int = 0
    hit_max_steps: bool = False
    has_non_trivial_revision: bool = False
    clean_drafts: bool = True
    has_meta_confusion: bool = False
    final_has_tbd: bool = False
    answer_match: bool | None = None
    elapsed_sec: float = 0.0
    segments: list[dict[str, Any]] = field(default_factory=list)


def snap_to_boundary(text: str, min_keep_ratio: float = 0.65) -> str:
    """Trim a token-truncated chunk back to the last clean paragraph, line, or sentence boundary."""
    if not text:
        return text
    min_idx = int(len(text) * min_keep_ratio)

    for pattern in [r"\n\n", r"\n", r"[.!?](?:\s|$)"]:
        for match in reversed(list(re.finditer(pattern, text))):
            end = match.end()
            # Never split inside a decimal number like "3.14".
            if pattern.startswith("[.!?]") and match.group(0).startswith("."):
                pos = match.start()
                if pos > 0 and pos + 1 < len(text) and text[pos - 1].isdigit() and text[pos + 1].isdigit():
                    continue
            if end >= min_idx:
                return text[:end].rstrip()
    return text.rstrip()


def clean_draft_output(raw: str) -> str:
    """Strip any stray wrapper tags (`<draft>`, `<file_sync>`, `<done/>`) from a draft updater output."""
    text = raw.strip()
    text = re.sub(r"<file_sync>.*?</file_sync>", "", text, flags=re.S)
    text = re.sub(r"^<draft>\s*", "", text)
    text = re.sub(r"\s*</draft>\s*$", "", text)
    text = re.sub(r"\s*<done/>\s*$", "", text)
    return text.strip()


def extract_boxed(text: str) -> str | None:
    """Return the contents of the last balanced `\\boxed{...}` expression, if any."""
    idx = text.rfind(r"\boxed{")
    if idx == -1:
        return None
    start = idx + len(r"\boxed{")
    depth = 1
    i = start
    while i < len(text) and depth > 0:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    return text[start : i - 1].strip() if depth == 0 else None


def check_math_match_verify(response: str, ground_truth: str) -> bool:
    """Check mathematical equivalence via `math_verify`, with word fallback for text labels (e.g. 'hyperbola')."""
    gt_str = ground_truth.strip()
    if re.fullmatch(r"[A-Za-z][A-Za-z\s-]{2,}", gt_str):
        boxed = extract_boxed(response)
        if boxed and re.search(rf"\b{re.escape(gt_str)}\b", boxed, re.IGNORECASE):
            return True
        tail = "\n".join(ln.strip() for ln in response.splitlines() if ln.strip())[-250:]
        return bool(re.search(rf"\b{re.escape(gt_str)}\b", tail, re.IGNORECASE))

    try:
        extractors = [LatexExtractionConfig(), ExprExtractionConfig()]
        gt_wrapped = gt_str if (gt_str.startswith("$") or gt_str.startswith(r"\(")) else f"${gt_str}$"
        gold = mv_parse(gt_wrapped, extraction_config=extractors) or mv_parse(gt_str, extraction_config=extractors)

        boxed = extract_boxed(response)
        if boxed is not None:
            pred = mv_parse(f"${boxed}$", extraction_config=extractors)
            if pred and mv_verify(gold, pred):
                return True

        pred_full = mv_parse(response, extraction_config=extractors)
        if gold and pred_full and mv_verify(gold, pred_full):
            return True
    except Exception:
        pass
    return False


def is_substantive_revision(prev_draft: str, new_draft: str) -> bool:
    """Return True if `new_draft` modifies or deletes at least one existing line from `prev_draft`."""
    if not prev_draft.strip():
        return False
    prev_lines = [ln.strip() for ln in prev_draft.splitlines() if ln.strip()]
    new_lines = [ln.strip() for ln in new_draft.splitlines() if ln.strip()]
    if not prev_lines:
        return False
    matcher = difflib.SequenceMatcher(None, prev_lines, new_lines)
    changed = sum(i2 - i1 for tag, i1, i2, _, _ in matcher.get_opcodes() if tag in ("replace", "delete"))
    return changed >= 1


def has_scratchpad_leak(draft: str) -> bool:
    """Return True if internal monologue (e.g. 'Wait,', 'Hmm') leaked into a draft."""
    return bool(SCRATCHPAD_PATTERNS.search(draft))


def has_meta_confusion(thoughts: str) -> bool:
    """Return True if reasoning contains meta-confusion about the file-sync environment."""
    return bool(META_CONFUSION_PATTERNS.search(thoughts))


def draft_is_incomplete(draft: str) -> bool:
    """Return True if a draft still contains `[TBD]`, `TODO`, or `[In progress]` placeholders."""
    return bool(INCOMPLETE_DRAFT_PATTERNS.search(draft))


def sync_response_file(sample_dir: Path, version: int, content: str) -> tuple[int, str]:
    """Atomically overwrite `response.txt` (plus a versioned snapshot) and build the `<file_sync>` tag."""
    sample_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = sample_dir / "response.txt.tmp"
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(sample_dir / "response.txt")
    (sample_dir / f"response_v{version}.txt").write_text(content, encoding="utf-8")

    words = len(content.split())
    sync_tag = f"<file_sync>response.txt updated (version {version}, {words} words).</file_sync>"
    return words, sync_tag


def is_verifiable_math_row(question: str, final_answer: str) -> bool:
    """Filter out proofs, constructions, single-letter labels, and yes/no items."""
    q_low = question.strip().lower()
    ans = final_answer.strip()
    if not ans or q_low.startswith(OPEN_ENDED_MATH_PREFIXES):
        return False
    if len(ans) == 1 and ans.isalpha():
        return False
    if ans.lower() in ("yes", "no", "true", "false"):
        return False
    return True


def load_pilot_samples(deepmath_n: int, tulu_n: int, seed: int) -> list[dict[str, Any]]:
    """Sample a reproducible mix of verifiable DeepMath and multi-constraint Tulu-IF prompts."""
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []

    if deepmath_n > 0:
        pool = []
        for idx, row in enumerate(load_dataset("zwhe99/DeepMath-103K", split="train", streaming=True)):
            diff = row.get("difficulty")
            ans = (row.get("final_answer") or "").strip()
            q = (row.get("question") or "").strip()
            if diff is not None and 3.5 <= float(diff) <= 5.5 and is_verifiable_math_row(q, ans):
                pool.append(
                    {
                        "sample_id": f"deepmath_{idx:05d}",
                        "source": "deepmath",
                        "question": q,
                        "metadata": {
                            "difficulty": float(diff),
                            "topic": row.get("topic", ""),
                            "final_answer": ans,
                        },
                    }
                )
            if len(pool) >= max(150, deepmath_n * 30):
                break
        rng.shuffle(pool)
        samples.extend(pool[:deepmath_n])

    if tulu_n > 0:
        pool = []
        for idx, row in enumerate(load_dataset("allenai/tulu-3-sft-personas-instruction-following", split="train", streaming=True)):
            q = (row.get("prompt") or "").strip()
            constraints = row.get("constraints") or []
            if q and len(constraints) >= 2:
                pool.append(
                    {
                        "sample_id": f"tulu_if_{idx:05d}",
                        "source": "tulu_if",
                        "question": q,
                        "metadata": {
                            "id": row.get("id", ""),
                            "constraints": list(constraints),
                        },
                    }
                )
            if len(pool) >= max(150, tulu_n * 30):
                break
        rng.shuffle(pool)
        samples.extend(pool[:tulu_n])

    return samples


def render_markdown_report(results: list[TraceResult], model: str) -> str:
    """Render a human-readable Markdown report summarizing all pilot trajectories."""
    lines: list[str] = [
        f"# Interleaved Generation Pilot Traces (`{model}`)",
        "",
        "## Summary",
        "",
        "| Sample ID | Source | Init / Total CoT (tok) | Steps | Drafts (word trajectory) | Revisions? | Clean? | Meta-Conf? | Final TBD? | Math (`math-verify`) | Time (s) |",
        "| :--- | :--- | :---: | ---: | :--- | :---: | :---: | :---: | :---: | :---: | ---: |",
    ]
    for r in results:
        match_str = "N/A" if r.answer_match is None else ("PASS" if r.answer_match else "FAIL")
        word_traj = " → ".join(f"{d.word_count}w" for d in r.drafts)
        lines.append(
            f"| `{r.sample_id}` | `{r.source}` | {r.initial_cot_tokens} / {r.total_cot_tokens} | "
            f"{r.total_steps} | {r.num_drafts} ({word_traj}) | {'Yes' if r.has_non_trivial_revision else 'No'} | "
            f"{'Yes' if r.clean_drafts else 'LEAK'} | {'YES' if r.has_meta_confusion else 'No'} | "
            f"{'YES' if r.final_has_tbd else 'No'} | {match_str} | {r.elapsed_sec} |"
        )
    lines.append("")

    for r in results:
        lines.extend(
            [
                "---",
                "",
                f"## `{r.sample_id}` (`{r.source}`)",
                "",
                f"**Metadata:** `{json.dumps(r.metadata, ensure_ascii=False)}`  ",
                f"**Pause budgets:** `{r.pause_budgets}` | **Init/Total CoT:** `{r.initial_cot_tokens}/{r.total_cot_tokens}` tok | "
                f"**Drafts:** `{r.num_drafts}` | **NO_CHANGE skips:** `{r.num_no_change}` | "
                f"**Hit max steps:** `{r.hit_max_steps}` | **Clean drafts:** `{r.clean_drafts}` | "
                f"**Meta-confusion:** `{r.has_meta_confusion}` | **Final TBD:** `{r.final_has_tbd}` | "
                f"**Math (`math-verify`):** `{r.answer_match}`",
                "",
                "### Prompt",
                "",
                r.question,
                "",
                "### Interleaved Trajectory",
                "",
            ]
        )
        for seg in r.segments:
            if seg["type"] == "think":
                lines.extend(
                    [
                        f"#### `<think>` Step {seg['step']} *(tokens={seg['tokens']}, budget={seg['budget']}, finish={seg['finish_reason']}, stop={seg['stop_reason']})*",
                        "",
                        "```text",
                        seg["text"],
                        "```",
                        "",
                    ]
                )
            else:
                rev_label = "REVISION" if seg["is_revision"] else "ADD/INIT"
                leak_note = ", SCRATCHPAD_LEAK" if seg.get("has_scratchpad_leak") else ""
                lines.extend(
                    [
                        f"#### `<draft>` v{seg['version']} *(step={seg['step']}, trigger={seg['trigger']}, {seg['words']} words, {rev_label}{leak_note})*",
                        "",
                        "> " + seg["text"].replace("\n", "\n> "),
                        "",
                        f"`{seg['sync_tag']}`",
                        "",
                    ]
                )
        lines.extend(
            [
                "### Raw SFT Assistant Trace (`<think> ... </think> <done/>`)",
                "",
                "<details>",
                "<summary>Expand raw assistant trace</summary>",
                "",
                "```text",
                r.assistant_trace,
                "```",
                "",
                "</details>",
                "",
            ]
        )

    return "\n".join(lines)
