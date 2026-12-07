"""Player-local GRU with structured public cards and variable legal-action scores."""

from dataclasses import asdict, dataclass

import numpy as np
import torch
from torch import nn

from .data import Candidates, Frame, Trajectory


@dataclass(frozen=True)
class ModelConfig:
    card_vocab_size: int
    global_dim: int = 64
    card_dim: int = 40
    action_dim: int = 64
    zones: int = 32
    embedding_dim: int = 48
    hidden_dim: int = 128

    def to_dict(self) -> dict:
        return asdict(self)


def masked_distribution(logits: torch.Tensor, mask: torch.Tensor):
    if logits.shape != mask.shape or mask.dtype != torch.bool:
        raise ValueError("Candidate logits and boolean mask must have matching shapes")
    if not bool(mask.any(dim=-1).all()):
        raise ValueError("Every nonterminal decision needs at least one legal candidate")
    return torch.distributions.Categorical(logits=logits.masked_fill(~mask, -torch.inf))


class PolicyNetwork(nn.Module):
    def __init__(self, config: ModelConfig, *, zone_dim: int = 8):
        super().__init__()
        self.config = config
        hidden = config.hidden_dim
        embedding = config.embedding_dim
        self.card_embedding = nn.Embedding(config.card_vocab_size, embedding, padding_idx=0)
        self.zone_embedding = nn.Embedding(config.zones, zone_dim, padding_idx=0)
        self.card_encoder = nn.Sequential(
            nn.Linear(embedding + zone_dim + config.card_dim, hidden),
            nn.Tanh(),
            nn.Linear(hidden, hidden),
            nn.Tanh(),
        )
        self.event_encoder = nn.Sequential(
            nn.Linear(config.global_dim + hidden * 2, hidden),
            nn.Tanh(),
        )
        self.memory = nn.GRU(hidden, hidden, batch_first=True)
        self.action_encoder = nn.Sequential(
            nn.Linear(config.action_dim + embedding * 2, hidden),
            nn.Tanh(),
            nn.Linear(hidden, hidden),
            nn.Tanh(),
        )
        self.action_score = nn.Sequential(
            nn.Linear(hidden * 3, hidden),
            nn.Tanh(),
            nn.Linear(hidden, 1),
        )
        self.value_head = nn.Sequential(nn.Linear(hidden, 64), nn.Tanh(), nn.Linear(64, 1))

    @property
    def device(self) -> torch.device:
        return next(self.parameters()).device

    def initial_memory(self) -> torch.Tensor:
        return torch.zeros(1, 1, self.config.hidden_dim, device=self.device)

    def _frames(self, frames: list[Frame]):
        if not frames:
            raise ValueError("At least one visible frame is required")
        maximum = max(1, max(len(frame.card_ids) for frame in frames))
        count = len(frames)
        globals_array = np.stack([frame.globals for frame in frames])
        card_ids = np.zeros((count, maximum), dtype=np.int64)
        zones = np.zeros((count, maximum), dtype=np.int64)
        values = np.zeros((count, maximum, self.config.card_dim), dtype=np.float32)
        mask = np.zeros((count, maximum), dtype=np.bool_)
        for index, frame in enumerate(frames):
            size = len(frame.card_ids)
            if frame.globals.shape != (self.config.global_dim,):
                raise ValueError("Unexpected global feature shape")
            if frame.card_values.shape != (size, self.config.card_dim):
                raise ValueError("Unexpected card feature shape")
            card_ids[index, :size] = frame.card_ids
            zones[index, :size] = frame.zones
            values[index, :size] = frame.card_values
            mask[index, :size] = True
        return tuple(torch.as_tensor(array, device=self.device) for array in (
            globals_array, card_ids, zones, values, mask
        ))

    def encode_frames(self, frames: list[Frame], memory: torch.Tensor | None = None):
        globals_tensor, card_ids, zones, values, mask = self._frames(frames)
        cards = self.card_encoder(torch.cat((
            self.card_embedding(card_ids), self.zone_embedding(zones), values
        ), dim=-1))
        counts = mask.sum(dim=1, keepdim=True).clamp_min(1)
        means = (cards * mask.unsqueeze(-1)).sum(dim=1) / counts
        maximum = cards.masked_fill(~mask.unsqueeze(-1), -torch.inf).amax(dim=1)
        maximum = torch.where(mask.any(dim=1, keepdim=True), maximum, torch.zeros_like(maximum))
        encoded = self.event_encoder(torch.cat((globals_tensor, means, maximum), dim=-1))
        if memory is None:
            memory = self.initial_memory()
        states, final_memory = self.memory(encoded.unsqueeze(0), memory)
        return states.squeeze(0), final_memory

    def score_candidates(self, states: torch.Tensor, candidates: list[Candidates]):
        if len(candidates) != states.shape[0] or not candidates:
            raise ValueError("One state is required for each candidate menu")
        maximum = max(len(menu) for menu in candidates)
        if maximum == 0 or any(len(menu) == 0 for menu in candidates):
            raise ValueError("Cannot score an empty candidate menu")
        count = len(candidates)
        values = np.zeros((count, maximum, self.config.action_dim), dtype=np.float32)
        sources = np.zeros((count, maximum), dtype=np.int64)
        targets = np.zeros((count, maximum), dtype=np.int64)
        mask = np.zeros((count, maximum), dtype=np.bool_)
        for index, menu in enumerate(candidates):
            size = len(menu)
            if menu.values.shape != (size, self.config.action_dim):
                raise ValueError("Unexpected action feature shape")
            values[index, :size] = menu.values
            sources[index, :size] = menu.source_ids
            targets[index, :size] = menu.target_ids
            mask[index, :size] = True
        values, sources, targets, mask = (
            torch.as_tensor(array, device=self.device) for array in (values, sources, targets, mask)
        )
        actions = self.action_encoder(torch.cat((
            values, self.card_embedding(sources), self.card_embedding(targets)
        ), dim=-1))
        contexts = states.unsqueeze(1).expand(-1, maximum, -1)
        logits = self.action_score(torch.cat((contexts, actions, contexts * actions), dim=-1)).squeeze(-1)
        return logits, mask, self.value_head(states).squeeze(-1)

    def trajectory_outputs(self, trajectory: Trajectory):
        """Rebuild memory from the start under the current weights for every update."""
        states, _ = self.encode_frames(trajectory.frames)
        indices = torch.tensor(
            [decision.event_index for decision in trajectory.decisions],
            dtype=torch.long,
            device=self.device,
        )
        if not len(indices):
            raise ValueError("A training trajectory must have selectable decisions")
        selected_states = states.index_select(0, indices)
        return self.score_candidates(
            selected_states, [decision.candidates for decision in trajectory.decisions]
        )

    @torch.no_grad()
    def choose(self, memory: torch.Tensor, candidates: Candidates, generator: torch.Generator, greedy=False):
        logits, mask, values = self.score_candidates(memory[0], [candidates])
        distribution = masked_distribution(logits, mask)
        if greedy:
            chosen = int(logits.masked_fill(~mask, -torch.inf).argmax(dim=-1).item())
        else:
            chosen = int(torch.multinomial(
                distribution.probs[0].detach().cpu().double(), 1, generator=generator
            ).item())
        action = torch.tensor([chosen], dtype=torch.long, device=self.device)
        return chosen, float(distribution.log_prob(action).item()), float(values.item())
