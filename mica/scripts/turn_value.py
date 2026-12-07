"""Estimated win probability from the learner's public view at a turn boundary."""

import numpy as np
from torch import nn


def public_leaf(frame):
    g = frame.globals
    v = frame.card_values
    pieces = [g.copy()]
    for zone in (1, 2, 3, 4, 8, 9):
        cards = v[frame.zones == zone]
        houses = cards[:, 17:32]
        counts = houses.sum(0)
        order = np.argsort(-counts, kind="stable")[:3]
        pieces.extend(
            (
                np.array([len(cards) / 10], np.float32),
                np.sum(cards[:, [0, 1, 2, 3, 4, 5, 6, 32, 33, 34, 35]], axis=0) / 5,
                counts[order] / 6,
            )
        )
    return np.concatenate(pieces).astype(np.float32, copy=False)


class TurnValue(nn.Module):
    def __init__(self):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(154, 80),
            nn.Tanh(),
            nn.Linear(80, 32),
            nn.Tanh(),
            nn.Linear(32, 1),
        )

    def forward(self, x):
        return self.net(x).squeeze(-1)
