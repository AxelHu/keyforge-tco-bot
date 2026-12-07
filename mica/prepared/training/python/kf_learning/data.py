"""In-memory, player-separated trajectories. No full observation JSON is retained."""

from dataclasses import dataclass, field

import numpy as np


@dataclass
class Frame:
    globals: np.ndarray
    card_ids: np.ndarray
    zones: np.ndarray
    card_values: np.ndarray

    @property
    def nbytes(self) -> int:
        return sum(array.nbytes for array in (
            self.globals, self.card_ids, self.zones, self.card_values
        ))


@dataclass
class Candidates:
    values: np.ndarray
    source_ids: np.ndarray
    target_ids: np.ndarray

    def __len__(self) -> int:
        return self.values.shape[0]

    @property
    def nbytes(self) -> int:
        return self.values.nbytes + self.source_ids.nbytes + self.target_ids.nbytes


@dataclass
class Decision:
    event_index: int
    candidates: Candidates
    chosen: int
    old_log_probability: float = 0.0
    old_value: float = 0.0
    command: int = 0


@dataclass
class Trajectory:
    seat: int
    frames: list[Frame] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    reward: float | None = None

    @property
    def nbytes(self) -> int:
        return sum(frame.nbytes for frame in self.frames) + sum(
            decision.candidates.nbytes for decision in self.decisions
        )


@dataclass
class Episode:
    trajectories: list[Trajectory]
    winner: int | None
    terminated: bool
    truncated: bool
    error: str
    fingerprint: str
    commands: int
    forced: int
    wall_seconds: float
    spec: dict
    metrics: dict = field(default_factory=dict)
    stop_reason: str = ""

    @property
    def usable(self) -> bool:
        return self.terminated and not self.truncated and not self.error and self.winner in (0, 1)

    @property
    def decisions(self) -> int:
        return sum(len(trajectory.decisions) for trajectory in self.trajectories)

    @property
    def nbytes(self) -> int:
        return sum(trajectory.nbytes for trajectory in self.trajectories)

    def summary(self) -> dict:
        return {
            "spec": self.spec,
            "winner": self.winner,
            "terminated": self.terminated,
            "truncated": self.truncated,
            "error": self.error,
            "stop_reason": self.stop_reason,
            "fingerprint": self.fingerprint,
            "commands": self.commands,
            "forced": self.forced,
            "learner_decisions": self.decisions,
            "wall_seconds": self.wall_seconds,
            "tensor_bytes": self.nbytes,
            "referee_metrics": self.metrics,
        }
