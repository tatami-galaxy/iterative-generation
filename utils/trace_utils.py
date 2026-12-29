"""Data structures, boundary splitting, diagnostics, dataset sampling, verification, and reporting helpers."""

from __future__ import annotations

import difflib
import json
import random
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from datasets import load_dataset
from math_verify import ExprExtractionConfig, LatexExtractionConfig, parse as mv_parse, verify as mv_verify


# Patterns for automated trace quality checks.
SCRATCHPAD_PATTERNS = re.compile(
    r"(?:\bwait,\s|\bhmm\b|\blet(?:'s| us) double[- ]check\b|\blet me check\b|"
    r"\bcorrection:\s|(?:^|\n|\.\s+|\(\s*)actually,\s|this doesn't seem|not correct\.)",
    re.IGNORECASE,
)

META_CONFUSION_PATTERNS = re.compile(
    r"(?:not real file|may not actually execute|since we are qwen|evaluator expects|benchmark requiring|"
    r"in this interface|final channel|output final text\?|include final outside|should final just be done|"
    r"user might need answer|output <done/> only\?|</done>)",
    re.IGNORECASE,
)

# Separates useful draft-awareness from unwanted harness/environment meta-talk.
DRAFT_AWARENESS_PATTERNS = re.compile(
    r"(?:\bresponse\.txt\b|\[TBD[^\]]*\]|\bcurrent draft\b|\bupdate (?:the )?draft\b|\brefine (?:the )?draft\b)",
    re.IGNORECASE,
)

HARNESS_META_TALK_PATTERNS = re.compile(
    r"(?:\bfile[_ -]?sync\b|\bfile[- ]sync mechanics\b|\bthe environment\b|\benvironment (?:captures|delivers|overwrites)\b|"
    r"\bdraft block\b|\bvia draft\b|<draft>|</draft>|<done/>|</done>|\binstructions say\b|\bworkflow:\b|"
    r"\boutput (?:only )?done\b|\bclose (?:think )?and (?:output )?done\b|\bnot real file\b|\bin this interface\b|\bfinal channel\b)",
    re.IGNORECASE,
)

INCOMPLETE_DRAFT_PATTERNS = re.compile(
    r"(?:\bTBD\b|\bTODO\b|\[[^\]]*\b(?:tbd|todo|in progress)\b[^\]]*\])",
    re.IGNORECASE,
)

PLAN_SCAFFOLDING_PATTERNS = re.compile(
    r"(?:^|\n)\s*(?:\*\*|#+\s*)(?:Plan|Execution|Drafting Notes|Constraint Verification)\s*:?\*{0,2}\s*(?:\n|$)",
    re.IGNORECASE,
)

STRAY_SYNC_TAG_RE = re.compile(r"</?(?:draft|file_sync)>")

# Abbreviations that end with a period and should not trigger sentence splits.
ABBREV_END_RE = re.compile(r"(?:^|[\s(])(?:e\.g|i\.e|vs|etc|cf|approx|eq|fig|dr|mr|mrs|ms|st|no)\.$", re.IGNORECASE)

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
    cut_label: str = ""
    drafter_think: str = ""
    drafter_think_tokens: int = 0
    drafter_think_capped: bool = False
    truncated: bool = False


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
    any_draft_truncated: bool = False
    has_non_trivial_revision: bool = False
    clean_drafts: bool = True
    has_meta_confusion: bool = False
    draft_awareness_hits: int = 0
    harness_meta_talk_hits: int = 0
    harness_meta_talk_matches: list[str] = field(default_factory=list)
    final_has_tbd: bool = False
    has_plan_scaffolding_final: bool = False
    answer_match: bool | None = None
    sft_valid: bool = False
    reject_reasons: list[str] = field(default_factory=list)
    elapsed_sec: float = 0.0
    segments: list[dict[str, Any]] = field(default_factory=list)


def _inside_unclosed_math(prefix: str) -> bool:
    """Return True if `prefix` ends inside an unclosed display math block or LaTeX environment."""
    if prefix.count("$$") % 2 == 1:
        return True
    if prefix.count(r"\[") > prefix.count(r"\]"):
        return True
    if len(re.findall(r"\\begin\{", prefix)) > len(re.findall(r"\\end\{", prefix)):
        return True
    return False


