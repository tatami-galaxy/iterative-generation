"""Configuration dataclasses and CLI parsing for Stage-1 reference-free PPO."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
import os
from pathlib import Path

import torch
from transformers import HfArgumentParser
from transformers.trainer_utils import SchedulerType
from trl import GRPOConfig

from ..grpo.config import (
    DataConfig,
    RolloutConfig,
    RunConfig,
    VALID_REWARD_MODES,
    _apply_model_sampling_defaults,
)


@dataclass
class PPOConfig(GRPOConfig):
    """Stage-1 PPO defaults combining our GRPO rollout setup with a separate trainable critic."""

    max_steps: int = 500
    beta: float = 0.0
    loss_type: str = "dapo"
    scale_rewards: str = "none"
    learning_rate: float = 1e-6
    lr_scheduler_type: SchedulerType | str = "linear"
    num_generations: int = 1
    num_generations_eval: int | None = 1
    max_completion_length: int = 8192
    # Actor + Critic + AdamW peaks at ~70 GiB at bs=1, seq=8400 (bs=2 OOMs on 95 GiB H100).
    per_device_train_batch_size: int = 1
    per_device_eval_batch_size: int = 8
    gradient_accumulation_steps: int = 64
    mask_truncated_completions: bool = True
    bf16: bool = True
    gradient_checkpointing: bool = True
    gradient_checkpointing_kwargs: dict | str | None = field(
        default_factory=lambda: {"use_reentrant": False}
    )
    remove_unused_columns: bool = False
    use_vllm: bool = True
    vllm_mode: str = "colocate"
    vllm_enable_sleep_mode: bool = True
    # Actor + Critic + KahanAdamW (FP32 moments + BF16 comp) keep ~53 GiB resident on 2.5B models;
    # 0.35 (~33 GiB) leaves safe headroom during vLLM rollout wake-up on a 95 GiB H100.
    vllm_gpu_memory_utilization: float = 0.35
    vllm_max_model_length: int | None = 10240
    vllm_importance_sampling_correction: bool = False
    logging_steps: float = 10
    eval_strategy: str = "steps"
    eval_steps: float = 50
    save_strategy: str = "steps"
    save_steps: float = 100
    save_total_limit: int | None = 5
    report_to: None | str | list[str] = "wandb"

    # Critic & GAE hyperparameters (matching rl-credit-assign PPO defaults).
    gamma: float = 1.0
    lam: float = 1.0
    vf_coef: float = 0.1
    cliprange_value: float = 0.2
    critic_learning_rate: float = 1e-5
    critic_max_grad_norm: float = 10.0
    critic_warmup_steps: int = 0
    whiten_advantages: bool = True
    # Optional separate device for the critic (e.g. "cuda:1"). Auto-selects "cuda:1"
    # when launched as a single process with 2 visible GPUs (Actor + vLLM stay on cuda:0).
    critic_device: str | None = None

    @cached_property
    def _setup_devices(self) -> torch.device:
        device = super()._setup_devices
        # Single-process 2-GPU PPO splits Actor+vLLM (cuda:0) and Critic (critic_device), never DataParallel.
        if (
            self.distributed_state is not None
            and self.distributed_state.num_processes == 1
            and self._n_gpu > 1
            and self.critic_device is not None
        ):
            self._n_gpu = 1
        return device

    def __post_init__(self) -> None:
        self.beta = 0.0
        self.scale_rewards = "none"
        if self.num_generations < 1:
            raise ValueError("PPO requires num_generations >= 1.")
        if not 0.0 <= self.gamma <= 1.0 or not 0.0 <= self.lam <= 1.0:
            raise ValueError("gamma and lam must be in [0, 1].")
        if min(self.vf_coef, self.cliprange_value, self.critic_max_grad_norm, self.critic_warmup_steps) < 0:
            raise ValueError("Value loss, clipping, and critic warmup settings must be nonnegative.")
        if self.critic_learning_rate <= 0 or self.max_grad_norm <= 0:
            raise ValueError("critic_learning_rate and max_grad_norm must be positive.")
        if self.loss_type not in {"dapo", "bnpo"}:
            raise ValueError("PPO supports loss_type='dapo' or 'bnpo'.")
        if self.deepspeed or self.fsdp:
            raise ValueError("PPO currently supports one training process without DeepSpeed/FSDP.")
        if self.fp16:
            raise ValueError("Use bf16 or float32; the separate critic does not support fp16 scaling.")
        if self.use_vllm and self.vllm_mode == "server" and any(
            name in str(self.optim).lower() for name in ("8bit", "bnb", "paged")
        ):
            raise ValueError("Server-mode PPO can corrupt bitsandbytes optimizers; use adamw_torch_fused or adafactor.")

        # Auto-place critic on cuda:1 when launched as a single process with 2 visible CUDA devices.
        env_world_size = int(os.environ.get("WORLD_SIZE", "1"))
        if (
            self.critic_device is None
            and env_world_size == 1
            and self.local_rank == -1
            and torch.cuda.is_available()
            and torch.cuda.device_count() == 2
        ):
            self.critic_device = "cuda:1"

        if self.critic_device is not None:
            cdev = torch.device(self.critic_device)
            if cdev.type == "cuda":
                idx = 0 if cdev.index is None else cdev.index
                if not torch.cuda.is_available() or idx >= torch.cuda.device_count():
                    raise ValueError(
                        f"critic_device={self.critic_device!r} is unavailable "
                        f"(visible CUDA devices: {torch.cuda.device_count()})."
                    )

        # GRPOConfig rejects num_generations=1 even though PPO does not need within-prompt baselines.
        # Preserve all other GRPOConfig validation; this workaround requires an even generation batch size.
        requested = self.num_generations
        if requested == 1:
            batch_size = self.generation_batch_size or (
                self.per_device_train_batch_size * (self.steps_per_generation or self.gradient_accumulation_steps)
            )
            if batch_size % 2:
                raise ValueError("num_generations=1 currently requires an even generation batch size.")
        self.num_generations = max(2, requested)
        try:
            super().__post_init__()
        finally:
            self.num_generations = requested

        if self.world_size != 1 or self.n_gpu > 1:
            raise ValueError(
                "PPO currently requires one training process (1 GPU, or 2 GPUs with critic on cuda:1 via --critic_device)."
            )


def parse_config(
    argv: list[str] | None = None,
) -> tuple[RunConfig, DataConfig, RolloutConfig, PPOConfig]:
    """Parse CLI flags into `(RunConfig, DataConfig, RolloutConfig, PPOConfig)` and apply derived defaults."""
    parser = HfArgumentParser((RunConfig, DataConfig, RolloutConfig, PPOConfig), allow_abbrev=False)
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

    if args.use_vllm and args.vllm_importance_sampling_correction and args.top_k == 0 and args.top_p < 1.0:
        parser.error(
            f"Resolved sampling uses top_p={args.top_p} with top_k=0; set --vllm_importance_sampling_correction false "
            "(the default) or pass --top_k > 0."
        )

    model_path = Path(run.model_name)
    model_label = model_path.parent.name if model_path.name == "final" else model_path.name
    prompt_tag = "sys" if data.use_system_prompt else "nosys"
    if args.run_name is None:
        args.run_name = f"ppo-{model_label}-{rollout.reward_mode}-{prompt_tag}-s{args.seed}"
    if args.output_dir == "trainer_output":
        args.output_dir = f"/data/ujan/iterative-generation/runs/ppo/{args.run_name}"

    if data.eval_size == 0:
        args.eval_strategy = "no"

    args.model_init_kwargs = {
        "dtype": "bfloat16" if args.bf16 else "float32",
        "attn_implementation": "sdpa",
        # Prevent TRL's `create_model_from_path` from defaulting to `device_map="auto"` when 2 GPUs are visible.
        **({"device_map": None} if args.critic_device is not None else {}),
        **(args.model_init_kwargs or {}),
    }
    return run, data, rollout, args
