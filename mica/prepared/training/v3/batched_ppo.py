"""Chunk whole player trajectories for the synchronous v3 benchmark's PPO update."""

import math

import numpy as np
import torch
from torch.nn.utils.rnn import PackedSequence

from kf_learning.optim import terminal_gae
from v3.batched_inference import BatchedInference
from v3.compact_replay import CompactReplay
from v3.learner.rewards import KEY_AMBER, TERMINAL, update_with_reward, with_potential


SEQUENCE_COUNTS = (1, 2, 4, 8, 16, 32, 64)


class ReplayChunk:
    """One packed GRU graph, with outputs gathered in original trajectory and decision order."""

    def __init__(self, trajectories, device, compact=False):
        order = sorted(range(len(trajectories)), key=lambda i: len(trajectories[i].frames), reverse=True)
        lengths = [len(trajectories[i].frames) for i in order]
        if not lengths or lengths[-1] == 0:
            raise ValueError("A PPO stream needs at least one visible frame")
        ranks = {slot: rank for rank, slot in enumerate(order)}
        starts = []
        sizes = []
        self.frames = []
        active = len(order)
        for step in range(lengths[0]):
            while lengths[active - 1] <= step:
                active -= 1
            starts.append(len(self.frames))
            sizes.append(active)
            self.frames.extend(trajectories[i].frames[step] for i in order[:active])
        self.batch_sizes = torch.tensor(sizes, dtype=torch.long, device="cpu")

        indices, decisions, potentials = [], [], []
        for slot, trajectory in enumerate(trajectories):
            for decision in trajectory.decisions:
                if not 0 <= decision.event_index < len(trajectory.frames):
                    raise ValueError("Decision refers to a missing player frame")
                if not 0 <= decision.chosen < len(decision.candidates):
                    raise ValueError("Recorded choice is outside its legal menu")
                indices.append(starts[decision.event_index] + ranks[slot])
                decisions.append(decision)
            potentials.extend(getattr(trajectory, "potentials", ()))
        self.indices = torch.tensor(indices, dtype=torch.long, device=device)
        self.menus = [d.candidates for d in decisions]
        self.actions = torch.tensor([d.chosen for d in decisions], dtype=torch.long, device=device)
        self.old_logp = torch.tensor([d.old_log_probability for d in decisions], dtype=torch.float32, device=device)
        self.potentials = torch.tensor(potentials, dtype=torch.float32, device=device) if potentials else None

        self.compact = CompactReplay(self.frames, self.menus, device) if compact else None

    def outputs(self, model):
        events = self.compact.encode(model) if self.compact else BatchedInference(model)._encode_events(self.frames)
        # PackedSequence.data has exactly the same row order on input and output.
        states, _ = model.memory(PackedSequence(events, self.batch_sizes))
        selected = states.data.index_select(0, self.indices)
        if self.compact:
            logits, values = self.compact.score(model, selected)
        else:
            logits, mask, values = model.score_candidates(selected, self.menus)
            logits = logits.masked_fill(~mask, -torch.inf)
        if self.potentials is not None:
            values = values + self.potentials
        # Menus and chosen indices were validated on the host. Skip implicit GPU
        # synchronizations in distribution argument validation.
        distribution = torch.distributions.Categorical(
            logits=logits, validate_args=False
        )
        return distribution, values


@torch.no_grad()
def verify_behavior(model, chunks):
    errors = []
    for chunk in chunks:
        distribution, _ = chunk.outputs(model)
        logp = distribution.log_prob(chunk.actions)
        errors.append((logp - chunk.old_logp).abs().max())
    error = torch.stack(errors).max().item()
    if not math.isfinite(error) or error > 2e-4:
        raise ValueError(f"Stored behavior log probabilities do not reproduce: {error}")
    return error


