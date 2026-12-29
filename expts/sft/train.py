r"""Full-parameter Stage-1 SFT on filtered interleaved thinking + drafting traces.

Run from the repository root, selecting an available GPU:
    CUDA_VISIBLE_DEVICES=0 uv run python -m expts.sft.train

To run with no reasoner system prompt :
    CUDA_VISIBLE_DEVICES=0 uv run python -m expts.sft.train \
  --data_path /data/ujan/iterative-generation/data/deepmath_20k_v1/sft_filtered_no_prompt_refs.jsonl \
  --use_system_prompt false \
  --split_manifest /data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/split_manifest.json \
  --run_name MiniCPM5-2B-SFT-no-sysprompt \
  --max_steps 500

"""

from __future__ import annotations

from dataclasses import asdict
from importlib.metadata import version
import json
from pathlib import Path

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, set_seed
from transformers.trainer_utils import get_last_checkpoint
from trl import SFTTrainer

from .config import DataConfig, RunConfig, TrainingConfig, parse_config
from .data import load_sft_datasets
from utils.optim import build_kahan_adamw


class KahanSFTTrainer(SFTTrainer):
    """`SFTTrainer` using `KahanAdamW` so BF16 weights accumulate small updates cleanly."""

    def create_optimizer(self):
        if self.optimizer is None:
            self.optimizer = build_kahan_adamw(self, self.model)
        return self.optimizer


def _load_causal_lm(model_name: str, model_init_kwargs: dict | None, tokenizer: AutoTokenizer, eos_text: str):
    """Load the text-only CausalLM backbone (dropping unused vision towers) and register `eos_text`."""
    kwargs = dict(model_init_kwargs or {})
    if isinstance(kwargs.get("dtype"), str) and kwargs["dtype"] in ("bfloat16", "float16", "float32"):
        kwargs["dtype"] = getattr(torch, kwargs["dtype"])
    model = AutoModelForCausalLM.from_pretrained(model_name, **kwargs)

    # Ensure checkpoints stop cleanly on the trained turn-end token (e.g. `<|im_end|>` on Qwen3.5-Base).
    eos_ids = tokenizer.encode(eos_text, add_special_tokens=False)
    if len(eos_ids) == 1 and model.generation_config is not None:
        eos_id = eos_ids[0]
        cur = model.generation_config.eos_token_id
        cur_list = [cur] if isinstance(cur, int) else list(cur or [])
        if eos_id not in cur_list:
            model.generation_config.eos_token_id = cur_list + [eos_id] if cur_list else eos_id
    return model


def package_versions() -> dict[str, str]:
    """Capture key library versions alongside `run_config.json` for reproducibility."""
    names = ["trl", "transformers", "torch", "datasets", "accelerate"]
    return {name: version(name) for name in names}


def validate_resume(checkpoint: str, config: dict) -> None:
    """Verify data identity and core training hyperparameters match before resuming."""
    previous = json.loads((Path(checkpoint).parent / "run_config.json").read_text(encoding="utf-8"))
    for key in ("method", "optimizer_impl", "model_name", "data"):
        if previous.get(key) != config[key]:
            raise ValueError(f"Cannot resume with changed {key}.")
    for name, old_ver in previous["versions"].items():
        if config["versions"].get(name) != old_ver:
            raise ValueError(f"Cannot resume with changed {name} version.")

    old, new = previous["training"], config["training"]
    fields = (
        "seed",
        "data_seed",
        "per_device_train_batch_size",
        "gradient_accumulation_steps",
        "max_length",
        "learning_rate",
        "lr_scheduler_type",
        "warmup_steps",
        "optim",
        "weight_decay",
        "max_grad_norm",
        "bf16",
        "packing",
        "model_init_kwargs",
    )
    changed = [key for key in fields if old.get(key) != new.get(key)]
    if changed:
        raise ValueError(f"Cannot resume with changed training settings: {', '.join(changed)}")
    if old["max_steps"] != new["max_steps"] and new["lr_scheduler_type"] != "constant":
        raise ValueError("Changing max_steps on resume requires a constant learning-rate schedule.")


def train(run: RunConfig, data_config: DataConfig, args: TrainingConfig) -> None:
    """Run Stage-1 SFT with TRL's `SFTTrainer`, saving `run_config.json`, `split_manifest.json`, and `final/`."""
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
    if checkpoint and data_config.split_manifest is None:
        manifest_path = Path(checkpoint).parent / "split_manifest.json"
        if manifest_path.is_file():
            data_config.split_manifest = str(manifest_path)

    # 2. Load tokenizer and build pre-tokenized datasets with `-100` masks on prompt + `<file_sync>`.
    tokenizer = AutoTokenizer.from_pretrained(run.model_name)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    train_dataset, eval_dataset, manifest, data_metadata = load_sft_datasets(
        data_config=data_config,
        tokenizer=tokenizer,
        max_length=args.max_length,
    )

    config = {
        **asdict(run),
        "method": "sft",
        "optimizer_impl": "kahan_adamw",
        "data": data_metadata,
        "training": args.to_dict(),
        "versions": package_versions(),
    }
    if checkpoint:
        validate_resume(checkpoint, config)

    # 3. Load text-only CausalLM and initialize TRL SFTTrainer (uses prebuilt `input_ids` and `labels`).
    model = _load_causal_lm(run.model_name, args.model_init_kwargs, tokenizer, data_metadata["eos_text"])
    args.model_init_kwargs = None
    trainer = KahanSFTTrainer(
        model=model,
        args=args,
        processing_class=tokenizer,
        train_dataset=train_dataset,
        eval_dataset=eval_dataset,
    )

    # 4. Persist run metadata, initialize W&B on main process, train, and save final checkpoint.
    wandb_run = None
    try:
        if trainer.accelerator.is_main_process:
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "split_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            (output_dir / "run_config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
            if "wandb" in args.report_to:
                import wandb

                wandb_run = wandb.init(
                    project=run.wandb_project,
                    entity=run.wandb_entity,
                    name=args.run_name,
                    config=config,
                    dir=str(output_dir),
                )

        trainer.train(resume_from_checkpoint=checkpoint)
        final_dir = output_dir / "final"
        trainer.save_model(str(final_dir))
        if trainer.accelerator.is_main_process:
            tokenizer.save_pretrained(str(final_dir))
    finally:
        if wandb_run is not None:
            wandb_run.finish()


def main() -> None:
    """Parse configuration and launch SFT training."""
    train(*parse_config())


if __name__ == "__main__":
    main()
