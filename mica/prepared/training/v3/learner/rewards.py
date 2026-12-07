"""PPO reward profiles on each player's selectable decision timeline."""

from dataclasses import dataclass, replace
import math

import torch

from kf_learning.data import Trajectory
from kf_learning.optim import update_ppo


TERMINAL = "terminal-only"
KEY_AMBER = "key-amber-potential"
DEFAULT_WEIGHT = 0.10


def reward_spec(stage, profile=TERMINAL, weight=None):
    if stage not in ("bc", "ppo") or profile not in (TERMINAL, KEY_AMBER):
        raise ValueError("Unknown stage or reward profile")
    if stage == "bc":
        if profile != TERMINAL or weight is not None:
            raise ValueError("BC uses teacher cross-entropy and has no PPO reward options")
        return {"objective": "teacher-cross-entropy-v1"}
    spec = {"objective": "ppo-v1", "profile": profile, "gamma": 1.0, "gae_lambda": 0.95,
            "win": 1.0, "loss": -1.0}
    if profile == KEY_AMBER:
        weight = DEFAULT_WEIGHT if weight is None else weight
        if not math.isfinite(weight) or weight <= 0:
            raise ValueError("Potential weight must be finite and positive")
        spec.update({"potential": "seat-relative-keys-capped-amber-v1", "weight": weight,
                     "amber_per_key": 6, "terminal_potential": 0.0})
    elif weight is not None:
        raise ValueError("Potential weight only applies to the key-amber-potential profile")
    return spec


def public_potential(frame, spec):
    # The frozen global prefix scales amber by 20 and forged keys by 3. Recover
    # the integer counters before comparing to the six-amber reference price.
    g = frame.globals
    price = spec["amber_per_key"]
    def progress(offset):
        keys = round(float(g[offset + 1]) * 3)
        amber = round(float(g[offset]) * 20)
        return keys + min(amber, price) / price

    return spec["weight"] * (progress(25) - progress(35))


@dataclass
class PotentialTrajectory(Trajectory):
    potentials: tuple = ()


def with_potential(trajectory, spec):
    if trajectory.reward not in (-1.0, 1.0):
        raise ValueError("Potential shaping requires a decisive natural terminal")
    potentials = tuple(public_potential(trajectory.frames[d.event_index], spec) for d in trajectory.decisions)
    shifted = [replace(d, old_value=d.old_value + phi)
               for d, phi in zip(trajectory.decisions, potentials, strict=True)]
    return PotentialTrajectory(trajectory.seat, trajectory.frames, shifted, trajectory.reward, potentials)


class PotentialValueView(torch.nn.Module):
    """Present V_shaped + Phi to the frozen terminal-reward optimizer only."""

    def __init__(self, model):
        super().__init__()
        self.model = model

    @property
    def device(self):
        return self.model.device

    def trajectory_outputs(self, trajectory):
        logits, mask, values = self.model.trajectory_outputs(trajectory)
        return logits, mask, values + values.new_tensor(trajectory.potentials)


def update_with_reward(model, optimizer, trajectories, epochs, spec):
    if spec["profile"] == TERMINAL:
        return update_ppo(model, optimizer, trajectories, epochs=epochs)
    if spec["profile"] != KEY_AMBER:
        raise ValueError("Unsupported PPO reward profile")
    shaped = [with_potential(t, spec) for t in trajectories]
    return update_ppo(PotentialValueView(model), optimizer, shaped, epochs=epochs)