def update_learner(model, optimizer, trajectories, epochs, spec, sequences=1, compact=False):
    """Preserve the reference update at one sequence and one Adam step per full epoch."""
    if sequences not in SEQUENCE_COUNTS:
        raise ValueError(f"Unsupported number of learner sequences: {sequences}")
    if sequences == 1 and not compact:
        return update_with_reward(model, optimizer, trajectories, epochs, spec)
    trajectories = [t for t in trajectories if t.decisions]
    if not trajectories or any(t.reward not in (-1.0, 1.0) for t in trajectories):
        raise ValueError("PPO requires complete natural episodes with player-local terminal rewards")
    if spec["profile"] == KEY_AMBER:
        # This shifts stored values for GAE. ReplayChunk adds the corresponding
        # potential back to predicted values, as in the frozen PotentialValueView.
        trajectories = [with_potential(t, spec) for t in trajectories]
    elif spec["profile"] != TERMINAL:
        raise ValueError("Unsupported PPO reward profile")

    advantages, returns = [], []
    for trajectory in trajectories:
        advantage, target = terminal_gae([d.old_value for d in trajectory.decisions], trajectory.reward)
        advantages.append(advantage)
        returns.append(target)
    all_advantages = np.concatenate(advantages)
    mean = float(all_advantages.mean())
    scale = max(float(all_advantages.std()), 1e-8)
    count = len(all_advantages)
    chunks, labels = [], []
    for start in range(0, len(trajectories), sequences):
        group = slice(start, start + sequences)
        chunks.append(ReplayChunk(trajectories[group], model.device, compact))
        labels.append((
            torch.as_tensor((np.concatenate(advantages[group]) - mean) / scale, device=model.device),
            torch.as_tensor(np.concatenate(returns[group]), device=model.device),
        ))
    # Compact replay checks the log probabilities from the actual first training
    # forward pass. No optimizer step happens until every chunk has passed.
    behavior_error = verify_behavior(model, chunks) if not compact or epochs < 1 else 0.0

    history = []
    metric_names = ("policy_loss", "value_loss", "entropy", "approximate_kl")
    for epoch in range(epochs):
        optimizer.zero_grad(set_to_none=True)
        behavior_errors = []
        totals = torch.zeros(len(metric_names) + 1, dtype=torch.float64, device=model.device)
        for chunk, (advantage, target) in zip(chunks, labels, strict=True):
            distribution, values = chunk.outputs(model)
            log_ratio = distribution.log_prob(chunk.actions) - chunk.old_logp
            if compact and epoch == 0:
                behavior_errors.append(log_ratio.detach().abs().max())
            ratio = log_ratio.exp()
            policy_loss = -torch.minimum(ratio * advantage, ratio.clamp(0.8, 1.2) * advantage).sum() / count
            value_loss = 0.5 * (values - target).square().sum() / count
            entropy = distribution.entropy().sum() / count
            loss = policy_loss + 0.5 * value_loss - 0.01 * entropy
            loss.backward()
            with torch.no_grad():
                kl_sum = ((ratio - 1) - log_ratio).sum()
                totals += torch.stack((policy_loss, value_loss, entropy, kl_sum, loss)).double()

        # Check all chunk reductions and the full clipped-gradient norm before
        # mutating weights or Adam state. This requires one device read per epoch.
        norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 0.5)
        checks = [totals, norm.reshape(1)]
        if behavior_errors:
            checks.append(torch.stack(behavior_errors).amax().reshape(1))
        policy_loss, value_loss, entropy, kl_sum, loss_sum, norm, *gate = torch.cat(checks).tolist()
        if gate:
            behavior_error, = gate
            if not math.isfinite(behavior_error) or behavior_error > 2e-4:
                optimizer.zero_grad(set_to_none=True)
                raise ValueError(f"Stored behavior log probabilities do not reproduce: {behavior_error}")

        metrics = dict(zip(metric_names, (policy_loss, value_loss, entropy, kl_sum / count), strict=True))
        if not all(math.isfinite(value) for value in (*metrics.values(), loss_sum, norm)):
            optimizer.zero_grad(set_to_none=True)
            raise FloatingPointError("Non-finite PPO loss or gradient")
        optimizer.step()
        metrics.update(gradient_norm=norm, epoch=epoch)
        history.append(metrics)
        if metrics["approximate_kl"] > 0.03:
            break

    # Each graph is released after that chunk's backward. Report actual padded
    # dimensions as well as the benchmark's run-wide CUDA allocator high-water mark.
    batching = {
        "input_layout": "compact" if compact else "padded",
        "real_card_slots": sum(len(f.card_ids) for c in chunks for f in c.frames),
        "real_action_slots": sum(len(m) for c in chunks for m in c.menus),
        "sequences_per_chunk": sequences, "chunks": len(chunks),
        "max_chunk_frames": max(len(chunk.frames) for chunk in chunks),
        "max_chunk_decisions": max(len(chunk.menus) for chunk in chunks),
        "max_padded_card_slots": max(len(chunk.frames) * max(1, max(len(f.card_ids) for f in chunk.frames))
                                     for chunk in chunks),
        "max_padded_action_slots": max(len(chunk.menus) * max(map(len, chunk.menus)) for chunk in chunks),
    }
    if model.device.type == "cuda":
        batching.update(cuda_peak_allocated_bytes_so_far=torch.cuda.max_memory_allocated(model.device),
                        cuda_peak_reserved_bytes_so_far=torch.cuda.max_memory_reserved(model.device))
    return {"decisions": count, "behavior_logp_max_error": behavior_error, "epochs": history,
            "trajectory_batching": batching}
