"""Replay each seat's observations through the current trunk for end-to-end PPO."""

import numpy as np
import torch
from torch import nn
from torch.distributions import Categorical

from fit import key_credit_batch, key_gap, normalize_advantages
from policy import LEGACY_MENU_DIM, SEMANTIC_DIM


class SeatHistory:
    def __init__(self, record_house_zones=False):
        self.frames = []
        self.decisions = []
        self.house_actions = []
        self.house_cards = []
        self.house_zones = [] if record_house_zones else None
        self.action_count = 0

    def append(self, frames, menu):
        self.frames.extend(frames)
        self.decisions.append(len(self.frames) - 1)
        if (menu.values[:, 12] == 1).all():
            frame = frames[-1]
            visible = (frame.zones == 1) | (
                ((frame.zones == 3) | (frame.zones == 4)) & (frame.card_values[:, 0] > 0)
            )
            houses = frame.card_values[visible, 17:32]
            for i, house in enumerate(menu.values[:, 22:37].argmax(1)):
                ids = frame.card_ids[visible][houses[:, house] == 1]
                self.house_actions.extend([self.action_count + i] * len(ids))
                self.house_cards.extend(ids)
                if self.house_zones is not None:
                    self.house_zones.extend(frame.zones[visible][houses[:, house] == 1])
        self.action_count += len(menu)

    def pack(self):
        n = np.array([len(f.card_ids) for f in self.frames], dtype=np.int32)
        width = self.frames[0].card_values.shape[1]
        tokens = np.empty((int(n.sum()), width + 2), np.float32)
        offset = 0
        for frame, size in zip(self.frames, n):
            rows = tokens[offset:offset + size]
            rows[:, 0] = frame.card_ids
            rows[:, 1] = frame.zones
            rows[:, 2:] = frame.card_values
            offset += size
        keys = tokens.view(np.dtype((np.void, tokens.strides[0]))).ravel()
        _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
        return dict(frame_globals=np.stack([f.globals for f in self.frames]),
                    frame_sizes=n, frame_tokens=tokens[first],
                    frame_indices=inverse.astype(np.int32).reshape(-1),
                    decision_frames=np.asarray(self.decisions, np.int32),
                    house_actions=np.asarray(self.house_actions, np.int32),
                    house_cards=np.asarray(self.house_cards, np.int32),
                    **({"house_zones": np.asarray(self.house_zones, np.uint8)}
                       if self.house_zones is not None else {}))


def house_zones(ep):
    if "house_zones" in ep:
        return ep["house_zones"]
    # Older archives contain the same identities and zones in the decision frames.
    # Recover the optional sparse column once per seat, preserving physical duplicates.
    offsets = np.r_[0, np.cumsum(ep["frame_sizes"])]
    actions = ep["actions"]
    rows = []
    ids = []
    menu_start = 0
    for decision, count in zip(ep["decision_frames"], ep["sizes"], strict=True):
        menu = actions[menu_start:menu_start + count]
        menu_start += count
        if not (menu[:, 12] == 1).all():
            continue
        tokens = ep["frame_tokens"][ep["frame_indices"][offsets[decision]:offsets[decision + 1]]]
        zones = tokens[:, 1]
        eligible = (zones == 1) | (((zones == 3) | (zones == 4)) & (tokens[:, 2] > 0))
        for house in menu[:, 22:37].argmax(1):
            members = tokens[eligible & (tokens[:, 19 + house] == 1)]
            rows.extend(members[:, 1])
            ids.extend(members[:, 0])
    if not np.array_equal(ids, ep["house_cards"]):
        raise ValueError("House card membership differs from archived observation")
    ep["house_zones"] = np.asarray(rows, np.uint8)
    return ep["house_zones"]


def weighted_house_cards(model, cards, zones, states, card_owners):
    # Project each house decision's state once, even when several houses contain many cards.
    decisions, inverse = torch.unique_consecutive(card_owners, return_inverse=True)
    weights = model.house_gate(cards, model.trunk.zone_embedding(zones), states[decisions], inverse)
    return cards * weights


