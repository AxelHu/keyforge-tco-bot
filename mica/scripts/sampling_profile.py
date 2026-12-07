"""Bounded sampling and search-tie parameters for the deployed policy."""

from dataclasses import dataclass
import json
import math


@dataclass(frozen=True)
class SamplingProfile:
    action_scale: float
    house_scale: float
    tie_margin: float

    @classmethod
    def from_log_scales(cls, values):
        if len(values) != 3 or any(not math.isfinite(x) or abs(x) > 2 for x in values):
            raise ValueError("Invalid terminal-trained sampling profile")
        action, house, margin = map(math.exp, values)
        return cls(action, house, 0.12 * margin)

    @classmethod
    def load(cls, path, actor_digest):
        obj = json.loads(path.read_text())
        if obj["schema"] != "kf-terminal-sampling-v1" or obj["actor"] != actor_digest:
            raise ValueError("Sampling profile does not match the selected actor")
        return cls.from_log_scales(obj["log_scales"])
