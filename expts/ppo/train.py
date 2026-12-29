r"""Stage-1 pure-outcome PPO with a separate critic on live `<draft>` -> `<file_sync>` rollouts.

High-level workflow (see `main()`):
1. Parse CLI config and resolve default sampling (`temperature`, `top_p`, `top_k`) from the model's
   `generation_config.json` unless explicitly overridden.
2. Build DeepMath-103K (`difficulty in [3.5, 5.5]`) training prompts strictly disjoint from the
   500 held-out validation problems (and the 20k SFT pool), plus a held-out periodic eval subset.
3. Initialize a separate `AutoModelForSequenceClassification` critic alongside the policy and launch
   `PPOTrainer` (colocated vLLM with sleep mode, live `<file_sync>` rollouts with `env_mask=0`,
   pure-outcome `math_verify` reward, and live collapse + critic diagnostics on W&B).
4. Save `run_config.json`, `rl_dataset_manifest.json`, `split_manifest.json`, periodic checkpoints
   (with `value_model.pt`), periodic `eval_rollouts/`, and policy+tokenizer to `final/`.

Commands (run from repository root on 1 free GPU, or 2 GPUs for larger models like 4B where
Actor + vLLM run on GPU 0 and the separate Critic auto-places on GPU 1):

1. Option A (`draft_only`: score final synced response.txt only) on SFT-500:
    CUDA_VISIBLE_DEVICES=2 uv run python -m expts.ppo.train \
        --model_name /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/final \
        --reward_mode draft_only \
        --use_system_prompt true \
        --run_name MiniCPM5-2B-PPO-sft500-draft_only

2. Option B (`draft_or_post`: fallback to post-</think> text when 0 drafts) on SFT-500:
    CUDA_VISIBLE_DEVICES=3 uv run python -m expts.ppo.train \
        --model_name /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/final \
        --reward_mode draft_or_post \
        --use_system_prompt true \
        --run_name MiniCPM5-2B-PPO-sft500-draft_or_post

3. Prompt-free cold-start (`SFT-no-sysprompt`, Option A or B):
    CUDA_VISIBLE_DEVICES=2 uv run python -m expts.ppo.train \
        --model_name /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-no-sysprompt/final \
        --reward_mode draft_only \
        --use_system_prompt false \
        --run_name MiniCPM5-2B-PPO-nosys-draft_only

4. 2-GPU split placement for 4B models (Actor + vLLM on first GPU, Critic on second GPU):
    CUDA_VISIBLE_DEVICES=1,2 uv run python -m expts.ppo.train \
        --model_name /data/ujan/iterative-generation/runs/sft/Qwen3-4B-muse-open-no-sysprompt-kahan/final \
        --split_manifest /data/ujan/iterative-generation/runs/sft/Qwen3-4B-muse-open-no-sysprompt-kahan/split_manifest.json \
        --val_data_path /data/ujan/iterative-generation/data/deepmath_20k_muse_open_v1/sft_filtered_no_prompt_refs.jsonl \
        --exclude_sft_traces /data/ujan/iterative-generation/data/deepmath_20k_muse_open_v1/traces.jsonl \
        --vllm_gpu_memory_utilization 0.25 \
        --reward_mode draft_only \
        --use_system_prompt false \
        --run_name Qwen3-4B-muse-open-PPO-nosys-draft_only-kahan
"""

from __future__ import annotations

from dataclasses import asdict
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil

from transformers import AutoModelForSequenceClassification, AutoTokenizer, set_seed
from transformers.trainer_utils import get_last_checkpoint

from ..grpo.config import DataConfig, RolloutConfig, RunConfig
from ..grpo.data import load_rl_datasets
from ..grpo.rewards import make_outcome_reward_func
from ..grpo.rollout import make_stage1_rollout_func
from .config import PPOConfig, parse_config
from .trainer import PPOTrainer


