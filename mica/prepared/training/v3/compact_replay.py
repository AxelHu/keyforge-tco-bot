"""Stage real card and action rows once per on-policy PPO update."""

import numpy as np
import torch


class CompactReplay:
    def __init__(self, frames, menus, device):
        def tensor(array):
            return torch.as_tensor(array, device=device)

        for frame in frames:
            count = len(frame.card_ids)
            if (frame.card_ids.shape != (count,) or frame.zones.shape != (count,)
                    or frame.card_values.ndim != 2 or frame.card_values.shape[0] != count
                    or frame.globals.ndim != 1):
                raise ValueError("Inconsistent card rows in compact replay frame")
        for menu in menus:
            if (menu.values.ndim != 2 or menu.source_ids.shape != (len(menu),)
                    or menu.target_ids.shape != (len(menu),)):
                raise ValueError("Inconsistent action rows in compact replay menu")

        self.globals = tensor(np.stack([f.globals for f in frames]))
        self.card_counts = tensor(np.array([len(f.card_ids) for f in frames], dtype=np.int64))
        self.card_ids = tensor(np.concatenate([f.card_ids for f in frames]))
        self.zones = tensor(np.concatenate([f.zones for f in frames]))
        self.cards = tensor(np.concatenate([f.card_values for f in frames]))
        counts = np.array([len(menu) for menu in menus], dtype=np.int64)
        if not len(counts) or counts.min() < 1:
            raise ValueError("Compact replay requires a legal menu for each decision")
        self.actions = tensor(np.concatenate([m.values for m in menus]))
        self.sources = tensor(np.concatenate([m.source_ids for m in menus]))
        self.targets = tensor(np.concatenate([m.target_ids for m in menus]))
        self.decision_rows = tensor(np.repeat(np.arange(len(menus), dtype=np.int64), counts))
        # Only scalar logits are padded for the existing masked categorical loss.
        columns = np.arange(counts.max())
        starts = counts.cumsum() - counts
        self.logit_indices = tensor(np.where(columns < counts[:, None], starts[:, None] + columns, counts.sum()))

    def encode(self, model):
        embeddings = model.card_encoder(torch.cat((
            model.card_embedding(self.card_ids), model.zone_embedding(self.zones), self.cards,
        ), dim=-1))
        sums = torch.segment_reduce(embeddings, "sum", lengths=self.card_counts)
        maximum = torch.segment_reduce(embeddings, "max", lengths=self.card_counts)
        counts = self.card_counts.unsqueeze(1)
        means = sums / counts.clamp_min(1)
        maximum = torch.where(counts > 0, maximum, torch.zeros_like(maximum))
        return model.event_encoder(torch.cat((self.globals, means, maximum), dim=-1))

    def score(self, model, states):
        actions = model.action_encoder(torch.cat((
            self.actions, model.card_embedding(self.sources), model.card_embedding(self.targets),
        ), dim=-1))
        contexts = states.index_select(0, self.decision_rows)
        real_logits = model.action_score(torch.cat((contexts, actions, contexts * actions), dim=-1)).flatten()
        logits = torch.cat((real_logits, real_logits.new_full((1,), -torch.inf)))[self.logit_indices]
        return logits, model.value_head(states).squeeze(-1)
