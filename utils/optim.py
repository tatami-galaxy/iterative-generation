"""BFloat16-safe AdamW optimizer using FP32 moments and Kahan summation.

Standard PyTorch `AdamW` on `bfloat16` parameters rounds away small updates (e.g. `lr=1e-6`
is ~60x smaller than `ULP/2` for `|w| ~ 0.02`) and stalls `exp_avg_sq` decay at `beta2=0.999`.
`KahanAdamW` keeps model weights and gradients in `bfloat16` (preserving fast native BF16
forward/backward, 5 GB checkpoints, and zero-copy vLLM weight syncs) while maintaining
`float32` AdamW moments (`exp_avg`, `exp_avg_sq`) and a `bfloat16` Kahan compensation buffer
for exact accumulation of arbitrarily small updates.
"""

from __future__ import annotations

import math
from typing import Any, Iterable

import torch
from transformers import Trainer


class KahanAdamW(torch.optim.Optimizer):
    """Decoupled AdamW with FP32 moments and Kahan-compensated updates for `bfloat16` weights."""

    def __init__(
        self,
        params: Iterable[Any],
        lr: float = 1e-6,
        betas: tuple[float, float] = (0.9, 0.999),
        eps: float = 1e-8,
        weight_decay: float = 0.0,
    ) -> None:
        if lr < 0.0:
            raise ValueError(f"Invalid learning rate: {lr}")
        if not 0.0 <= betas[0] < 1.0 or not 0.0 <= betas[1] < 1.0:
            raise ValueError(f"Invalid beta parameters: {betas}")
        if eps < 0.0:
            raise ValueError(f"Invalid epsilon value: {eps}")
        if weight_decay < 0.0:
            raise ValueError(f"Invalid weight_decay value: {weight_decay}")
        defaults = dict(lr=lr, betas=betas, eps=eps, weight_decay=weight_decay)
        super().__init__(params, defaults)

    def load_state_dict(self, state_dict: dict[str, Any]) -> None:
        """Load optimizer state while preserving FP32 precision for `exp_avg` and `exp_avg_sq`."""
        super().load_state_dict(state_dict)
        # PyTorch's base `load_state_dict` casts floating-point state tensors to `param.dtype`
        # (`bfloat16`), so restore the saved FP32 moments directly onto each parameter's device.
        saved_ids = [pid for g in state_dict["param_groups"] for pid in g["params"]]
        cur_params = [p for g in self.param_groups for p in g["params"]]
        saved_state = state_dict["state"]
        for pid, p in zip(saved_ids, cur_params, strict=True):
            if pid not in saved_state or p not in self.state:
                continue
            for key in ("exp_avg", "exp_avg_sq"):
                val = saved_state[pid].get(key)
                if isinstance(val, torch.Tensor):
                    self.state[p][key] = val.to(device=p.device, dtype=torch.float32, copy=True)

    @torch.no_grad()
    def step(self, closure=None):
        """Perform a single FP32-moment, Kahan-compensated AdamW optimization step."""
        loss = None
        if closure is not None:
            with torch.enable_grad():
                loss = closure()

        for group in self.param_groups:
            lr = group["lr"]
            beta1, beta2 = group["betas"]
            eps = group["eps"]
            weight_decay = group["weight_decay"]

            for p in group["params"]:
                if p.grad is None:
                    continue
                if p.grad.is_sparse:
                    raise RuntimeError("KahanAdamW does not support sparse gradients.")

                state = self.state[p]
                if len(state) == 0:
                    state["step"] = 0
                    state["exp_avg"] = torch.zeros(p.shape, dtype=torch.float32, device=p.device)
                    state["exp_avg_sq"] = torch.zeros(p.shape, dtype=torch.float32, device=p.device)
                    if p.dtype == torch.bfloat16:
                        state["kahan_comp"] = torch.zeros(p.shape, dtype=torch.bfloat16, device=p.device)

                state["step"] += 1
                step = state["step"]
                bias_correction1 = 1.0 - beta1**step
                bias_correction2 = 1.0 - beta2**step
                step_size = lr / bias_correction1

                # Accumulate first and second moments in FP32 (prevents `beta2=0.999` BF16 stall).
                grad_fp32 = p.grad.float()
                exp_avg = state["exp_avg"]
                exp_avg_sq = state["exp_avg_sq"]
                exp_avg.mul_(beta1).add_(grad_fp32, alpha=1.0 - beta1)
                exp_avg_sq.mul_(beta2).addcmul_(grad_fp32, grad_fp32, value=1.0 - beta2)
                denom = exp_avg_sq.sqrt().div_(math.sqrt(bias_correction2)).add_(eps)

                if p.dtype == torch.bfloat16:
                    comp = state["kahan_comp"]
                    # Reuse `grad_fp32` as the compensated FP32 update `y = comp + delta`.
                    grad_fp32.copy_(exp_avg).div_(denom).mul_(-step_size)
                    if weight_decay != 0.0:
                        grad_fp32.add_(p, alpha=-lr * weight_decay)
                    grad_fp32.add_(comp)

                    # Kahan-Babuška update: `new_p = bf16(p + y)`, `new_comp = y - (new_p - p)`.
                    denom.copy_(p).add_(grad_fp32)
                    new_p = denom.to(p.dtype)
                    denom.copy_(new_p).sub_(p)
                    grad_fp32.sub_(denom)
                    p.copy_(new_p)
                    comp.copy_(grad_fp32)
                else:
                    if weight_decay != 0.0:
                        p.mul_(1.0 - lr * weight_decay)
                    p.addcdiv_(exp_avg, denom, value=-step_size)

        return loss


def build_param_groups(
    trainer: Trainer,
    model: torch.nn.Module,
    lr: float,
    weight_decay: float,
) -> list[dict[str, Any]]:
    """Split trainable model parameters into HF's standard weight-decay / no-decay groups."""
    decay_names = set(trainer.get_decay_parameter_names(model))
    decay_params = [p for n, p in model.named_parameters() if n in decay_names and p.requires_grad]
    nodecay_params = [p for n, p in model.named_parameters() if n not in decay_names and p.requires_grad]
    groups: list[dict[str, Any]] = []
    if decay_params:
        groups.append({"params": decay_params, "lr": lr, "weight_decay": weight_decay})
    if nodecay_params:
        groups.append({"params": nodecay_params, "lr": lr, "weight_decay": 0.0})
    return groups


def build_kahan_adamw(trainer: Trainer, model: torch.nn.Module) -> KahanAdamW:
    """Create a `KahanAdamW` optimizer matching `trainer.args` hyperparameters and decay groups."""
    args = trainer.args
    return KahanAdamW(
        build_param_groups(trainer, model, lr=args.learning_rate, weight_decay=args.weight_decay),
        lr=args.learning_rate,
        betas=(args.adam_beta1, args.adam_beta2),
        eps=args.adam_epsilon,
        weight_decay=args.weight_decay,
    )
