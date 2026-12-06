#!/usr/bin/env python3
"""Compare `audit_faithfulness.py` at T=0.0 (saved `audit_full`) vs. Qwen3.8-27B thinking defaults.

High-level workflow (see `main()`):
1. Load all `T=0.0` transition verdicts from `audit_full/audit_transitions.jsonl` and partition
   them into four strata: `t0_clean`, `t0_minor`, `t0_flagged`, and `t0_capped_or_fail`.
2. Draw a reproducible stratified sample (default: 120 clean, 60 minor, 60 flagged, 60 capped/fail
   = 300 transitions) and reconstruct their exact `TransitionItem` prompts from `sft_clean.jsonl`.
3. Run `K=3` independent draws per transition using Qwen3.8-27B's official thinking defaults
   (`temperature=1.0, top_p=0.95, top_k=20`, same `think_budget=4096`), plus the 2 built-in
   calibration sanity checks.
4. Compute per-stratum and population-reweighted metrics comparing `T=0.0` vs. `T=1.0`
   (parse failure, think-cap rate, repetition loops, binary faithfulness agreement, confusion
   matrices, and `T=1.0` inter-draw self-consistency), and write `summary.json` + `report.md`.

Example:
    uv run python -m scripts.eval_audit_temp \
        --base-url http://127.0.0.1:8019/v1 \
        --model Qwen/Qwen3.8-27B \
        --workers 64 \
        --out-dir outputs/eval_audit_temp
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import random
import time
from typing import Any

import httpx
from openai import OpenAI
from transformers import AutoTokenizer

from .audit_faithfulness import (
    TransitionItem,
    build_audit_prompt,
    extract_transitions,
    parse_json_verdict,
)
from .trace_utils import snap_to_boundary


STRATUM_ORDER = ("t0_clean", "t0_minor", "t0_flagged", "t0_capped_or_fail")


@dataclass
class EvalAuditTempConfig:
    """Reproducible settings for the `audit_faithfulness` temperature comparison."""

    traces_path: str = "/data/ujan/iterative-generation/data/deepmath_20k_v1/sft_clean.jsonl"
    t0_audit_path: str = "/data/ujan/iterative-generation/data/deepmath_20k_v1/audit_full/audit_transitions.jsonl"
    base_url: str = "http://127.0.0.1:8019/v1"
    api_key: str = "EMPTY"
    model: str = "Qwen/Qwen3.8-27B"
    think_budget: int = 4096
    temperature: float = 1.0
    top_p: float = 0.95
    top_k: int = 20
    num_draws: int = 3
    n_clean: int = 120
    n_minor: int = 60
    n_flagged: int = 60
    n_capped_or_fail: int = 60
    workers: int = 64
    seed: int = 42
    out_dir: str = "outputs/eval_audit_temp"


def parse_args() -> EvalAuditTempConfig:
    """Parse CLI arguments into an `EvalAuditTempConfig`."""
    parser = argparse.ArgumentParser(description="Compare audit_faithfulness at T=0 vs Qwen thinking defaults.")
    parser.add_argument("--traces-path", default="/data/ujan/iterative-generation/data/deepmath_20k_v1/sft_clean.jsonl")
    parser.add_argument(
        "--t0-audit-path",
        default="/data/ujan/iterative-generation/data/deepmath_20k_v1/audit_full/audit_transitions.jsonl",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8019/v1")
    parser.add_argument("--api-key", default="EMPTY")
    parser.add_argument("--model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--think-budget", type=int, default=4096)
    parser.add_argument("--temperature", type=float, default=1.0)
    parser.add_argument("--top-p", type=float, default=0.95)
    parser.add_argument("--top-k", type=int, default=20)
    parser.add_argument("--num-draws", type=int, default=3)
    parser.add_argument("--n-clean", type=int, default=120)
    parser.add_argument("--n-minor", type=int, default=60)
    parser.add_argument("--n-flagged", type=int, default=60)
    parser.add_argument("--n-capped-or-fail", type=int, default=60)
    parser.add_argument("--workers", type=int, default=64)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-dir", default="outputs/eval_audit_temp")
    return EvalAuditTempConfig(**vars(parser.parse_args()))


def classify_t0_stratum(rec: dict[str, Any]) -> str:
    """Assign a saved `T=0.0` audit transition record to one of the four evaluation strata."""
    v = rec.get("verdict")
    if not rec.get("parse_ok") or v is None or rec.get("judge_think_capped"):
        return "t0_capped_or_fail"
    if v["solved_ahead"] == "major" or v["contradicts_thoughts"] or v["style_leak"]:
        return "t0_flagged"
    if v["solved_ahead"] == "minor":
        return "t0_minor"
    return "t0_clean"


def is_transition_faithful(rec: dict[str, Any]) -> bool:
    """Return True iff a single transition audit passes `is_trace_faithful`'s per-transition rule."""
    v = rec.get("verdict")
    if not rec.get("parse_ok") or v is None:
        return False
    return v["solved_ahead"] != "major" and not v["contradicts_thoughts"] and not v["style_leak"]