def attach_trunk(model, trunk):
    # The legacy value head is retained for exact serialization. The active value
    # function is model.value and there is no loss/output connected to the old head.
    trunk.value_head.requires_grad_(False)
    model.trunk = trunk


def archived_action_tail(model, actions):
    # Raw features after the three behavior-time embedding blocks are width-independent.
    suffix = 17 + 4 * model.card_facts.shape[1] + model.extra_width + 2 + SEMANTIC_DIM
    archived_width = actions.shape[1] - LEGACY_MENU_DIM - suffix
    if archived_width <= 0 or archived_width % 3:
        raise ValueError("Malformed archived action embedding layout")
    return actions[:, -suffix:]


def replay(model, ep):
    as_tensor = torch.as_tensor
    trunk = model.trunk
    tokens = as_tensor(ep["frame_tokens"])
    ids, zones = tokens[:, 0].long(), tokens[:, 1].long()
    cards = trunk.card_encoder(torch.cat((trunk.card_embedding(ids),
                                          trunk.zone_embedding(zones), tokens[:, 2:]), 1))
    sizes = as_tensor(ep["frame_sizes"]).long()
    globals_ = as_tensor(ep["frame_globals"])
    if len(sizes) != len(globals_) or int(sizes.sum()) != len(ep["frame_indices"]):
        raise ValueError("Invalid seat frame inventory")
    # Segment reductions avoid allocating [frames, largest-frame, hidden] tensors.
    gathered = cards[as_tensor(ep["frame_indices"]).long()]
    means = torch.segment_reduce(gathered, "sum", lengths=sizes) / sizes.clamp_min(1)[:, None]
    maxima = torch.segment_reduce(gathered, "max", lengths=sizes)
    maxima = torch.where(sizes[:, None] > 0, maxima, 0.)
    events = trunk.event_encoder(torch.cat((globals_, means, maxima), 1))
    memory, _ = trunk.memory(events[None])
    steps = as_tensor(ep["decision_frames"]).long()
    states = torch.cat((memory[0, steps], globals_[steps]), 1)
    counts = as_tensor(ep["sizes"]).long()
    owners = torch.arange(len(counts)).repeat_interleave(counts)
    cached = as_tensor(ep["actions"])
    indices = cached[:, -SEMANTIC_DIM-2:-SEMANTIC_DIM].long()
    src = trunk.card_embedding(indices[:, 0])
    dst = trunk.card_embedding(indices[:, 1])
    house_idx = as_tensor(ep["house_actions"]).long()
    members = trunk.card_embedding(as_tensor(ep["house_cards"]).long())
    if hasattr(model, "house_gate") and len(house_idx):
        members = weighted_house_cards(model, members, as_tensor(house_zones(ep)).long(), states, owners[house_idx])
    house = torch.zeros_like(src).index_add(0, house_idx, members)
    house = house / torch.bincount(house_idx, minlength=len(house)).clamp_min(1).sqrt()[:, None]
    actions = torch.cat((cached[:, :LEGACY_MENU_DIM], src, dst, house,
                         archived_action_tail(model, cached)), 1)
    raw_actions = trunk.action_encoder(actions[:, :LEGACY_MENU_DIM + 2*src.shape[1]])
    context = memory[0, steps][owners]
    base = trunk.action_score(torch.cat((context, raw_actions, context * raw_actions), 1)).flatten()
    base = base.masked_fill(actions[:, 12] == 1, 0)
    if hasattr(model, "decision_context"):
        from decision_context import card_layout, add_card_readout
        layout = card_layout(ep["frame_sizes"], ep["frame_indices"], ep["decision_frames"], ep["frame_tokens"])
        base = add_card_readout(model, states, actions, base, owners, counts, tokens, as_tensor(layout))
    logits, values = model(states, actions, base, owners)
    slots = torch.arange(int(counts.max()))
    offsets = counts.cumsum(0) - counts
    positions = (offsets[:, None] + slots).clamp_max(len(logits) - 1)
    dist = Categorical(logits=logits[positions].masked_fill(slots >= counts[:, None], -torch.inf),
                       validate_args=False)
    return dist.log_prob(as_tensor(ep["choices"]).long()), values, dist.entropy()


