"""Replay independent seats together. Padding occurs only after the final frame of each seat."""

import numpy as np
import torch
from torch.distributions import Categorical
from torch.nn.utils.rnn import pad_sequence

from policy import LEGACY_MENU_DIM, SEMANTIC_DIM
from recurrent_ppo import archived_action_tail, house_zones, weighted_house_cards


def prepare_replay_seats(model, episodes):
    """Retain only immutable inputs. Every replay recomputes embeddings, memory and logits."""
    device = model.action.weight.device
    prepared = []
    for ep in episodes:
        sizes = ep["frame_sizes"]
        if (len(sizes) != len(ep["frame_globals"]) or np.any(sizes < 0)
                or sizes.sum() != len(ep["frame_indices"])):
            raise ValueError("Invalid seat frame inventory")
        actions = ep["actions"]
        house = ep["house_actions"].astype(np.int64, copy=False)
        prepared.append(dict(
            frame_tokens=torch.as_tensor(ep["frame_tokens"]),
            frame_globals=torch.as_tensor(ep["frame_globals"]),
            # The three archived embedding blocks are replaced by trainable outputs.
            actions=torch.from_numpy(np.concatenate((actions[:, :LEGACY_MENU_DIM],
                                                     archived_action_tail(model, actions)), axis=1)),
            frame_sizes=sizes,
            frame_indices=ep["frame_indices"],
            decision_frames=ep["decision_frames"],
            menu_sizes=ep["sizes"],
            owners=np.repeat(np.arange(len(ep["sizes"])), ep["sizes"]),
            house_actions=house,
            house_counts=np.bincount(house, minlength=len(actions)),
            house_cards=ep["house_cards"],
            house_zones=house_zones(ep) if hasattr(model, "house_gate") and len(house) else np.empty(0, np.int64),
            choices=ep["choices"],
        ))
        if hasattr(model, "decision_context"):
            from decision_context import card_layout
            prepared[-1]["visible_cards"] = card_layout(sizes, ep["frame_indices"], ep["decision_frames"], ep["frame_tokens"])
    columns = ("frame_tokens", "frame_globals", "actions")
    if device.type == "cuda":
        nbytes = sum(seat[key].nbytes for seat in prepared for key in columns)
        # Leave most of the free memory for activations and other GPU users.
        if nbytes <= torch.cuda.mem_get_info(device)[0] // 8:
            try:
                resident = {}
                for key in columns:
                    values = [seat[key] for seat in prepared]
                    resident[key] = torch.cat(values).to(device).split([len(v) for v in values])
            except torch.cuda.OutOfMemoryError:
                # Another user may have allocated memory after the capacity check.
                resident.clear()
            for key, values in resident.items():
                for seat, value in zip(prepared, values, strict=True):
                    seat[key] = value
    return prepared


def replay_group(model, episodes):
    return replay_prepared(model, prepare_replay_seats(model, episodes))


def replay_prepared(model, seats):
    trunk = model.trunk
    device = model.action.weight.device

    def joined(key):
        return torch.cat([seat[key] for seat in seats]).to(device, non_blocking=True)

    def shifted(key, lengths):
        offsets = np.cumsum([0, *lengths[:-1]])
        return np.concatenate([seat[key] + offset for seat, offset in zip(seats, offsets, strict=True)])

    def column(key):
        return np.concatenate([seat[key] for seat in seats])

    frame_counts = [len(seat["frame_sizes"]) for seat in seats]
    token_counts = [len(seat["frame_tokens"]) for seat in seats]
    action_counts = [len(seat["actions"]) for seat in seats]
    decision_counts = [len(seat["choices"]) for seat in seats]
    menu_sizes = column("menu_sizes")
    # Only the small indexing layout depends on which shuffled seats form this minibatch.
    indices = [shifted("frame_indices", token_counts), column("frame_sizes"),
               np.repeat(np.arange(len(seats)), decision_counts), column("decision_frames"),
               shifted("decision_frames", frame_counts), menu_sizes, shifted("owners", decision_counts),
               shifted("house_actions", action_counts), column("house_counts"), column("house_cards"),
               column("house_zones"), column("choices")]
    packed = torch.from_numpy(np.concatenate(indices, dtype=np.int64)).to(device, non_blocking=True)
    (frame_indices, sizes, seat_ids, local_decisions, decisions, counts, owners,
     member_actions, house_counts, house_cards, member_zones, choices) = packed.split([len(a) for a in indices])

    tokens = joined("frame_tokens")
    token_embeddings = trunk.card_embedding(tokens[:, 0].long())
    zones = trunk.zone_embedding(tokens[:, 1].long())
    encoded = trunk.card_encoder(torch.cat((token_embeddings, zones, tokens[:, 2:]), 1))
    cards = encoded[frame_indices]
    means = torch.segment_reduce(cards, "sum", lengths=sizes, unsafe=True) / sizes.clamp_min(1)[:, None]
    maxima = torch.segment_reduce(cards, "max", lengths=sizes, unsafe=True)
    globals_ = joined("frame_globals")
    events = trunk.event_encoder(torch.cat((globals_, means, torch.where(sizes[:, None] > 0, maxima, 0.)), 1))

    # Each row starts with its own zero GRU state. No decision consumes a padding frame.
    padded = pad_sequence(events.split(frame_counts), batch_first=True)
    histories, _ = trunk.memory(padded)
    memory = histories[seat_ids, local_decisions]
    states = torch.cat((memory, globals_[decisions]), 1)

    cached = joined("actions")
    ids = cached[:, -SEMANTIC_DIM - 2:-SEMANTIC_DIM].long()
    source = trunk.card_embedding(ids[:, 0])
    target = trunk.card_embedding(ids[:, 1])
    members = trunk.card_embedding(house_cards)
    if hasattr(model, "house_gate") and len(member_actions):
        members = weighted_house_cards(model, members, member_zones, states, owners[member_actions])
    house = torch.zeros_like(source).index_add(0, member_actions, members)
    house = house / house_counts.clamp_min(1).sqrt()[:, None]
    actions = torch.cat((cached[:, :LEGACY_MENU_DIM], source, target, house, cached[:, LEGACY_MENU_DIM:]), 1)
    raw = trunk.action_encoder(actions[:, :LEGACY_MENU_DIM + 2 * source.shape[1]])
    context = memory[owners]
    base = trunk.action_score(torch.cat((context, raw, context * raw), 1)).flatten()
    base = base.masked_fill(actions[:, 12] == 1, 0)
    if hasattr(model, "decision_context"):
        from decision_context import add_card_readout
        layouts = [s["visible_cards"] for s in seats]
        width = max(layout.shape[1] for layout in layouts)
        rows = []
        offset = 0
        for layout, n in zip(layouts, token_counts, strict=True):
            ids = np.where(layout < 0, -1, layout + offset)
            rows.append(np.pad(ids, ((0, 0), (0, width-layout.shape[1])), constant_values=-1))
            offset += n
        layout = torch.from_numpy(np.concatenate(rows)).to(device)
        base = add_card_readout(model, states, actions, base, owners, counts, tokens, layout)
    logits, values = model(states, actions, base, owners)

    slots = torch.arange(int(menu_sizes.max()), device=device)
    positions = ((counts.cumsum(0) - counts)[:, None] + slots).clamp_max(len(logits) - 1)
    dist = Categorical(logits=logits[positions].masked_fill(slots >= counts[:, None], -torch.inf),
                       validate_args=False)
    return dist.log_prob(choices), values, dist.entropy()