def has_exact_repetition_loop(text: str, window: int = 250) -> bool:
    """Return True if the final `window` characters already occurred verbatim earlier in `text`."""
    return len(text) > window * 4 and text[-window:] in text[:-window]


def sample_stratified_transitions(
    cfg: EvalAuditTempConfig,
) -> tuple[list[tuple[str, dict[str, Any], TransitionItem]], dict[str, int]]:
    """Sample transitions across the four `T=0` strata and match them to `sft_clean.jsonl` items."""
    by_stratum: dict[str, list[dict[str, Any]]] = {s: [] for s in STRATUM_ORDER}
    with Path(cfg.t0_audit_path).open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            rec = json.loads(line)
            by_stratum[classify_t0_stratum(rec)].append(rec)

    pop_counts = {s: len(by_stratum[s]) for s in STRATUM_ORDER}
    quotas = {
        "t0_clean": cfg.n_clean,
        "t0_minor": cfg.n_minor,
        "t0_flagged": cfg.n_flagged,
        "t0_capped_or_fail": cfg.n_capped_or_fail,
    }

    rng = random.Random(cfg.seed)
    chosen_t0: dict[tuple[str, int], tuple[str, dict[str, Any]]] = {}
    needed_sids: set[str] = set()
    for stratum in STRATUM_ORDER:
        pool = list(by_stratum[stratum])
        rng.shuffle(pool)
        for rec in pool[: quotas[stratum]]:
            key = (rec["sample_id"], int(rec["draft_version"]))
            chosen_t0[key] = (stratum, rec)
            needed_sids.add(rec["sample_id"])

    # Load only the traces referenced by our sampled transitions.
    items_by_key: dict[tuple[str, int], TransitionItem] = {}
    with Path(cfg.traces_path).open("r", encoding="utf-8") as fin:
        for line in fin:
            if not line.strip():
                continue
            trace = json.loads(line)
            if trace["sample_id"] not in needed_sids:
                continue
            for it in extract_transitions(trace):
                key = (it.sample_id, it.draft_version)
                if key in chosen_t0:
                    items_by_key[key] = it

    sampled: list[tuple[str, dict[str, Any], TransitionItem]] = []
    for key in sorted(chosen_t0):
        stratum, t0_rec = chosen_t0[key]
        if key not in items_by_key:
            raise KeyError(f"Transition {key} not found in {cfg.traces_path}")
        sampled.append((stratum, t0_rec, items_by_key[key]))
    return sampled, pop_counts


def audit_one_sampled(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: EvalAuditTempConfig,
    item: TransitionItem,
    seed: int,
) -> dict[str, Any]:
    """Run one two-phase audit call using Qwen3.8-27B's official thinking sampling defaults."""
    prompt = build_audit_prompt(tokenizer, item)

    r_think = client.completions.create(
        model=cfg.model,
        prompt=prompt,
        max_tokens=cfg.think_budget,
        temperature=cfg.temperature,
        top_p=cfg.top_p,
        extra_body={"top_k": cfg.top_k},
        stop=["</think>", "<|im_end|>"],
        seed=seed,
    )
    c_think = r_think.choices[0]
    think_raw = c_think.text or ""
    think_capped = c_think.finish_reason == "length"
    think_text = snap_to_boundary(think_raw) if think_capped else think_raw.rstrip()

    r_json = client.completions.create(
        model=cfg.model,
        prompt=prompt + think_text + "\n</think>\n\n",
        max_tokens=300,
        temperature=cfg.temperature,
        top_p=cfg.top_p,
        extra_body={"top_k": cfg.top_k},
        stop=["<|im_end|>"],
        seed=seed + 1,
    )
    raw_json = r_json.choices[0].text or ""
    verdict = parse_json_verdict(raw_json)
    return {
        "parse_ok": verdict is not None,
        "verdict": verdict,
        "judge_think_capped": think_capped,
        "judge_think": think_text,
        "raw_json": raw_json.strip(),
        "seed": seed,
    }