def find_clean_boundaries(text: str) -> list[tuple[int, int]]:
    """Find clean `(char_end, priority)` cut offsets in `text` (2=paragraph, 1=line, 0=sentence).

    Avoids cutting inside decimals, ellipses, common abbreviations, numbered list prefixes,
    or unclosed display-math / LaTeX environments.
    """
    best_by_pos: dict[int, int] = {}

    def record(raw_pos: int, priority: int) -> None:
        trimmed = len(text[:raw_pos].rstrip())
        if trimmed <= 0:
            return
        if _inside_unclosed_math(text[:trimmed]):
            return
        if priority > best_by_pos.get(trimmed, -1):
            best_by_pos[trimmed] = priority

    # 1. Paragraph breaks (`\n\n`) — strongest boundaries.
    for m in re.finditer(r"\n\s*\n", text):
        record(m.start(), 2)

    # 2. Single line breaks (`\n`), skipping LaTeX row continuations ending in `\\`.
    for m in re.finditer(r"\n", text):
        line_prefix = text[: m.start()].rstrip()
        if line_prefix and not line_prefix.endswith(r"\\"):
            record(m.start(), 1)

    # 3. Sentence endings (`[.!?]` followed by whitespace).
    for m in re.finditer(r"[.!?](?=\s)", text):
        end = m.end()
        ch = m.group(0)
        if ch == ".":
            prefix = text[:end]
            # Skip ellipses ("..."), abbreviations ("e.g."), and numbered list markers ("1.").
            if prefix.endswith(".."):
                continue
            if ABBREV_END_RE.search(prefix):
                continue
            if re.search(r"(?:^|\n|\s)\d+\.$", prefix):
                continue
        record(end, 0)

    return sorted(best_by_pos.items(), key=lambda x: x[0])


def build_cut_candidates(
    raw_text: str,
    tokenizer: Any,
    min_tokens: int,
    max_tokens: int,
    max_markers: int = 10,
    min_gap_tokens: int = 25,
) -> tuple[str, list[tuple[str, int, int]]]:
    """Insert `[CUT_k]` markers at clean sentence/paragraph boundaries inside `[min_tokens, max_tokens]`.

    Returns `(marked_text, candidates)` where each candidate is `(label, char_end, token_count)`.
    If no boundary lands inside `[min_tokens, max_tokens]`, falls back to the first clean
    boundary past `max_tokens`, or else the last clean boundary before `min_tokens`.
    """
    boundaries = find_clean_boundaries(raw_text)
    if not boundaries:
        return raw_text, []

    scored: list[tuple[int, int, int]] = []  # (char_end, priority, token_count)
    for pos, prio in boundaries:
        tok = len(tokenizer.encode(raw_text[:pos], add_special_tokens=False))
        scored.append((pos, prio, tok))

    in_window = [item for item in scored if min_tokens <= item[2] <= max_tokens]
    if in_window:
        chosen = in_window
    else:
        after = [item for item in scored if item[2] > max_tokens]
        before = [item for item in scored if item[2] < min_tokens]
        chosen = [after[0]] if after else [before[-1]]

    # Thin dense sentence clusters so Call B1 sees clean, well-spaced milestones.
    thinned: list[tuple[int, int, int]] = []
    for item in chosen:
        if not thinned:
            thinned.append(item)
            continue
        prev = thinned[-1]
        if item[2] - prev[2] < min_gap_tokens:
            # Prefer paragraph/line breaks over mid-paragraph sentence splits.
            if item[1] > prev[1]:
                thinned[-1] = item
        else:
            thinned.append(item)

    if len(thinned) > max_markers:
        idxs = [round(i * (len(thinned) - 1) / (max_markers - 1)) for i in range(max_markers)]
        thinned = [thinned[i] for i in sorted(set(idxs))]

    candidates: list[tuple[str, int, int]] = [
        (f"CUT_{i}", pos, tok) for i, (pos, _, tok) in enumerate(thinned, 1)
    ]

    # Insert markers from right to left so earlier character offsets remain valid.
    marked = raw_text
    for label, pos, _ in reversed(candidates):
        marked = f"{marked[:pos]} [{label}]{marked[pos:]}"
    return marked, candidates


