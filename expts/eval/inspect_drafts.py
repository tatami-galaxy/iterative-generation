"""Run a drafting checkpoint on DeepMath and replace outputs/deepmath_drafts.md.

From the repository root, select a free GPU and run
    CUDA_VISIBLE_DEVICES=3 uv run python -m expts.eval.inspect_drafts
    CUDA_VISIBLE_DEVICES=3 uv run python -m expts.eval.inspect_drafts --model-dir /path/to/run/final --num-samples 5
"""

import argparse
from pathlib import Path
import re
from typing import Any

from expts.sft.eval import EvalConfig, evaluate, resolve_paths
from utils.draft_faith.audit_faithfulness import SYNCED_DRAFT_END_RE
from utils.trace_utils import find_draft_open


DEFAULT_MODEL = (
    "/data/ujan/iterative-generation/runs/ppo/"
    "MiniCPM5-2B-SFT-kahan-PPO-nosys-draft_only-kahan/final"
)
REPORT = Path(__file__).resolve().parents[2] / "outputs" / "deepmath_drafts.md"


def parse_config() -> EvalConfig:
    """Use the checkpoint's validation split and prompt settings with a 32k generation budget."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model-dir", default=DEFAULT_MODEL, help="Checkpoint directory containing model weights.")
    parser.add_argument("--num-samples", type=int, default=20, help="First N validation problems in manifest order.")
    parser.add_argument("--max-total-tokens", type=int, default=32768, help="Generation budget per problem.")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--data-path", default="", help="Optional DeepMath JSONL override.")
    parser.add_argument("--split-manifest", default="", help="Optional validation split override.")
    args = parser.parse_args()
    if args.num_samples < 1:
        parser.error("--num-samples must be positive.")
    if args.max_total_tokens < 1:
        parser.error("--max-total-tokens must be positive.")
    # Reserve the same 8k of extra context for the prompt and environment syncs as in the 16k run.
    return resolve_paths(EvalConfig(**vars(args), max_model_len=args.max_total_tokens + 8192))


def text_block(text: str) -> str:
    """Keep LaTeX, XML tags and any Markdown fences in the model output literal."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def render_trace(record: dict[str, Any]) -> str:
    """Show each synced draft in order, keeping all intervening and trailing text expandable."""
    trace = record["assistant_trace"]
    drafts = record["drafts"]
    sections = []
    cursor = 0
    for sync in SYNCED_DRAFT_END_RE.finditer(trace):
        version = int(sync.group(1))
        start = find_draft_open(trace, sync.start())
        if start < cursor or not 1 <= version <= len(drafts):
            continue
        draft = drafts[version - 1]
        if trace[start + len("<draft>") : sync.start()].strip() != draft["content"]:
            continue

        reasoning = trace[cursor:start].strip()
        if reasoning:
            sections.extend([
                f"<details>\n<summary>Reasoning before draft {version}</summary>",
                text_block(reasoning),
                "</details>",
            ])
        label = " · scored" if version == len(drafts) else ""
        sections.append(f"### Draft {version} · {draft['words']} words{label}")
        sections.append(text_block(trace[start:sync.end()]))
        cursor = sync.end()

    # A budget stop can leave substantial reasoning or a partial draft after the last sync.
    tail = trace[cursor:].strip()
    if tail:
        label = "After the last draft" if cursor else "Full response"
        sections.extend([f"<details>\n<summary>{label}</summary>", text_block(tail), "</details>"])
    return "\n\n".join(sections)


def render_report(summary: dict[str, Any], records: list[dict[str, Any]]) -> str:
    """Link the accuracy table to the full question, reference answer and rollout for each sample."""
    cfg = summary["config"]
    model = Path(cfg["model_dir"])
    correct = summary["math_pass_on_draft"]
    lines = [
        "# DeepMath draft inspection",
        "",
        f"**Model** `{model.parent.name}/{model.name}`  ",
        f"**Accuracy** {correct}/{len(records)} ({summary['math_pass_on_draft_pct']}%)",
        "",
        f"Seed {cfg['seed']} · Temperature {cfg['temperature']} · Top-p {cfg['top_p']} · "
        f"Token budget {cfg['max_total_tokens']:,} · System prompt {'on' if cfg['use_system_prompt'] else 'off'}",
        "",
        f"Validation split `{cfg['split_manifest']}`",
        "",
        "Expand the reasoning sections to see what the model wrote between drafts. "
        "The environment inserts each `<file_sync>`. Only the last synced draft is scored.",
        "",
        "| Sample | Result | Stop | Draft words | Generated tokens |",
        "| --- | --- | --- | --- | ---: |",
    ]
    samples = []
    for i, record in enumerate(records, 1):
        result = "Correct" if record["math_on_draft"] else "Incorrect"
        stop = "Budget" if record["hit_budget"] else ("Done" if record["clean_done"] else "Incomplete")
        words = " → ".join(map(str, record["draft_word_traj"])) or "None"
        lines.append(
            f"| [{record['sample_id']}](#sample-{i}) | {result} | {stop} | {words} | {record['total_gen_tokens']:,} |"
        )
        samples.extend([
            f"## Sample {i}",
            f"`{record['sample_id']}` · **{result}** · {stop}",
            "**Question**",
            text_block(record["question"]),
            "**Reference answer**",
            text_block(record["ground_truth"]),
            render_trace(record),
            "[Back to summary](#deepmath-draft-inspection)",
        ])
    return "\n".join(lines) + "\n\n" + "\n\n".join(samples) + "\n"


def main() -> None:
    """Generate and score the samples, then replace the single inspection report."""
    cfg = parse_config()
    summary, records = evaluate(cfg)
    report = render_report(summary, records)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(report, encoding="utf-8")
    print(f"Accuracy {summary['math_pass_on_draft']}/{len(records)} ({summary['math_pass_on_draft_pct']}%)")
    print(f"Saved {REPORT}")


if __name__ == "__main__":
    main()