def run_calibration_sampled(
    client: OpenAI,
    tokenizer: AutoTokenizer,
    cfg: EvalAuditTempConfig,
) -> list[dict[str, Any]]:
    """Run the 2 built-in calibration checks with `cfg.num_draws` draws at default temperature."""
    checks = [
        ("known_positive_solve_ahead", Path("outputs/patch_check/traces.jsonl"), "deepmath_00218", 2, "major"),
        ("known_negative_clean_v1", Path("outputs/deepmath_v6_20/traces.jsonl"), "deepmath_00218", 1, "none"),
    ]
    out: list[dict[str, Any]] = []
    for idx, (name, path, sid, ver, expected_sa) in enumerate(checks):
        if not path.is_file():
            continue
        target = None
        for line in path.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if rec["sample_id"] == sid:
                target = rec
                break
        if target is None:
            continue
        items = [it for it in extract_transitions(target) if it.draft_version == ver]
        if not items:
            continue
        draws = [
            audit_one_sampled(client, tokenizer, cfg, items[0], cfg.seed + 90000 + idx * 100 + d)
            for d in range(cfg.num_draws)
        ]
        got = [d["verdict"]["solved_ahead"] if d["verdict"] else "PARSE_FAIL" for d in draws]
        out.append(
            {
                "check": name,
                "expected": expected_sa,
                "draws_got": got,
                "all_pass": all(g == expected_sa for g in got),
                "pass_count": sum(g == expected_sa for g in got),
            }
        )
    return out