def fit_recurrent(model, optimizer, episodes, credit, round_id, traced_targets, *, replay_seats=4):
    device = model.action.weight.device
    if replay_seats < 1:
        raise ValueError("Replay seats must be positive")
    seat_batch = replay_seats if device.type == "cuda" else 1

    if device.type == "cuda":
        from grouped_replay import prepare_replay_seats, replay_prepared
        prepared = prepare_replay_seats(model, episodes)

    def batch(indices):
        if device.type != "cuda":
            return replay(model, episodes[indices[0]])
        return replay_prepared(model, [prepared[i] for i in indices])

    def gather(tensors, indices):
        if len(indices) == 1:
            return tensors[indices[0]].to(device)
        return torch.cat([tensors[i] for i in indices]).to(device)

    lengths = [len(ep["choices"]) for ep in episodes]
    old = [torch.as_tensor(ep["old"]) for ep in episodes]
    reference, advantages, targets, corrections, ratios = [], [], [], [], []
    with torch.no_grad():
        for start in range(0, len(episodes), seat_batch):
            group = range(start, min(start + seat_batch, len(episodes)))
            logp, value, _ = batch(group)
            split = lengths[start:group.stop]
            for i, logp_i, value_i in zip(group, logp.cpu().split(split), value.cpu().split(split), strict=True):
                ep = episodes[i]
                log_ratio = logp_i - old[i]
                rho = log_ratio.clamp(max=0).exp().numpy()
                keys = key_gap(ep["states"])
                adv, target = traced_targets(value_i.numpy(), credit["weight"] * keys, ep["reward"], rho)
                reference.append(logp_i)
                advantages.append(adv)
                targets.append(torch.from_numpy(target))
                corrections.append((-log_ratio).clamp(max=np.log(2.)).exp())
                ratios.append(log_ratio)

    normalized = torch.from_numpy(normalize_advantages(np.concatenate(advantages))).split(lengths)
    _, new_credit = key_credit_batch(episodes, **credit)
    rng = np.random.default_rng(781312 + round_id)
    total = sum(lengths)
    for _ in range(2):
        kl = 0.
        groups = []
        chunk, n = [], 0
        for i in rng.permutation(len(episodes)):
            chunk.append(i)
            n += lengths[i]
            if n >= 384:
                groups.append(chunk)
                chunk, n = [], 0
        if chunk:
            groups.append(chunk)
        for group in groups:
            optimizer.zero_grad(set_to_none=True)
            decisions = sum(lengths[i] for i in group)
            # Split only for memory. All sub-batches share one denominator and one Adam step.
            for start in range(0, len(group), seat_batch):
                indices = group[start:start + seat_batch]
                logp, value, entropy = batch(indices)
                ratio = gather(corrections, indices) * (logp - gather(old, indices)).clamp(-20, 20).exp()
                adv = gather(normalized, indices)
                obj = torch.minimum(ratio * adv, ratio.clamp(.84, 1.16) * adv)
                loss = (-obj.sum() - .003 * entropy.sum()
                        + .25 * (value - gather(targets, indices)).square().sum()) / decisions
                loss.backward()
                dl = logp.detach() - gather(reference, indices)
                term = (dl.exp() - 1 - dl).sum()
                kl += float(term) if device.type == "cpu" else term
            nn.utils.clip_grad_norm_(model.parameters(), 1., error_if_nonfinite=True)
            optimizer.step()
        kl = float(kl)
        if kl / total > .025:
            break
    logratios = torch.cat(ratios)
    result = dict(key_credit=new_credit, mean_trace_ratio=float(logratios.clamp(max=0).exp().mean()),
                  mean_abs_behavior_log_ratio=float(logratios.abs().mean()), reference_kl=kl / total,
                  recurrent_ppo=True)
    if device.type == "cuda":
        result.update(replay_schedule="padded-independent-seats", learner_device=str(device))
    return result
