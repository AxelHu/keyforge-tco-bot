"""Turn-boundary outcome residual trained on public card capabilities across sets."""

import numpy as np
from torch import nn
from turn_value import TurnValue, public_leaf

ZONES = (1, 2, 3, 4, 8, 9)


def broad_leaf(frame, card_facts):
    blocks = [public_leaf(frame)]
    for zone in ZONES:
        cards = frame.card_ids[frame.zones == zone]
        blocks.append(card_facts[cards].sum(axis=0) / 5)
    return np.concatenate(blocks).astype(np.float32, copy=False)


class BroadTurnValue(TurnValue):
    def __init__(self, card_facts):
        super().__init__()
        self.register_buffer("card_facts", card_facts)
        dim = 154 + len(ZONES) * card_facts.shape[1]
        self.residual = nn.Sequential(nn.Linear(dim, 64), nn.Tanh(), nn.Linear(64, 1))
        nn.init.zeros_(self.residual[-1].weight)
        nn.init.zeros_(self.residual[-1].bias)
        self.net.requires_grad_(False)

    def forward(self, x):
        return super().forward(x[:, :154]) + self.residual(x).flatten()


def restore_turn_value(checkpoint):
    state = checkpoint["state"]
    model = (
        BroadTurnValue(state["card_facts"]) if "card_facts" in state else TurnValue()
    )
    model.load_state_dict(state)
    return model.eval()
