"""Whole-episode recurrent BC and synchronous clipped PPO for the small pilot."""

import math

import numpy as np
import torch

from .data import Trajectory
from .model import PolicyNetwork, masked_distribution


def terminal_gae(values, terminal_reward: float, lam=0.95):
    """Gamma=1, one time unit per player's selectable decision; only natural terminals."""
    if not values:
        return np.empty(0, np.float32), np.empty(0, np.float32)
    if terminal_reward not in (-1.0, 1.0):
        raise ValueError("This pilot only learns from decisive natural terminations")
    advantages = np.zeros(len(values), dtype=np.float32)
    following_value = 0.0
    following_advantage = 0.0
    for index in range(len(values) - 1, -1, -1):
        reward = terminal_reward if index == len(values) - 1 else 0.0
        delta = reward + following_value - values[index]
        following_advantage = delta + lam * following_advantage
        advantages[index] = following_advantage
        following_value = values[index]
    return advantages, advantages + np.asarray(values, dtype=np.float32)


def _actions(trajectory: Trajectory, device):
    return torch.tensor([decision.chosen for decision in trajectory.decisions], dtype=torch.long, device=device)


@torch.no_grad()
def cloning_metrics(model: PolicyNetwork, trajectories: list[Trajectory]):
    total_loss = 0.0
    correct = 0
    count = 0
    for trajectory in trajectories:
        logits, mask, _ = model.trajectory_outputs(trajectory)
        actions = _actions(trajectory, model.device)
        distribution = masked_distribution(logits, mask)
        total_loss -= float(distribution.log_prob(actions).sum().item())
        correct += int((distribution.logits.argmax(dim=-1) == actions).sum().item())
        count += len(actions)
    return {"decisions": count, "loss": total_loss / count, "accuracy": correct / count}


def update_bc(model, optimizer, trajectories, epochs=4):
    trajectories = [trajectory for trajectory in trajectories if trajectory.decisions]
    count = sum(len(trajectory.decisions) for trajectory in trajectories)
    if not count:
        raise ValueError("BC needs at least one selectable teacher decision")
    before = cloning_metrics(model, trajectories)
    for _ in range(epochs):
        optimizer.zero_grad(set_to_none=True)
        # Accumulate the exact per-decision mean while retaining only one sequence graph.
        for trajectory in trajectories:
            logits, mask, _ = model.trajectory_outputs(trajectory)
            distribution = masked_distribution(logits, mask)
            loss = -distribution.log_prob(_actions(trajectory, model.device)).sum() / count
            loss.backward()
        gradient_norm = float(torch.nn.utils.clip_grad_norm_(model.parameters(), 0.5).item())
        if not math.isfinite(gradient_norm):
            raise FloatingPointError("Non-finite BC gradient")
        optimizer.step()
    after = cloning_metrics(model, trajectories)
    return {"before": before, "after": after, "epochs": epochs, "gradient_norm": gradient_norm}


@torch.no_grad()
def verify_behavior_log_probabilities(model, trajectories, tolerance=2e-4):
    maximum_error = 0.0
    for trajectory in trajectories:
        logits, mask, _ = model.trajectory_outputs(trajectory)
        actual = masked_distribution(logits, mask).log_prob(_actions(trajectory, model.device))
        expected = torch.tensor(
            [decision.old_log_probability for decision in trajectory.decisions], device=model.device
        )
        maximum_error = max(maximum_error, float((actual - expected).abs().max().item()))
    if maximum_error > tolerance:
        raise ValueError(f"Stored behavior log probabilities do not reproduce: {maximum_error}")
    return maximum_error


def update_ppo(model, optimizer, trajectories, epochs=3, clip=0.2, entropy_coefficient=0.01, target_kl=0.03):
    trajectories = [trajectory for trajectory in trajectories if trajectory.decisions]
    if not trajectories or any(trajectory.reward is None for trajectory in trajectories):
        raise ValueError("PPO requires complete natural episodes with player-local terminal rewards")
    behavior_error = verify_behavior_log_probabilities(model, trajectories)
    advantages = []
    returns = []
    for trajectory in trajectories:
        advantage, target = terminal_gae(
            [decision.old_value for decision in trajectory.decisions], trajectory.reward
        )
        advantages.append(advantage)
        returns.append(target)
    all_advantages = np.concatenate(advantages)
    mean = float(all_advantages.mean())
    scale = max(float(all_advantages.std()), 1e-8)
    advantages = [(advantage - mean) / scale for advantage in advantages]
    count = len(all_advantages)
    history = []
    for epoch in range(epochs):
        optimizer.zero_grad(set_to_none=True)
        totals = {"policy_loss": 0.0, "value_loss": 0.0, "entropy": 0.0, "approximate_kl": 0.0}
        for trajectory, advantage, target in zip(trajectories, advantages, returns, strict=True):
            logits, mask, values = model.trajectory_outputs(trajectory)
            distribution = masked_distribution(logits, mask)
            log_probability = distribution.log_prob(_actions(trajectory, model.device))
            old = torch.tensor([decision.old_log_probability for decision in trajectory.decisions], device=model.device)
            advantage_tensor = torch.as_tensor(advantage, device=model.device)
            return_tensor = torch.as_tensor(target, device=model.device)
            log_ratio = log_probability - old
            ratio = log_ratio.exp()
            policy_loss = -torch.minimum(
                ratio * advantage_tensor, ratio.clamp(1 - clip, 1 + clip) * advantage_tensor
            ).sum() / count
            value_loss = 0.5 * (values - return_tensor).square().sum() / count
            entropy = distribution.entropy().sum() / count
            loss = policy_loss + 0.5 * value_loss - entropy_coefficient * entropy
            if not bool(torch.isfinite(loss)):
                raise FloatingPointError("Non-finite PPO loss")
            loss.backward()
            totals["policy_loss"] += float(policy_loss.detach().item())
            totals["value_loss"] += float(value_loss.detach().item())
            totals["entropy"] += float(entropy.detach().item())
            totals["approximate_kl"] += float(((ratio - 1) - log_ratio).detach().sum().item()) / count
        gradient_norm = float(torch.nn.utils.clip_grad_norm_(model.parameters(), 0.5).item())
        if not math.isfinite(gradient_norm):
            raise FloatingPointError("Non-finite PPO gradient")
        optimizer.step()
        totals["gradient_norm"] = gradient_norm
        totals["epoch"] = epoch
        history.append(totals)
        if totals["approximate_kl"] > target_kl:
            break
    return {"decisions": count, "behavior_logp_max_error": behavior_error, "epochs": history}