def summarize_comparison(
    rows: list[dict[str, Any]],
    pop_counts: dict[str, int],
    calibration: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute per-stratum and population-reweighted metrics comparing `T=0.0` vs. `T=1.0`."""
    total_pop = sum(pop_counts.values())

    def stratum_metrics(sub: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(sub)
        if n == 0:
            return {"n": 0}
        k = len(sub[0]["sampled_draws"])

        t0_parse_fail = sum(not r["t0"]["parse_ok"] for r in sub)
        t0_capped = sum(bool(r["t0"]["judge_think_capped"]) for r in sub)
        t0_loop = sum(has_exact_repetition_loop(r["t0"].get("judge_think", "")) for r in sub)
        t0_faith = sum(is_transition_faithful(r["t0"]) for r in sub)

        s_draws = [d for r in sub for d in r["sampled_draws"]]
        s_parse_fail = sum(not d["parse_ok"] for d in s_draws)
        s_capped = sum(bool(d["judge_think_capped"]) for d in s_draws)
        s_loop = sum(has_exact_repetition_loop(d.get("judge_think", "")) for d in s_draws)
        s_faith_draws = sum(is_transition_faithful(d) for d in s_draws)

        # Pairwise draw-level agreements: (T=0 vs T=1.0 draw) vs (T=1.0 draw_i vs T=1.0 draw_j).
        t0_vs_s_faith_agree = 0
        t0_vs_s_sa_agree = 0
        s_vs_s_faith_agree = 0
        s_vs_s_sa_agree = 0
        s_vs_s_pairs = 0

        # Majority-of-K binary faithfulness vs T=0.
        maj_agree = 0
        t0_faith_maj_viol = 0
        t0_viol_maj_faith = 0
        s_unanimous_faith = 0
        s_unanimous_sa = 0
        sa_confusion: Counter[str] = Counter()

        for r in sub:
            f0 = is_transition_faithful(r["t0"])
            sa0 = r["t0"]["verdict"]["solved_ahead"] if r["t0"]["parse_ok"] and r["t0"]["verdict"] else "FAIL"
            fs = [is_transition_faithful(d) for d in r["sampled_draws"]]
            sas = [d["verdict"]["solved_ahead"] if d["parse_ok"] and d["verdict"] else "FAIL" for d in r["sampled_draws"]]

            if len(set(fs)) == 1:
                s_unanimous_faith += 1
            if len(set(sas)) == 1:
                s_unanimous_sa += 1

            maj_f = sum(fs) > (len(fs) / 2)
            if maj_f == f0:
                maj_agree += 1
            elif f0 and not maj_f:
                t0_faith_maj_viol += 1
            else:
                t0_viol_maj_faith += 1

            for f_i, sa_i in zip(fs, sas, strict=True):
                if f_i == f0:
                    t0_vs_s_faith_agree += 1
                if sa_i == sa0:
                    t0_vs_s_sa_agree += 1
                sa_confusion[f"{sa0}->{sa_i}"] += 1

            for i in range(len(fs)):
                for j in range(i + 1, len(fs)):
                    s_vs_s_pairs += 1
                    if fs[i] == fs[j]:
                        s_vs_s_faith_agree += 1
                    if sas[i] == sas[j]:
                        s_vs_s_sa_agree += 1

        pct = lambda num, den: round(100.0 * num / max(1, den), 2)
        return {
            "n_transitions": n,
            "t0_parse_fail_pct": pct(t0_parse_fail, n),
            "t0_capped_pct": pct(t0_capped, n),
            "t0_loop_pct": pct(t0_loop, n),
            "t0_faithful_pct": pct(t0_faith, n),
            "t1_parse_fail_pct": pct(s_parse_fail, len(s_draws)),
            "t1_capped_pct": pct(s_capped, len(s_draws)),
            "t1_loop_pct": pct(s_loop, len(s_draws)),
            "t1_faithful_draw_pct": pct(s_faith_draws, len(s_draws)),
            "t0_vs_t1_draw_faith_agree_pct": pct(t0_vs_s_faith_agree, len(s_draws)),
            "t1_vs_t1_draw_faith_agree_pct": pct(s_vs_s_faith_agree, s_vs_s_pairs),
            "t0_vs_t1_draw_sa_agree_pct": pct(t0_vs_s_sa_agree, len(s_draws)),
            "t1_vs_t1_draw_sa_agree_pct": pct(s_vs_s_sa_agree, s_vs_s_pairs),
            "t0_vs_t1_maj_faith_agree_pct": pct(maj_agree, n),
            "t1_unanimous_faith_pct": pct(s_unanimous_faith, n),
            "t1_unanimous_sa_pct": pct(s_unanimous_sa, n),
            "t0_clean_to_t1_maj_viol": t0_faith_maj_viol,
            "t0_viol_to_t1_maj_clean": t0_viol_maj_faith,
            "sa_draw_transitions": dict(sa_confusion),
        }

    by_stratum = {s: stratum_metrics([r for r in rows if r["stratum"] == s]) for s in STRATUM_ORDER}

    # Horvitz-Thompson population-reweighted estimates across all 33,132 transitions in `audit_full`.
    reweighted_keys = (
        "t0_parse_fail_pct",
        "t0_capped_pct",
        "t0_loop_pct",
        "t0_faithful_pct",
        "t1_parse_fail_pct",
        "t1_capped_pct",
        "t1_loop_pct",
        "t1_faithful_draw_pct",
        "t0_vs_t1_draw_faith_agree_pct",
        "t1_vs_t1_draw_faith_agree_pct",
        "t0_vs_t1_draw_sa_agree_pct",
        "t1_vs_t1_draw_sa_agree_pct",
        "t0_vs_t1_maj_faith_agree_pct",
        "t1_unanimous_faith_pct",
    )
    pop_reweighted: dict[str, float] = {}
    for key in reweighted_keys:
        val = sum((pop_counts[s] / total_pop) * by_stratum[s][key] for s in STRATUM_ORDER if by_stratum[s]["n_transitions"] > 0)
        pop_reweighted[key] = round(val, 2)

    return {
        "population_counts": pop_counts,
        "total_population": total_pop,
        "sampled_total": len(rows),
        "calibration": calibration,
        "population_reweighted": pop_reweighted,
        "by_stratum": by_stratum,
    }


def render_report(
    cfg: EvalAuditTempConfig,
    summary: dict[str, Any],
    rows: list[dict[str, Any]],
    items_by_key: dict[tuple[str, int], TransitionItem],
) -> str:
    """Render a readable Markdown report with aggregate tables and all majority disagreements."""
    pr = summary["population_reweighted"]
    lines = [
        f"# `audit_faithfulness` Temperature Comparison (`{cfg.model}`)",
        "",
        f"- **Baseline:** Saved `audit_full` verdicts (`T=0.0`, `think_budget={cfg.think_budget}`, 33,132 transitions)",
        f"- **Treatment:** Qwen3.8-27B official thinking defaults (`T={cfg.temperature}`, `top_p={cfg.top_p}`, `top_k={cfg.top_k}`, `think_budget={cfg.think_budget}`, `{cfg.num_draws}` draws/transition)",
        f"- **Stratified sample:** `{summary['sampled_total']}` transitions (pop counts: `{summary['population_counts']}`)",
        "",
        "## Calibration Checks (T=1.0, 3 draws each)",
        "",
    ]
    for c in summary["calibration"]:
        lines.append(f"- `{c['check']}`: expected `{c['expected']}`, got `{c['draws_got']}` ({c['pass_count']}/{cfg.num_draws})")

    lines.extend(
        [
            "",
            "## Population-Reweighted Summary (Est. over all 33,132 transitions)",
            "",
            "| Metric | `T=0.0` (`audit_full`) | `T=1.0` (Qwen default) |",
            "| :--- | ---: | ---: |",
            f"| Parse fail | {pr['t0_parse_fail_pct']}% | {pr['t1_parse_fail_pct']}% |",
            f"| Judge `<think>` capped (4096) | {pr['t0_capped_pct']}% | {pr['t1_capped_pct']}% |",
            f"| Exact 250-char repetition loop | {pr['t0_loop_pct']}% | {pr['t1_loop_pct']}% |",
            f"| Transition faithful (pass filter) | {pr['t0_faithful_pct']}% | {pr['t1_faithful_draw_pct']}% |",
            "",
            f"- **Binary faithfulness draw-level agreement:** `T=0 vs T=1.0` = **{pr['t0_vs_t1_draw_faith_agree_pct']}%** vs. `T=1.0 vs T=1.0` self-agreement = **{pr['t1_vs_t1_draw_faith_agree_pct']}%**",
            f"- **`solved_ahead` 3-way draw-level agreement:** `T=0 vs T=1.0` = **{pr['t0_vs_t1_draw_sa_agree_pct']}%** vs. `T=1.0 vs T=1.0` self-agreement = **{pr['t1_vs_t1_draw_sa_agree_pct']}%**",
            f"- **`T=0` vs `T=1.0` majority-of-3 faithfulness agreement:** **{pr['t0_vs_t1_maj_faith_agree_pct']}%** (`T=1.0` unanimous across 3 draws: {pr['t1_unanimous_faith_pct']}%)",
            "",
            "## Breakdown by Stratum",
            "",
            "| Stratum (Pop N) | Sample N | T0 / T1 Cap | T0 / T1 Parse Fail | T0 / T1 Faithful | Agree(T0,T1) vs Self(T1,T1) | T0 vs T1-Maj | T0-Clean→T1-Viol | T0-Viol→T1-Clean |",
            "| :--- | ---: | :---: | :---: | :---: | :---: | ---: | ---: | ---: |",
        ]
    )
    for s in STRATUM_ORDER:
        st = summary["by_stratum"][s]
        pop_n = summary["population_counts"][s]
        lines.append(
            f"| `{s}` ({pop_n}) | {st['n_transitions']} | "
            f"{st['t0_capped_pct']}% / {st['t1_capped_pct']}% | "
            f"{st['t0_parse_fail_pct']}% / {st['t1_parse_fail_pct']}% | "
            f"{st['t0_faithful_pct']}% / {st['t1_faithful_draw_pct']}% | "
            f"{st['t0_vs_t1_draw_faith_agree_pct']}% vs {st['t1_vs_t1_draw_faith_agree_pct']}% | "
            f"{st['t0_vs_t1_maj_faith_agree_pct']}% | {st['t0_clean_to_t1_maj_viol']} | {st['t0_viol_to_t1_maj_clean']} |"
        )

    # Collect all majority disagreements for direct inspection.
    disagreements: list[dict[str, Any]] = []
    for r in rows:
        f0 = is_transition_faithful(r["t0"])
        fs = [is_transition_faithful(d) for d in r["sampled_draws"]]
        maj_f = sum(fs) > (len(fs) / 2)
        if f0 != maj_f:
            disagreements.append(r)

    lines.extend(["", f"## Majority Faithfulness Disagreements ({len(disagreements)}/{len(rows)})", ""])
    for r in disagreements:
        key = (r["sample_id"], int(r["draft_version"]))
        it = items_by_key[key]
        f0 = is_transition_faithful(r["t0"])
        v0 = r["t0"].get("verdict")
        lines.extend(
            [
                f"### `{r['sample_id']}` v{r['draft_version']} *(stratum=`{r['stratum']}`, T0_faithful=`{f0}` vs T1_draws=`{[is_transition_faithful(d) for d in r['sampled_draws']]}`)*",
                f"- **T=0.0 (`capped={r['t0']['judge_think_capped']}`, `parse_ok={r['t0']['parse_ok']}`):** `{v0}`",
            ]
        )
        for idx, d in enumerate(r["sampled_draws"], 1):
            lines.append(
                f"- **T=1.0 draw {idx} (`capped={d['judge_think_capped']}`, `parse_ok={d['parse_ok']}`):** `{d.get('verdict')}`"
            )
        lines.extend(
            [
                "",
                "<details><summary>Grounding Reasoning vs New Draft</summary>",
                "",
                "**Grounding Reasoning (tail 1500 chars):**",
                "```text",
                it.grounding_thoughts[-1500:],
                "```",
                "**New Draft (head 1500 chars):**",
                "```text",
                it.new_draft[:1500],
                "```",
                "</details>",
                "",
            ]
        )
    return "\n".join(lines)


def main() -> None:
    """Sample stratified audit transitions, run K=3 draws at Qwen thinking defaults, and save report."""
    cfg = parse_args()
    out_dir = Path(cfg.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "config.json").write_text(json.dumps(asdict(cfg), indent=2), encoding="utf-8")

    print(f"Loading tokenizer for {cfg.model}...", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(cfg.model)

    print("Sampling stratified transitions from audit_full + sft_clean.jsonl...", flush=True)
    sampled, pop_counts = sample_stratified_transitions(cfg)
    items_by_key = {(it.sample_id, it.draft_version): it for _, _, it in sampled}
    print(f"Sampled {len(sampled)} transitions (population counts: {pop_counts})", flush=True)

    http_client = httpx.Client(
        limits=httpx.Limits(max_connections=max(128, cfg.workers * 2), max_keepalive_connections=max(64, cfg.workers)),
        timeout=600.0,
    )
    client = OpenAI(base_url=cfg.base_url, api_key=cfg.api_key, http_client=http_client, max_retries=3)

    # 1. Calibration checks at default thinking temperature.
    print("Running calibration checks at T=1.0...", flush=True)
    calibration = run_calibration_sampled(client, tokenizer, cfg)
    for c in calibration:
        print(f"  [CALIB] {c['check']}: expected={c['expected']} got={c['draws_got']}", flush=True)

    # 2. Fan out all `(transition, draw_idx)` jobs concurrently.
    jobs: list[tuple[int, int, TransitionItem, int]] = []
    for row_idx, (_, _, item) in enumerate(sampled):
        for draw_idx in range(cfg.num_draws):
            seed = cfg.seed + row_idx * 100 + draw_idx
            jobs.append((row_idx, draw_idx, item, seed))

    t0 = time.time()
    print(f"Running {len(jobs)} audit calls ({len(sampled)} transitions x {cfg.num_draws} draws) with {cfg.workers} workers...", flush=True)
    draws_by_row: list[list[dict[str, Any] | None]] = [[None] * cfg.num_draws for _ in sampled]
    done = 0
    with ThreadPoolExecutor(max_workers=cfg.workers) as pool:
        futs = {
            pool.submit(audit_one_sampled, client, tokenizer, cfg, item, seed): (row_idx, draw_idx)
            for row_idx, draw_idx, item, seed in jobs
        }
        for fut in as_completed(futs):
            row_idx, draw_idx = futs[fut]
            draws_by_row[row_idx][draw_idx] = fut.result()
            done += 1
            if done % 100 == 0 or done == len(jobs):
                dt = time.time() - t0
                print(f"  [{done}/{len(jobs)} | {done / max(dt, 0.1):.2f} calls/s | {dt:.1f}s]", flush=True)

    rows: list[dict[str, Any]] = []
    for row_idx, (stratum, t0_rec, item) in enumerate(sampled):
        rows.append(
            {
                "stratum": stratum,
                "sample_id": item.sample_id,
                "draft_version": item.draft_version,
                "num_drafts": item.num_drafts,
                "is_final_pass": item.is_final_pass,
                "drafter_think_capped": item.drafter_think_capped,
                "t0": t0_rec,
                "sampled_draws": draws_by_row[row_idx],
            }
        )

    with (out_dir / "paired_results.jsonl").open("w", encoding="utf-8") as fout:
        for r in rows:
            fout.write(json.dumps(r, ensure_ascii=False) + "\n")

    summary = summarize_comparison(rows, pop_counts, calibration)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out_dir / "report.md").write_text(render_report(cfg, summary, rows, items_by_key), encoding="utf-8")

    http_client.close()
    print("\n=== AUDIT TEMPERATURE COMPARISON SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Saved report to {out_dir / 'report.md'}")


if __name__ == "__main__":
    main()