def trim_trailing_fragment(text: str, max_trim_chars: int = 200) -> str:
    """Trim an incomplete trailing clause (e.g. left before a `<draft>` or `</think>` stop)."""
    cleaned = text.rstrip()
    if not cleaned:
        return ""
    if re.search(r'(?:[.!?:"\'\)\]]|\$\$|\\\])$', cleaned):
        return cleaned

    boundaries = find_clean_boundaries(cleaned)
    if not boundaries:
        return cleaned

    last_pos = boundaries[-1][0]
    if 0 < last_pos < len(cleaned) and (len(cleaned) - last_pos) <= max_trim_chars:
        return cleaned[:last_pos].rstrip()
    return cleaned


def snap_to_boundary(text: str, min_keep_ratio: float = 0.65) -> str:
    """Trim a token-truncated chunk back to the last clean paragraph, line, or sentence boundary."""
    if not text:
        return text
    min_idx = int(len(text) * min_keep_ratio)

    boundaries = find_clean_boundaries(text)
    for prio_floor in (2, 1, 0):
        for pos, prio in reversed(boundaries):
            if prio >= prio_floor and pos >= min_idx:
                return text[:pos].rstrip()
    return text.rstrip()


def split_thinking_output(raw: str) -> tuple[str, str, bool]:
    """Split a thinking-enabled completion into `(think_text, cleaned_output, closed_cleanly)`."""
    if "</think>" not in raw:
        return raw.strip(), "", False
    think_part, _, output_part = raw.rpartition("</think>")
    think_clean = re.sub(r"^\s*<think>\s*", "", think_part).strip()
    return think_clean, clean_draft_output(output_part), True


def clean_draft_output(raw: str) -> str:
    """Strip any stray wrapper tags (`<draft>`, `<file_sync>`, `<done/>`) from a draft updater output."""
    text = raw.strip()
    text = re.sub(r"<file_sync>.*?</file_sync>", "", text, flags=re.S)
    text = re.sub(r"^<draft>\s*", "", text)
    text = re.sub(r"\s*</draft>\s*$", "", text)
    text = re.sub(r"\s*<done/>\s*$", "", text)
    return text.strip()


def find_draft_open(text: str, close_pos: int) -> int:
    """Find the last opening tag before this close, or -1 if none follows the previous sync."""
    sync = text.rfind("</file_sync>", 0, close_pos)
    start = sync + len("</file_sync>") if sync != -1 else 0
    return text.rfind("<draft>", start, close_pos)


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


def check_math_match_verify(response: str, ground_truth: str, *, require_boxed: bool = True) -> bool:
    """Grade the last box, optionally allowing full-text extraction if it does not match."""
    boxed = extract_boxed(response)
    if require_boxed and not boxed:
        return False

    gt_str = ground_truth.strip()
    if re.fullmatch(r"[A-Za-z][A-Za-z\s-]{2,}", gt_str):
        if boxed and re.search(rf"\b{re.escape(gt_str)}\b", boxed, re.IGNORECASE):
            return True
        if require_boxed:
            return False
        tail = "\n".join(ln.strip() for ln in response.splitlines() if ln.strip())[-250:]
        return bool(re.search(rf"\b{re.escape(gt_str)}\b", tail, re.IGNORECASE))

    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("check_math_match_verify must run on the main thread (math_verify uses signal.SIGALRM).")

    try:
        extractors = [LatexExtractionConfig(), ExprExtractionConfig()]
        gt_wrapped = gt_str if (gt_str.startswith("$") or gt_str.startswith(r"\(")) else f"${gt_str}$"
        gold = mv_parse(gt_wrapped, extraction_config=extractors) or mv_parse(gt_str, extraction_config=extractors)

        if boxed is not None:
            # Inline math cannot span lines. Use display math for multiline draft answers.
            multiline = require_boxed and "\n" in boxed
            expression = rf"\[{boxed}\]" if multiline else f"${boxed}$"
            pred = mv_parse(expression, extraction_config=extractors)
            if pred and mv_verify(gold, pred):
                return True

        if require_boxed:
            return False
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
    """Return True if internal monologue (e.g. 'Wait,', 'Hmm', 'Correction:') leaked into a draft."""
    return bool(SCRATCHPAD_PATTERNS.search(draft))


