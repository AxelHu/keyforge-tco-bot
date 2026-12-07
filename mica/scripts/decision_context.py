"""Action-conditioned reads over a single seat's cards and legal menu."""
import numpy as np
import torch
from torch import nn

CARD_EXTENSION = 72


def card_layout(sizes, indices, frames, tokens):
    """One row of local token indices per decision; -1 represents padding."""
    offsets = np.r_[0, np.cumsum(sizes)]
    zones = tokens[:, 1]
    visible = (zones > 0) & ((zones < 22) | (zones >= 26))
    rows = []
    for frame in frames:
        row = indices[offsets[frame]:offsets[frame + 1]]
        rows.append(row[visible[row]])
    layout = np.full((len(rows), max(1, max(map(len, rows), default=0))), -1, np.int64)
    for i, row in enumerate(rows):
        layout[i, :len(row)] = row
    return layout


class DecisionContext(nn.Module):
    def __init__(self, model, width=64):
        super().__init__()
        trunk = model.trunk
        self.card = nn.Linear(trunk.card_encoder[0].in_features, width * 2)
        self.action = nn.Linear(trunk.action_encoder[0].in_features, width)
        self.state = nn.Linear(model.context.in_features, width, bias=False)
        self.semantic = nn.Linear(72, width, bias=False)
        self.readout = nn.Linear(width * 2, 1, bias=False)
        self.menu_value = nn.Sequential(nn.Linear(width * 2 + model.context.in_features, width), nn.Tanh(),
                                        nn.Linear(width, 1, bias=False))
        nn.init.zeros_(self.readout.weight)
        nn.init.zeros_(self.menu_value[-1].weight)

    def queries(self, states, actions, semantics, owners):
        return (self.action(actions) + self.semantic(semantics) + self.state(states)[owners]).tanh()

    def read_cards(self, trunk, queries, owners, sizes, tokens, layout):
        # Compute keys/values once per unique card row, then use dense batched
        # products within each decision. Rows never attend across seats or time.
        if not len(tokens):
            return queries.sum(1) * 0
        source = torch.cat((trunk.card_embedding(tokens[:, 0].long()),
                            trunk.zone_embedding(tokens[:, 1].long()), tokens[:, 2:]), 1)
        keys, values = self.card(source).tanh().chunk(2, dim=1)
        valid = layout >= 0
        keys = keys[layout.clamp_min(0)]
        values = values[layout.clamp_min(0)] * valid[:, :, None]
        offsets = torch.cumsum(sizes, 0) - sizes
        cols = torch.arange(len(owners), device=owners.device) - offsets[owners]
        padded = queries.new_zeros((len(sizes), int(sizes.max()), queries.shape[1]))
        padded[owners, cols] = queries
        weights = (padded @ keys.transpose(1, 2)) * (queries.shape[1] ** -.5)
        weights = weights.masked_fill(~valid[:, None, :], torch.finfo(weights.dtype).min).softmax(-1)
        related = (weights @ values)[owners, cols]
        return self.readout(torch.cat((related, related * queries), dim=1)).flatten()

    def critic(self, states, queries, sizes):
        mean = torch.segment_reduce(queries, 'mean', lengths=sizes)
        peak = torch.segment_reduce(queries, 'max', lengths=sizes)
        return self.menu_value(torch.cat((states, mean, peak), 1)).flatten()


def add_card_readout(model, states, actions, base, owners, counts, tokens, layout):
    module = model.decision_context
    raw = actions[:, :model.trunk.action_encoder[0].in_features]
    queries = module.queries(states, raw, actions[:, -72:], owners)
    return base + module.read_cards(model.trunk, queries, owners, counts, tokens, layout)
