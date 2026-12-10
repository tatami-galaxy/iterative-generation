"""Configuration dataclasses and CLI parsing for Stage-1 outcome GRPO."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from transformers import GenerationConfig, HfArgumentParser
from trl import GRPOConfig


VALID_REWARD_MODES = ("draft_only", "draft_or_post")


@dataclass
class RunConfig:
    """High-level experiment identity and W&B tracking settings."""

    model_name: str = "/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/final"
    wandb_project: str = "iterative-generation"
    wandb_entity: str = "ujan-rl"


@dataclass
class DataConfig:
    """DeepMath-103K prompt pool, held-out val exclusion, and system-prompt toggle."""

    dataset_name: str = "zwhe99/DeepMath-103K"
    diff_min: float = 3.5
    diff_max: float = 5.5
    split_manifest: str = "/data/ujan/iterative-generation/runs/sft/MiniCPM5-2B-SFT-500/split_manifest.json"
    val_data_path: str = "/data/ujan/iterative-generation/data/deepmath_20k_v1/sft_filtered.jsonl"
    exclude_sft_traces: str = "/data/ujan/iterative-generation/data/deepmath_20k_v1/traces.jsonl"
    use_system_prompt: bool = True
    eval_size: int = 64
    max_train_samples: int | None = None
    data_shuffle_seed: int = 42


@dataclass
class RolloutConfig:
    """Stage-1 live `<file_sync>` rollout loop and pure-outcome reward settings."""

    # "draft_only" (Option A): score final synced response.txt only (0 drafts -> 0 reward).
    # "draft_or_post" (Option B): score final synced response.txt if drafted, else post-</think> text.
    reward_mode: str = "draft_only"
    max_drafts: int = 8
    mask_file_sync: bool = True
    save_eval_rollouts: bool = True


@dataclass
class TrainingConfig(GRPOConfig):
    """Stage-1 GRPO defaults; preserves TRL GRPO defaults (`loss_type='dapo'`, `lr=1e-6`, `beta=0.0`)."""

    max_steps: int = 500
    beta: float = 0.0
    num_generations: int = 8
    num_generations_eval: int | None = 1
    max_completion_length: int = 8192
    # MiniCPM5's 130k vocab uses ~37 GiB at bs=1, seq=8400 with TRL's fused LM head (~67 GiB at bs=2).
    per_device_train_batch_size: int = 2
    per_device_eval_batch_size: int = 8
    # On 2 GPUs: 1 * 2 * 64 = 128 completions/step (16 prompts x 8 rollouts). On 1 GPU: 64 (8 prompts x 8).
    gradient_accumulation_steps: int = 32
    bf16: bool = True
    gradient_checkpointing: bool = True
    gradient_checkpointing_kwargs: dict | str | None = field(
        default_factory=lambda: {"use_reentrant": False}
    )
    remove_unused_columns: bool = False
    use_vllm: bool = True
    vllm_mode: str = "colocate"
    vllm_enable_sleep_mode: bool = True
    vllm_gpu_memory_utilization: float = 0.55
    vllm_max_model_length: int | None = 10240
    # TRL's rollout_func does not forward vLLM candidate sampling masks (top_p=0.95, top_k=0),
    # and GRPOConfig rejects vllm_importance_sampling_correction=True when top_p < 1.0 and top_k == 0.
    vllm_importance_sampling_correction: bool = False
    logging_steps: float = 10
    eval_strategy: str = "steps"
    eval_steps: float = 50
    save_strategy: str = "steps"
    save_steps: float = 100
    save_total_limit: int | None = 5
    report_to: None | str | list[str] = "wandb"


def _cli_has_flag(argv: list[str] | None, flag: str) -> bool:
    """Return True if `--flag` or `--flag=...` was explicitly passed on the CLI."""
    import sys

    tokens = sys.argv[1:] if argv is None else argv
    prefix = f"--{flag}"
    alt_prefix = f"--{flag.replace('_', '-')}"
    for tok in tokens:
        if tok == prefix or tok.startswith(f"{prefix}=") or tok == alt_prefix or tok.startswith(f"{alt_prefix}="):
            return True
    return False


def _apply_model_sampling_defaults(
    model_name: str,
    args: TrainingConfig,
    argv: list[str] | None,
) -> None:
    """Populate `temperature`, `top_p`, and `top_k` from the model's `generation_config.json` unless overridden."""
    try:
        gc = GenerationConfig.from_pretrained(model_name)
    except Exception:
        return

    if not _cli_has_flag(argv, "temperature") and gc.temperature is not None:
        args.temperature = float(gc.temperature)
    if not _cli_has_flag(argv, "top_p") and gc.top_p is not None:
        args.top_p = float(gc.top_p)
    if not _cli_has_flag(argv, "top_k"):
        args.top_k = int(gc.top_k) if (gc.top_k is not None and gc.top_k > 0) else 0


def parse_config(
    argv: list[str] | None = None,
) -> tuple[RunConfig, DataConfig, RolloutConfig, TrainingConfig]:
    """Parse CLI flags into `(RunConfig, DataConfig, RolloutConfig, TrainingConfig)` and apply derived defaults."""
    parser = HfArgumentParser((RunConfig, DataConfig, RolloutConfig, TrainingConfig), allow_abbrev=False)
    run, data, rollout, args = parser.parse_args_into_dataclasses(args=argv)

    if rollout.reward_mode not in VALID_REWARD_MODES:
        parser.error(f"--reward_mode must be one of {VALID_REWARD_MODES}, got {rollout.reward_mode!r}.")
    if rollout.max_drafts < 1:
        parser.error("--max_drafts must be >= 1.")
    if data.eval_size < 0:
        parser.error("--eval_size must be >= 0.")
    if not Path(data.split_manifest).is_file():
        parser.error(f"split_manifest.json not found: {data.split_manifest}")
    if data.eval_size > 0 and not Path(data.val_data_path).is_file():
        parser.error(f"val_data_path not found: {data.val_data_path}")
    if args.max_steps <= 0:
        parser.error("Training requires --max_steps > 0.")

    _apply_model_sampling_defaults(run.model_name, args, argv)

    # Re-check TRL's top_p/IS constraint after applying generation_config defaults.
    if args.use_vllm and args.vllm_importance_sampling_correction and args.top_k == 0 and args.top_p < 1.0:
        parser.error(
            f"Resolved sampling uses top_p={args.top_p} with top_k=0; set --vllm_importance_sampling_correction false "
            "(the default) or pass --top_k > 0."
        )

    model_path = Path(run.model_name)
    model_label = model_path.parent.name if model_path.name == "final" else model_path.name
    prompt_tag = "sys" if data.use_system_prompt else "nosys"
    if args.run_name is None:
        args.run_name = f"grpo-{model_label}-{rollout.reward_mode}-{prompt_tag}-s{args.seed}"
    if args.output_dir == "trainer_output":
        args.output_dir = f"/data/ujan/iterative-generation/runs/grpo/{args.run_name}"

    if data.eval_size == 0:
        args.eval_strategy = "no"

    args.model_init_kwargs = {
        "dtype": "bfloat16" if args.bf16 else "float32",
        "attn_implementation": "sdpa",
        **(args.model_init_kwargs or {}),
    }
    return run, data, rollout, args