def has_meta_confusion(thoughts: str) -> bool:
    """Return True if reasoning contains severe meta-confusion about the file-sync environment."""
    return bool(META_CONFUSION_PATTERNS.search(thoughts))


def measure_meta_talk(thoughts: str) -> tuple[int, int, list[str]]:
    """Measure `(draft_awareness_hits, harness_meta_talk_hits, unique_harness_matches)` in CoT."""
    draft_hits = len(DRAFT_AWARENESS_PATTERNS.findall(thoughts))
    harness_raw = HARNESS_META_TALK_PATTERNS.findall(thoughts)
    unique_matches = sorted({m.strip().lower() for m in harness_raw})
    return draft_hits, len(harness_raw), unique_matches


def draft_is_incomplete(draft: str) -> bool:
    """Return True if a draft still contains `[TBD]`, `TODO`, or `[In progress]` placeholders."""
    return bool(INCOMPLETE_DRAFT_PATTERNS.search(draft))


def verify_final_draft(drafts: list[dict[str, Any]], ground_truth: str) -> bool:
    """Score only the last rollout draft, allowing full-text extraction when complete and unboxed."""
    if not drafts:
        return False
    final = drafts[-1]["content"]
    # Older malformed rollouts can contain a previous draft and its sync in this field.
    if not final.strip() or STRAY_SYNC_TAG_RE.search(final):
        return False
    if r"\boxed" in final:
        return check_math_match_verify(final, ground_truth)
    if draft_is_incomplete(final):
        return False
    return check_math_match_verify(final, ground_truth, require_boxed=False)


def has_plan_scaffolding(draft: str) -> bool:
    """Return True if a draft contains leftover `**Plan:**` / `**Execution:**` meta-headers."""
    return bool(PLAN_SCAFFOLDING_PATTERNS.search(draft))