def package_versions() -> dict[str, str]:
    """Capture key library versions alongside `run_config.json` for reproducibility."""
    names = ["trl", "vllm", "transformers", "torch", "datasets", "accelerate"]
    return {name: version(name) for name in names}


def validate_resume(checkpoint: str, config: dict) -> None:
    """Verify data identity and core PPO hyperparameters match before resuming."""
    previous = json.loads((Path(checkpoint).parent / "run_config.json").read_text(encoding="utf-8"))
    for key in ("method", "optimizer_impl", "model_name", "data", "rollout"):
        if previous.get(key) != config[key]:
            raise ValueError(f"Cannot resume with changed {key}.")
    for name, old_ver in previous["versions"].items():
        if config["versions"].get(name) != old_ver:
            raise ValueError(f"Cannot resume with changed {name} version.")

    old, new = previous["training"], config["training"]
    fields = (
        "seed",
        "per_device_train_batch_size",
        "gradient_accumulation_steps",
        "generation_batch_size",
        "steps_per_generation",
        "num_generations",
        "num_iterations",
        "learning_rate",
        "critic_learning_rate",
        "lr_scheduler_type",
        "warmup_steps",
        "optim",
        "weight_decay",
        "max_grad_norm",
        "critic_max_grad_norm",
        "critic_warmup_steps",
        "gamma",
        "lam",
        "vf_coef",
        "cliprange_value",
        "whiten_advantages",
        "loss_type",
        "epsilon",
        "epsilon_high",
        "max_completion_length",
        "mask_truncated_completions",
        "temperature",
        "top_p",
        "top_k",
        "bf16",
        "model_init_kwargs",
        "beta",
        "scale_rewards",
    )
    changed = [key for key in fields if old.get(key) != new.get(key)]
    if changed:
        raise ValueError(f"Cannot resume with changed training settings: {', '.join(changed)}")
    if old["max_steps"] != new["max_steps"] and new["lr_scheduler_type"] != "constant":
        raise ValueError("Changing max_steps on resume requires a constant learning-rate schedule.")


def train(
    run: RunConfig,
    data_config: DataConfig,
    rollout_config: RolloutConfig,
    args: PPOConfig,
) -> None:
    """Run Stage-1 pure-outcome PPO and save metadata, periodic eval traces, and checkpoints."""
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
        "method": "ppo",
        "optimizer_impl": "kahan_adamw",
        "data": data_metadata,
        "rollout": asdict(rollout_config),
        "training": args.to_dict(),
        "versions": package_versions(),
    }
    if checkpoint:
        validate_resume(checkpoint, config)

    # 3. Wire W&B project/entity via env vars before Trainer initializes its WandbCallback.
    if args.report_to and "wandb" in args.report_to:
        os.environ.setdefault("WANDB_PROJECT", run.wandb_project)
        os.environ.setdefault("WANDB_ENTITY", run.wandb_entity)
        os.environ.setdefault("WANDB_DIR", str(output_dir))

    # 4. Initialize separate critic initialized from the same SFT policy backbone.
    value_model = AutoModelForSequenceClassification.from_pretrained(
        run.model_name,
        num_labels=1,
        **args.model_init_kwargs,
    )
    value_model.config.pad_token_id = tokenizer.pad_token_id

    # 5. Build live Stage-1 `<file_sync>` rollout_func and pure-outcome reward + collapse logger.
    trainer_ref: dict[str, PPOTrainer] = {}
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

    os.environ.setdefault("TRL_EXPERIMENTAL_SILENCE", "1")
    trainer = PPOTrainer(
        model=run.model_name,
        reward_funcs=reward_func,
        args=args,
        train_dataset=train_dataset,
        eval_dataset=eval_dataset,
        processing_class=tokenizer,
        rollout_func=rollout_func,
        value_model=value_model,
    )
    trainer_ref["t"] = trainer

    # 6. Persist run metadata, train, and save final policy + tokenizer (critic lives in checkpoints).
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
    """Parse configuration and launch Stage-1 outcome PPO training."""
    train(*parse_config())


if __name__ == "__main__":
    main()
