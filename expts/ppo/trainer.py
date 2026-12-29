"""Reference-free PPO trainer built on TRL's `GRPOTrainer` with multi-turn `<file_sync>` masking.

A separate, fully trainable critic (`AutoModelForSequenceClassification`) supplies token-level GAE
advantages and a clipped value loss while `GRPOTrainer` handles vLLM rollouts, weight syncing,
and the clipped policy loss. Supports environment-injected `<file_sync>` spans (`tool_mask == 0`)
by keeping them in the critic's attention context while carrying GAE across them and computing
advantages, whitening, and value loss strictly over model-generated tokens (`action_mask`).
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import Any

import torch
from trl import GRPOTrainer
from trl.trainer.utils import disable_dropout_in_model

from utils.optim import build_kahan_adamw, build_param_groups


VALUE_MODEL_FILE = "value_model.pt"


def masked_mean(values: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    """Mean of `values` over positions where `mask > 0`, returning 0 if empty."""
    return (values * mask).sum() / mask.sum().clamp(min=1)


def masked_whiten(values: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    """Zero-mean, unit-variance whitening over active positions (`mask > 0`)."""
    mean = masked_mean(values, mask)
    variance = masked_mean((values - mean).square(), mask)
    return (values - mean) * torch.rsqrt(variance + 1e-8) * mask


def compute_gae(
    rewards: torch.Tensor,
    values: torch.Tensor,
    action_mask: torch.Tensor,
    gamma: float = 1.0,
    lam: float = 1.0,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Compute token-level GAE and returns over active model-generated tokens (`action_mask == 1`).

    Values describe the state BEFORE each completion token; trailing padding is terminal (value 0).
    For interior masked spans (`<file_sync>` tokens where `action_mask == 0`), `(next_value, last_advantage)`
    are carried across unchanged so credit flows cleanly across environment turns for any `gamma, lam`.
    """
    active = action_mask > 0
    values = values * action_mask
    advantages = torch.zeros_like(values)
    next_value = torch.zeros_like(values[:, 0])
    last_advantage = torch.zeros_like(values[:, 0])
    zeros = torch.zeros_like(values[:, 0])

    for t in reversed(range(values.shape[1])):
        delta = rewards[:, t] + gamma * next_value - values[:, t]
        new_adv = delta + gamma * lam * last_advantage
        is_act = active[:, t]
        advantages[:, t] = torch.where(is_act, new_adv, zeros)
        last_advantage = torch.where(is_act, new_adv, last_advantage)
        next_value = torch.where(is_act, values[:, t], next_value)

    returns = (advantages + values) * action_mask
    return advantages, returns


def _action_mask(batch: dict[str, Any]) -> torch.Tensor:
    """Return float mask of active model tokens (`completion_mask * tool_mask` when present)."""
    mask = batch["completion_mask"]
    if "tool_mask" in batch and batch["tool_mask"] is not None:
        mask = mask * batch["tool_mask"]
    return mask.float()


def _trim_padding(batch: dict[str, Any]) -> dict[str, Any]:
    """Strip trailing completion right-padding for a microbatch without shifting RoPE positions.

    Preserves prompt positions verbatim (identical to untrimmed `GRPOTrainer`) while removing
    all-zero trailing completion columns that contribute nothing under causal attention.
    """
    completion_mask = batch["completion_mask"]
    c_active = completion_mask.any(dim=0).nonzero(as_tuple=False)
    if c_active.numel() == 0:
        return batch

    c_end = int(c_active[-1].item()) + 1
    if c_end >= completion_mask.shape[1]:
        return batch

    trimmed = dict(batch)
    for key in (
        "completion_ids",
        "completion_mask",
        "tool_mask",
        "old_per_token_logps",
        "sampling_per_token_logps",
        "ref_per_token_logps",
        "advantages",
        "returns",
        "old_values",
    ):
        if key in batch and batch[key] is not None and batch[key].dim() >= 2:
            trimmed[key] = batch[key][:, :c_end]
    return trimmed