def has_balanced_draft_tags(
    assistant_trace: str,
    num_drafts: int,
    segments: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True if `<draft>`/`<file_sync>` tags match `num_drafts` and none appear inside `<think>`."""
    if not assistant_trace.startswith("<think>\n") or not assistant_trace.endswith("</think>\n<done/>"):
        return False
    if (
        assistant_trace.count("<draft>\n") != num_drafts
        or assistant_trace.count("\n</draft>") != num_drafts
        or assistant_trace.count("<file_sync>") != num_drafts
        or assistant_trace.count("</file_sync>") != num_drafts
    ):
        return False
    if segments:
        for seg in segments:
            if seg.get("type") == "think" and STRAY_SYNC_TAG_RE.search(seg.get("text", "")):
                return False
    return True


def evaluate_sft_validity(res: TraceResult) -> tuple[bool, list[str]]:
    """Return `(is_valid, reject_reasons)` for post-generation SFT trace filtering."""
    reasons: list[str] = []
    if not res.final_response.strip():
        reasons.append("empty_final")
    if res.any_draft_truncated:
        reasons.append("draft_truncated")
    if res.final_has_tbd:
        reasons.append("final_has_tbd")
    if res.has_plan_scaffolding_final:
        reasons.append("final_has_scaffolding")
    if not res.clean_drafts:
        reasons.append("scratchpad_leak")
    if res.num_drafts < 2:
        reasons.append("single_draft")
    if res.hit_max_steps:
        reasons.append("hit_max_steps")
    if res.answer_match is False:
        reasons.append("math_fail")
    if not has_balanced_draft_tags(res.assistant_trace, res.num_drafts, res.segments):
        reasons.append("unbalanced_tags")
    return len(reasons) == 0, reasons


def sync_response_file(sample_dir: Path | None, version: int, content: str) -> tuple[int, str]:
    """Optionally write `response.txt` + `response_v{version}.txt` to disk and build `<file_sync>`."""
    if sample_dir is not None:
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


def load_pilot_samples(
    deepmath_n: int,
    tulu_n: int,
    seed: int,
    diff_min: float = 3.5,
    diff_max: float = 5.5,
) -> list[dict[str, Any]]:
    """Sample a reproducible mix of verifiable DeepMath and multi-constraint Tulu-IF prompts."""
    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []

    if deepmath_n > 0:
        # Load cached full split locally so sampling 20k+ rows is fast and uniform across the dataset.
        ds = load_dataset("zwhe99/DeepMath-103K", split="train")
        pool = []
        for idx, row in enumerate(ds):
            diff = row.get("difficulty")
            ans = (row.get("final_answer") or "").strip()
            q = (row.get("question") or "").strip()
            if diff is not None and diff_min <= float(diff) <= diff_max and is_verifiable_math_row(q, ans):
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
        rng.shuffle(pool)
        if deepmath_n > len(pool):
            print(f"Warning: requested {deepmath_n} DeepMath rows, but only {len(pool)} matched [{diff_min}, {diff_max}].")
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
        "| Sample ID | Source | Init / Total CoT (tok) | Steps | Drafts (word trajectory) | Clean? | Meta (D/H) | Final TBD? | Math (`math-verify`) | SFT Valid? | Time (s) |",
        "| :--- | :--- | :---: | ---: | :--- | :---: | :---: | :---: | :---: | :---: | ---: |",
    ]
    for r in results:
        match_str = "N/A" if r.answer_match is None else ("PASS" if r.answer_match else "FAIL")
        word_traj = " → ".join(f"{d.word_count}w" for d in r.drafts)
        valid_str = "YES" if r.sft_valid else f"NO ({', '.join(r.reject_reasons)})"
        lines.append(
            f"| `{r.sample_id}` | `{r.source}` | {r.initial_cot_tokens} / {r.total_cot_tokens} | "
            f"{r.total_steps} | {r.num_drafts} ({word_traj}) | "
            f"{'Yes' if r.clean_drafts else 'LEAK'} | {r.draft_awareness_hits}/{r.harness_meta_talk_hits} | "
            f"{'YES' if r.final_has_tbd else 'No'} | {match_str} | {valid_str} | {r.elapsed_sec} |"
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
                f"**Lookahead budgets:** `{r.pause_budgets}` | **Init/Total CoT:** `{r.initial_cot_tokens}/{r.total_cot_tokens}` tok | "
                f"**Drafts:** `{r.num_drafts}` | **NO_CHANGE skips:** `{r.num_no_change}` | "
                f"**Hit max steps:** `{r.hit_max_steps}` | **Draft truncated:** `{r.any_draft_truncated}` | "
                f"**Clean drafts:** `{r.clean_drafts}` | **Final TBD:** `{r.final_has_tbd}` | "
                f"**Plan scaffold:** `{r.has_plan_scaffolding_final}` | **Math (`math-verify`):** `{r.answer_match}`  ",
                f"**Meta-talk:** draft-awareness=`{r.draft_awareness_hits}`, harness=`{r.harness_meta_talk_hits}` (`{r.harness_meta_talk_matches}`) | "
                f"**SFT valid:** `{r.sft_valid}` (`{r.reject_reasons}`)",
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
                cut_info = f", cut={seg['cut_label']}" if seg.get("cut_label") else ""
                lines.extend(
                    [
                        f"#### `<think>` Step {seg['step']} *(tokens={seg['tokens']}, budget={seg['budget']}, finish={seg['finish_reason']}, stop={seg['stop_reason']}{cut_info})*",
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
                cap_flag = " [CAPPED]" if seg.get("drafter_think_capped") else ""
                think_note = f", drafter_think={seg['drafter_think_tokens']}tok{cap_flag}" if seg.get("drafter_think_tokens") else ""
                lines.extend(
                    [
                        f"#### `<draft>` v{seg['version']} *(step={seg['step']}, trigger={seg['trigger']}, {seg['words']} words, {rev_label}{leak_note}{think_note})*",
                        "",
                        "> " + seg["text"].replace("\n", "\n> "),
                        "",
                        f"`{seg['sync_tag']}`",
                        "",
                    ]
                )
                if seg.get("drafter_think"):
                    lines.extend(
                        [
                            "<details>",
                            f"<summary>Drafter private &lt;think&gt; (v{seg['version']}, {seg['drafter_think_tokens']} tok)</summary>",
                            "",
                            "```text",
                            seg["drafter_think"],
                            "```",
                            "",
                            "</details>",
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
