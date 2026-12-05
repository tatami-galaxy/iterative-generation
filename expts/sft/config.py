"""Configuration dataclasses and CLI parsing for Stage-1 interleaved SFT."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from transformers import HfArgumentParser
from transformers.trainer_utils import SchedulerType
from trl import SFTConfig


@dataclass
class RunConfig:
    """High-level experiment identity and W&B tracking settings."""

    model_name: str = "openbmb/MiniCPM5-2B-SFT"
    wandb_project: str = "iterative-generation"
    wandb_entity: str = "ujan-rl"


@dataclass
class DataConfig:
    """Dataset path, split settings, prompt mode, and `<file_sync>` loss-masking options."""

    data_path: str = "/data/ujan/iterative-generation/data/deepmath_20k_v1/sft_filtered.jsonl"
    val_size: int = 500
    split_seed: int = 42
    split_manifest: str | None = None
    use_system_prompt: bool = True
    mask_file_sync: bool = True
    drop_overlong: bool = True
    max_train_samples: int | None = None


@dataclass
class TrainingConfig(SFTConfig):
    """Stage-1 SFT defaults; all other options inherit TRL's `SFTConfig` defaults."""

    # MiniCPM5's 130k vocab logits use ~72 GiB at bs=1, seq=12800 (bs>=2 OOMs on 95 GiB H100).
    max_steps: int = 500
    per_device_train_batch_size: int = 1
    per_device_eval_batch_size: int = 1
    gradient_accumulation_steps: int = 32
    max_length: int = 12800
    learning_rate: float = 1e-5
    lr_scheduler_type: SchedulerType | str = "cosine"
    warmup_steps: float = 0.05
    weight_decay: float = 0.01
    max_grad_norm: float = 1.0
    bf16: bool = True
    gradient_checkpointing: bool = True
    gradient_checkpointing_kwargs: dict | str | None = field(
        default_factory=lambda: {"use_reentrant": False}
    )
    optim: str = "adamw_torch_fused"
    packing: bool = False
    dataloader_num_workers: int = 0
    remove_unused_columns: bool = False
    logging_steps: float = 10
    eval_strategy: str = "steps"
    eval_steps: float = 100
    save_strategy: str = "steps"
    save_steps: float = 100
    save_total_limit: int | None = 3
    report_to: None | str | list[str] = "wandb"
    # Pre-tokenized `input_ids` + custom `labels` (with `-100` on prompt and `<file_sync>`).
    dataset_kwargs: dict | None = field(default_factory=lambda: {"skip_prepare_dataset": True})


def parse_config(argv: list[str] | None = None) -> tuple[RunConfig, DataConfig, TrainingConfig]:
    """Parse CLI flags into `(RunConfig, DataConfig, TrainingConfig)` and apply derived defaults."""
    parser = HfArgumentParser((RunConfig, DataConfig, TrainingConfig), allow_abbrev=False)
    run, data, args = parser.parse_args_into_dataclasses(args=argv)

    data_path = Path(data.data_path)
    if not data_path.is_file():
        parser.error(f"Dataset file not found: {data_path}")
    if data.val_size < 0:
        parser.error("--val_size must be >= 0.")
    if data.max_train_samples is not None and data.max_train_samples <= 0:
        parser.error("--max_train_samples must be > 0 when set.")
    if args.max_steps <= 0:
        parser.error("Training requires --max_steps > 0.")
    if args.max_length is None or args.max_length <= 0:
        parser.error("--max_length must be > 0.")

    model_label = Path(run.model_name).name
    data_label = data_path.parent.name
    if args.run_name is None:
        args.run_name = f"sft-{model_label}-{data_label}-seed{args.seed}"
    if args.output_dir == "trainer_output":
        args.output_dir = f"/data/ujan/iterative-generation/runs/sft/{args.run_name}"

    if data.val_size == 0 and data.split_manifest is None:
        args.eval_strategy = "no"

    args.dataset_kwargs = {"skip_prepare_dataset": True, **(args.dataset_kwargs or {})}
    args.model_init_kwargs = {
        "dtype": "bfloat16" if args.bf16 else "float32",
        "attn_implementation": "sdpa",
        **(args.model_init_kwargs or {}),
    }
    return run, data, args