class PPOTrainer(GRPOTrainer):
    """Single-process PPO trainer extending TRL's `GRPOTrainer` with a separate critic (1 or 2 GPUs)."""

    def __init__(self, *args: Any, value_model: torch.nn.Module, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.accelerator.num_processes != 1:
            raise ValueError("The separate PPO critic currently supports one training process.")

        # Keep the critic outside `self.model` so vLLM weight syncs receive policy weights only.
        # On 2 visible GPUs, `critic_device` defaults to `cuda:1` while Actor + vLLM remain on `cuda:0`.
        self.critic_device = (
            torch.device(self.args.critic_device) if self.args.critic_device else self.accelerator.device
        )
        self.value_model = value_model.to(self.critic_device)
        self.value_model.train()
        if self.args.disable_dropout:
            disable_dropout_in_model(self.value_model)
        if self.args.gradient_checkpointing:
            self.value_model.gradient_checkpointing_enable(
                gradient_checkpointing_kwargs=self.args.gradient_checkpointing_kwargs
            )
            self.value_model.enable_input_require_grads()
        self.value_model.config.use_cache = False
        self._raw_rewards: torch.Tensor | None = None
        self._update_has_actions = False

    def create_optimizer(self) -> torch.optim.Optimizer:
        if self.optimizer is None:
            self.optimizer = build_kahan_adamw(self, self.model)
            for group in build_param_groups(
                self,
                self.value_model,
                lr=self.args.critic_learning_rate,
                weight_decay=self.args.weight_decay,
            ):
                self.optimizer.add_param_group(group)
        return self.optimizer

    def _clip_grad_norm(self, model: torch.nn.Module) -> torch.Tensor:
        policy_norm = super()._clip_grad_norm(model)
        norm = torch.nn.utils.clip_grad_norm_(
            self.value_model.parameters(),
            self.args.critic_max_grad_norm or float("inf"),
            error_if_nonfinite=True,
        )
        self._metrics["train"]["ppo/critic_grad_norm"].append(norm.item())
        # PPO requires clipping, so this hook runs once per accumulated optimizer step.
        self._metrics["train"]["ppo/empty_update_rate"].append(float(not self._update_has_actions))
        self._update_has_actions = False
        return policy_norm

    def _maybe_log_save_evaluate(self, *args: Any, **kwargs: Any) -> Any:
        # Transformers clears `self.model`'s gradients after stepping; clear the separate critic too.
        self.value_model.zero_grad(set_to_none=True)
        return super()._maybe_log_save_evaluate(*args, **kwargs)

    def _save_checkpoint(self, model: torch.nn.Module, trial: Any) -> None:
        super()._save_checkpoint(model, trial)
        if self.args.should_save:
            directory = Path(self._get_output_dir(trial)) / f"checkpoint-{self.state.global_step}"
            torch.save(self.value_model.state_dict(), directory / VALUE_MODEL_FILE)

    def _load_from_checkpoint(self, resume_from_checkpoint: str, model: torch.nn.Module | None = None) -> None:
        path = Path(resume_from_checkpoint) / VALUE_MODEL_FILE
        if not path.is_file():
            raise FileNotFoundError(f"Cannot resume PPO without critic weights: {path}")
        super()._load_from_checkpoint(resume_from_checkpoint, model)
        # Load in place so existing optimizer parameter references stay valid.
        self.value_model.load_state_dict(torch.load(path, map_location="cpu", weights_only=True))

    @property
    def in_critic_warmup(self) -> bool:
        return self.model.training and self.state.global_step < self.args.critic_warmup_steps

    def _get_per_token_values(
        self,
        input_ids: torch.Tensor,
        attention_mask: torch.Tensor,
        completion_length: int,
    ) -> torch.Tensor:
        backbone = getattr(self.value_model, self.value_model.base_model_prefix)
        device_ctx = torch.cuda.device(self.critic_device) if self.critic_device.type == "cuda" else nullcontext()
        with device_ctx, self.accelerator.autocast():
            hidden = backbone(
                input_ids=input_ids,
                attention_mask=attention_mask,
                use_cache=False,
            ).last_hidden_state
            # Position -(completion_length + 1) is the last prompt token predicting completion token 0's value.
            hidden = hidden[:, -(completion_length + 1) : -1]
            values = self.value_model.score(hidden).squeeze(-1)
        return values.float()

    def _values(self, batch: dict[str, Any]) -> torch.Tensor:
        # Keep full `completion_mask` in attention so the critic reads `<file_sync>` spans in context.
        actor_device = batch["prompt_ids"].device
        input_ids = torch.cat([batch["prompt_ids"], batch["completion_ids"]], dim=1).to(self.critic_device)
        attention_mask = torch.cat([batch["prompt_mask"], batch["completion_mask"]], dim=1).to(self.critic_device)
        values = self._get_per_token_values(input_ids, attention_mask, batch["completion_ids"].shape[1])
        return values.to(actor_device)

    def _calculate_rewards(self, inputs, prompts, completions, completion_ids_list):
        rewards = super()._calculate_rewards(inputs, prompts, completions, completion_ids_list)
        self._raw_rewards = rewards
        return rewards

    def _generate_and_score_completions(self, inputs: list[dict[str, Any]]) -> dict[str, Any]:
        self._raw_rewards = None
        output = super()._generate_and_score_completions(inputs)
        mask = _action_mask(output)

        raw_rewards = self._raw_rewards
        self._raw_rewards = None
        if raw_rewards is None or raw_rewards.shape[0] != mask.shape[0]:
            raise RuntimeError("TRL's reward hook did not return rewards aligned with PPO completions.")
        if not torch.isfinite(raw_rewards).all():
            raise ValueError("PPO requires a finite score for every completion.")

        weights = self.reward_weights.to(raw_rewards.device).unsqueeze(0)
        rewards = (raw_rewards * weights).sum(dim=1)

        # Place terminal reward on the LAST active model token (safe even if `<file_sync>` is interior/trailing).
        positions = torch.arange(mask.shape[1], device=mask.device).unsqueeze(0)
        last_token = (positions * (mask > 0)).amax(dim=1)
        token_rewards = torch.zeros_like(mask)
        token_rewards.scatter_(1, last_token[:, None], rewards[:, None])
        token_rewards *= mask  # also zeroes out fully masked (e.g. truncated) sequences

        # Evaluate critic values in trimmed microbatch chunks (skipping fully masked truncated rows).
        chunk_bs = self.args.per_device_train_batch_size
        full_c_len = mask.shape[1]
        with torch.no_grad():
            chunks = []
            for start in range(0, mask.shape[0], chunk_bs):
                stop = start + chunk_bs
                chunk_mask = mask[start:stop]
                if not chunk_mask.any():
                    chunks.append(torch.zeros_like(chunk_mask))
                    continue
                batch = _trim_padding(
                    {
                        key: output[key][start:stop]
                        for key in ("prompt_ids", "prompt_mask", "completion_ids", "completion_mask")
                    }
                )
                vals = self._values(batch)
                if vals.shape[1] < full_c_len:
                    vals = torch.nn.functional.pad(vals, (0, full_c_len - vals.shape[1]))
                chunks.append(vals)
            old_values = torch.cat(chunks, dim=0) * mask

        advantages, returns = compute_gae(token_rewards, old_values, mask, self.args.gamma, self.args.lam)
        if self.args.whiten_advantages:
            advantages = masked_whiten(advantages, mask)
        output.update(advantages=advantages, returns=returns, old_values=old_values)

        # Replace GRPO's discarded scalar advantages in completion logs with mean active-token GAE.
        logged_advantages = self._logs["advantages"]
        for _ in range(min(mask.shape[0], len(logged_advantages))):
            logged_advantages.pop()
        logged_advantages.extend((advantages.sum(dim=1) / mask.sum(dim=1).clamp(min=1)).tolist())

        mode = "train" if self.model.training else "eval"
        for name, value in (
            ("value_mean", masked_mean(old_values, mask)),
            ("returns_mean", masked_mean(returns, mask)),
            ("advantage_mean", masked_mean(advantages, mask)),
        ):
            self._metrics[mode][f"ppo/{name}"].append(value.item())
        return output

    def _compute_loss(self, model: torch.nn.Module, inputs: dict[str, Any]) -> torch.Tensor:
        mode = "train" if self.model.training else "eval"
        mask = _action_mask(inputs)
        if not mask.any():
            self._metrics[mode]["ppo/value_loss"].append(0.0)
            self._metrics[mode]["ppo/value_clip_fraction"].append(0.0)
            self._metrics[mode]["ppo/critic_warmup"].append(float(self.in_critic_warmup))
            # Allow backward without touching accumulated gradients. AdamW skips parameters with grad=None.
            return mask.new_zeros((), requires_grad=self.model.training)

        if self.model.training:
            self._update_has_actions = True
        inputs = _trim_padding(inputs)
        mask = _action_mask(inputs)

        policy_loss = super()._compute_loss(model, inputs)
        if self.in_critic_warmup:
            # Zero actor gradients cleanly during critic warmup.
            policy_loss = policy_loss.detach() * 0.0

        values = self._values(inputs)
        clipped_values = inputs["old_values"] + (values - inputs["old_values"]).clamp(
            -self.args.cliprange_value, self.args.cliprange_value
        )
        squared_error = (values - inputs["returns"]).square()
        clipped_error = (clipped_values - inputs["returns"]).square()
        value_losses = 0.5 * torch.maximum(squared_error, clipped_error)

        # Mirror TRL 1.19's DAPO / BNPO policy normalizer (Trainer adds no outer accumulation division).
        accumulation = self.current_gradient_accumulation_steps if self.model.training else 1
        if self.loss_type == "dapo":
            normalizer = inputs["num_items_in_batch"].clamp(min=1.0) / self.accelerator.num_processes
            if self.model.training:
                normalizer = normalizer * accumulation / self.args.steps_per_generation
            value_loss = (value_losses * mask).sum() / normalizer
        else:
            value_loss = masked_mean(value_losses, mask) / accumulation

        self._metrics[mode]["ppo/value_loss"].append(value_loss.detach().item())
        self._metrics[mode]["ppo/value_clip_fraction"].append(
            masked_mean((clipped_error > squared_error).float(), mask).item()
        )
        self._metrics[mode]["ppo/critic_warmup"].append(float(self.in_critic_warmup))

        loss = policy_loss + self.args.vf_coef * value_loss
        if not torch.isfinite(loss):
            raise FloatingPointError("PPO produced a non-finite actor/critic loss.")
        return loss
