r"""Stage-1 pure-outcome GRPO on live `<draft>` -> `<file_sync>` rollouts via TRL + vLLM.

High-level workflow (see `main()`):
1. Parse CLI config and resolve default sampling (`temperature`, `top_p`, `top_k`) from the model's
   `generation_config.json` unless explicitly overridden.
2. Build DeepMath-103K (`difficulty in [3.5, 5.5]`) training prompts strictly disjoint from the
   500 held-out validation problems (and the 20k SFT pool), plus a held-out periodic eval subset.
3. Launch TRL `GRPOTrainer` with colocated vLLM (`vllm_enable_sleep_mode=True`), custom multi-turn
   `<file_sync>` rollouts (`env_mask=0` on `<file_sync>` tokens), pure-outcome `math_verify` reward
   (`draft_only` or `draft_or_post`), and live collapse diagnostics logged every step to W&B.
4. Save `run_config.json`, `rl_dataset_manifest.json`, periodic checkpoints, periodic eval rollouts
   (compatible with `utils/draft_faith/audit_faithfulness.py`), and `final/`.

Commands (run from repository root on 2 free GPUs, e.g. GPUs 2 and 3):

1. Option A (`draft_only`: score final synced response.txt only) on SFT-500:
    CUDA_VISIBLE_DEVICES=2,3 uv run accelerate launch --num_processes 2 --mixed_precision bf16 -m expts.grpo.train \
        --model_name /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/final \
        --reward_mode draft_only \
        --use_system_prompt true \
        --run_name MiniCPM5-2B-GRPO-sft500-draft_only

2. Option B (`draft_or_post`: fallback to post-</think> text when 0 drafts) on SFT-500:
    CUDA_VISIBLE_DEVICES=2,3 uv run accelerate launch --num_processes 2 --mixed_precision bf16 -m expts.grpo.train \
        --model_name /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/final \
        --reward_mode draft_or_post \
        --use_system_prompt true \
        --run_name MiniCPM5-2B-GRPO-sft500-draft_or_post

3. Prompt-free cold-start (`SFT-no-sysprompt`, Option A or B):
    CUDA_VISIBLE_DEVICES=2,3 uv run accelerate launch --num_processes 2 --mixed_precision bf16 -m expts.grpo.train \
        --model_name /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-no-sysprompt/final \
        --reward_mode draft_only \
        --use_system_prompt false \
        --run_name MiniCPM5-2B-GRPO-nosys-draft_only

4. Single-GPU variant (e.g. GPU 2 only; keeps 64 completions/step = 8 prompts x 8 rollouts):
    CUDA_VISIBLE_DEVICES=2 uv run python -m expts.grpo.train \
        --model_name /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/final \
        --reward_mode draft_only \
        --use_system_prompt true \
        --run_name MiniCPM5-2B-GRPO-sft500-draft_only-1gpu
"""

from __future__ import annotations

from dataclasses import asdict
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil

from transformers import AutoTokenizer, set_seed
from transformers.trainer_utils import get_last_checkpoint
from trl import GRPOTrainer

from .config import DataConfig, RolloutConfig, RunConfig, TrainingConfig, parse_config
from .data import load_rl_datasets
from .rewards import make_outcome_reward_func
from .rollout import make_stage1_rollout_func
from utils.optim import build_kahan_adamw


class KahanGRPOTrainer(GRPOTrainer):
    """`GRPOTrainer` using `KahanAdamW` so `lr=1e-6` updates do not underflow in `bfloat16`."""

    def create_optimizer(self):
        if self.optimizer is None:
            self.optimizer = build_kahan_adamw(self, self.model)
        return self.optimizer


def package_versions() -> dict[str, str]:
    """Capture key library versions alongside `run_config.json` for reproducibility."""
    names = ["trl", "vllm", "transformers", "torch", "datasets", "accelerate"]
    return {name: version(name) for name in names}


def train(
    run: RunConfig,
    data_config: DataConfig,
    rollout_config: RolloutConfig,
    args: TrainingConfig,
) -> None:
    """Run Stage-1 pure-outcome GRPO and save metadata, periodic eval traces, and checkpoints."""
    set_seed(args.seed)
    output_dir = Path(args.output_dir)

    # 1. Resolve checkpoint resume state and guard against overwriting an existing run.
    checkpoint = args.resume_from_checkpoint
    if checkpoint is True:
        checkpoint = get_last_checkpoint(str(output_dir)) if output_dir.exists() else None
        if checkpoint is None:
            raise ValueError(f"No checkpoint found in {output_dir}")
    if not checkpoint and (output_dir / "run_config.json").exists():
        raise FileExistsError(f"Run already exists: {output_dir}. Resume or choose a new --output_dir.")

    # 2. Load tokenizer and build disjoint DeepMath-103K train + held-out eval prompt datasets.
    tokenizer = AutoTokenizer.from_pretrained(run.model_name)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    train_dataset, eval_dataset, manifest, data_metadata = load_rl_datasets(data_config)

    config = {
        **asdict(run),
        "method": "grpo",
        "optimizer_impl": "kahan_adamw",
        "data": data_metadata,
        "rollout": asdict(rollout_config),
        "training": args.to_dict(),
        "versions": package_versions(),
    }

    # 3. Wire W&B project/entity via env vars before Trainer initializes its WandbCallback.
    if args.report_to and "wandb" in args.report_to:
        os.environ.setdefault("WANDB_PROJECT", run.wandb_project)
        os.environ.setdefault("WANDB_ENTITY", run.wandb_entity)
        os.environ.setdefault("WANDB_DIR", str(output_dir))

    # 4. Build live Stage-1 `<file_sync>` rollout_func and pure-outcome reward + collapse logger.
    trainer_ref: dict[str, GRPOTrainer] = {}
    eval_dump_dir = (output_dir / "eval_rollouts") if rollout_config.save_eval_rollouts else None

    rollout_func = make_stage1_rollout_func(
        max_drafts=rollout_config.max_drafts,
        mask_file_sync=rollout_config.mask_file_sync,
    )
    reward_func = make_outcome_reward_func(
        reward_mode=rollout_config.reward_mode,
        eval_dump_dir=eval_dump_dir,
        get_mode=lambda: "train" if trainer_ref["t"].model.training else "eval",
        get_process_index=lambda: trainer_ref["t"].accelerator.process_index,
    )

    # Silence TRL's experimental rollout_func warning once we intentionally rely on it.
    os.environ.setdefault("TRL_EXPERIMENTAL_SILENCE", "1")
    trainer = KahanGRPOTrainer(
        model=run.model_name,
        reward_funcs=reward_func,
        args=args,
        train_dataset=train_dataset,
        eval_dataset=eval_dataset,
        processing_class=tokenizer,
        rollout_func=rollout_func,
    )
    trainer_ref["t"] = trainer

    # 5. Persist run metadata on main process, train, and save final checkpoint + tokenizer.
    if trainer.accelerator.is_main_process:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "rl_dataset_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        shutil.copy2(data_config.split_manifest, output_dir / "split_manifest.json")
        (output_dir / "run_config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    trainer.train(resume_from_checkpoint=checkpoint)

    final_dir = output_dir / "final"
    trainer.save_model(str(final_dir))
    if trainer.accelerator.is_main_process:
        tokenizer.save_pretrained(str(final_dir))


def main() -> None:
    """Parse configuration and launch Stage-1 outcome GRPO training."""
    train(*parse_config())


if __name__ == "__main__":
    main()
