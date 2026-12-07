"""Evaluate several player-local observation streams with one frozen behavior policy."""

import torch
from torch.nn.utils.rnn import PackedSequence

from kf_learning.data import Candidates, Frame
from kf_learning.model import PolicyNetwork


class BatchedInference:
    def __init__(self, model: PolicyNetwork):
        self.model = model

    def _validate_memory(self, memories: torch.Tensor, count: int):
        if memories.shape != (1, count, self.model.config.hidden_dim):
            raise ValueError("Expected one GRU memory per requested stream")
        if memories.device != self.model.device:
            raise ValueError("GRU memories must be on the policy device")

    def _encode_events(self, frames: list[Frame]) -> torch.Tensor:
        """Apply the frozen per-frame encoder before arranging the GRU batch."""
        model = self.model
        globals_tensor, card_ids, zones, values, mask = model._frames(frames)
        cards = model.card_encoder(torch.cat((
            model.card_embedding(card_ids), model.zone_embedding(zones), values
        ), dim=-1))
        present = mask.unsqueeze(-1)
        counts = mask.sum(dim=1, keepdim=True).clamp_min(1)
        means = (cards * present).sum(dim=1) / counts
        maximum = cards.masked_fill(~present, -torch.inf).amax(dim=1)
        maximum = torch.where(mask.any(dim=1, keepdim=True), maximum, torch.zeros_like(maximum))
        return model.event_encoder(torch.cat((globals_tensor, means, maximum), dim=-1))

    @torch.no_grad()
    def encode(self, sequences: list[list[Frame]], memories: torch.Tensor) -> torch.Tensor:
        """Advance each stream from its own memory, skipping streams with no new frames."""
        self._validate_memory(memories, len(sequences))
        slots = [index for index, frames in enumerate(sequences) if frames]
        if not slots:
            return memories

        # In a packed GRU each time step contains the still-active streams in the
        # same order. The returned final state is each stream's last real event.
        slots.sort(key=lambda index: len(sequences[index]), reverse=True)
        lengths = [len(sequences[index]) for index in slots]
        index = None
        initial = memories
        if slots != list(range(len(sequences))):
            index = torch.tensor(slots, dtype=torch.long, device=memories.device)
            initial = memories.index_select(1, index)
        if lengths[0] == lengths[-1]:
            frames = [frame for slot in slots for frame in sequences[slot]]
            events = self._encode_events(frames).reshape(len(slots), lengths[0], -1)
        else:
            frames = []
            batch_sizes = []
            active = len(slots)
            for step in range(lengths[0]):
                while lengths[active - 1] <= step:
                    active -= 1
                batch_sizes.append(active)
                frames.extend(sequences[slot][step] for slot in slots[:active])
            events = PackedSequence(
                self._encode_events(frames), torch.tensor(batch_sizes, dtype=torch.long, device="cpu")
            )
        _, final = self.model.memory(events, initial)
        return final if index is None else memories.index_copy(1, index, final)

    @torch.no_grad()
    def choose(
        self, memories: torch.Tensor, candidates: list[Candidates],
        generators: list[torch.Generator], greedy: bool = False,
    ) -> list[tuple[int, float, float]]:
        """Score legal menus together and sample each actual menu with its game's CPU RNG."""
        self._validate_memory(memories, len(candidates))
        if len(generators) != len(candidates):
            raise ValueError("Expected one game RNG per candidate menu")
        if not candidates:
            return []

        # score_candidates builds the mask from nonempty, already validated menus.
        # Avoid a device synchronization inside Categorical's argument validation.
        logits, mask, values = self.model.score_candidates(memories[0], candidates)
        legal_logits = logits.masked_fill(~mask, -torch.inf)
        distribution = torch.distributions.Categorical(
            logits=legal_logits, validate_args=False
        )
        log_probabilities = distribution.logits
        if greedy:
            chosen = legal_logits.argmax(dim=-1, keepdim=True)
            result = torch.cat((
                chosen, log_probabilities.gather(1, chosen), values.unsqueeze(1)
            ), dim=1).cpu().tolist()
            return [(int(action), logp, value) for action, logp, value in result]

        # Transfer all rows once. Slicing out padded entries before sampling also
        # preserves the generator state when a different game changes batch width.
        width = logits.shape[1]
        rows = torch.cat((distribution.probs, log_probabilities, values.unsqueeze(1)), dim=1).cpu()
        result = []
        for row, menu, generator in zip(rows, candidates, generators, strict=True):
            probabilities = row[:len(menu)].double()
            chosen = int(torch.multinomial(probabilities, 1, generator=generator).item())
            result.append((chosen, float(row[width + chosen]), float(row[-1])))
        return result
