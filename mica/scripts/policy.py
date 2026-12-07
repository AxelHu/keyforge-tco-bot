"""A trainable policy update on top of the 2026-11-20 recurrent checkpoint."""

# ruff: noqa: E402 -- configure CPU libraries and the portable runtime before importing them.
import os
from pathlib import Path
from hashlib import sha256
from functools import cache
import sys

for name in (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ[name] = "1"
PREPARED = Path(os.environ["KF_PREPARED"]).resolve()
sys.path[:0] = [str(PREPARED / p) for p in ("training/python", "training", "deps")]
import numpy as np
import torch
from torch import nn
from comparison.identity import model_tensor_hash
from v3.cpu_actor import CPUActor
from v3.learner.checkpoint import network

# Source and target identity embeddings come from the previous, frozen encoder.
# Three counts, four house-specific card type counts and four bonus-icon totals
# describe the exact candidate house (private cards are the learner's own hand).
HOUSE_FEATURE_OFFSET = 107 + 48 * 3
HOUSE_COUNTS = slice(HOUSE_FEATURE_OFFSET, HOUSE_FEATURE_OFFSET + 3)
ACTION_DIM = HOUSE_FEATURE_OFFSET + 11 + 6
GLOBAL_DIM = 64


LEGACY_MENU_DIM = 107
SEMANTIC_DIM = 72


@cache
def public_action_schema():
    return sha256(Path(__file__).with_name("action-semantics.mjs").read_bytes()).digest()


@cache
def prophecy_board_schema():
    return sha256(Path(__file__).with_name("prophecy-board.mjs").read_bytes()).hexdigest()


def board_schema(contract):
    stamp = contract.get("public_prophecy_board")
    if stamp is not None and stamp != prophecy_board_schema():
        raise ValueError("Public prophecy board schema mismatch")
    return stamp


@cache
def decision_schema():
    return sha256(Path(__file__).with_name("decision-observation.mjs").read_bytes()).hexdigest()


def parent_policy_hash(checkpoint):
    identity = {
        **checkpoint["model"],
        "house_resource_coefficients": torch.tensor(checkpoint["house_head"]["coefficients"], dtype=torch.float64),
    }
    stamp = board_schema(checkpoint["contract"])
    if stamp:
        identity["public_prophecy_board"] = torch.tensor(list(bytes.fromhex(stamp)), dtype=torch.uint8)
    context = checkpoint["contract"].get("decision_context")
    if context:
        if context != decision_schema():
            raise ValueError("Decision observation schema mismatch")
        identity["decision_context"] = torch.tensor(list(bytes.fromhex(context)), dtype=torch.uint8)
    return model_tensor_hash(identity)


class HouseCardGate(nn.Module):
    """Scale each eligible card before pooling it into a legal house candidate."""

    def __init__(self, trunk, width=16):
        super().__init__()
        self.card = nn.Linear(trunk.card_embedding.embedding_dim + trunk.zone_embedding.embedding_dim, width)
        self.context = nn.Linear(trunk.config.hidden_dim + trunk.config.global_dim, width, bias=False)
        self.output = nn.Linear(width, 1, bias=False)
        nn.init.zeros_(self.output.weight)

    def forward(self, cards, zones, states, state_index=None):
        context = self.context(states)
        if state_index is not None:
            context = context[state_index]
        features = self.card(torch.cat((cards, zones), dim=1)) + context
        return 1 + self.output(features.tanh()).tanh()


class Adapter(nn.Module):
    def __init__(self, coefficients, card_facts=None, *, value_hidden=48, embedding_dim=48,
                 memory_dim=128, action_hidden=64):
        super().__init__()
        self.house_weights = nn.Parameter(
            torch.tensor(coefficients, dtype=torch.float32)
        )
        self.base_scale = nn.Parameter(torch.ones(()))
        self.register_buffer("card_facts", card_facts)
        start = LEGACY_MENU_DIM + 3 * embedding_dim
        self.house_counts = slice(start, start + 3)
        self.printed_offset = start + 11 + 6
        width = self.printed_offset + (4 * card_facts.shape[1] if card_facts is not None else 0)
        self.action = nn.Linear(width, action_hidden)
        self.context = nn.Linear(memory_dim + GLOBAL_DIM, action_hidden)
        self.score = nn.Linear(action_hidden, 1, bias=False)
        self.value = nn.Sequential(
            nn.Linear(self.context.in_features, value_hidden), nn.Tanh(), nn.Linear(value_hidden, 1)
        )
        nn.init.zeros_(self.score.weight)
        nn.init.zeros_(self.value[-1].weight)
        nn.init.zeros_(self.value[-1].bias)

    @classmethod
    def restored(cls, coefficients, state):
        trunk_key = "trunk.card_embedding.weight"
        dims = dict(value_hidden=state["value.0.weight"].shape[0],
                    action_hidden=state["action.weight"].shape[0],
                    memory_dim=state["context.weight"].shape[1] - GLOBAL_DIM,
                    embedding_dim=state[trunk_key].shape[1] if trunk_key in state else 48)
        factory = cls
        if "source_tactics.weight" in state:
            factory = TacticalAdapter
            dims.update(tactics_hidden=state["tactics_score.weight"].shape[1],
                        tactics_embedding=state["source_tactics.weight"].shape[1])
        if "interaction_score.weight" in state:
            factory = InteractionAdapter
            dims["interaction_hidden"] = state["interaction_score.weight"].shape[1]
        model = factory(coefficients, state.get("card_facts"), **dims)
        if "public_action_schema" in state:
            if bytes(state["public_action_schema"].tolist()) != public_action_schema():
                raise ValueError("Public action feature schema mismatch")
            model.enable_public_actions(state["public_action_v1.0.weight"].shape[0])
        if "trunk.memory.weight_ih_l0" in state:
            from kf_learning.model import ModelConfig, PolicyNetwork
            from recurrent_ppo import attach_trunk
            embeddings = state["trunk.card_embedding.weight"]
            zone_dim = state["trunk.zone_embedding.weight"].shape[1]
            cfg = ModelConfig(card_vocab_size=len(embeddings), embedding_dim=embeddings.shape[1],
                              card_dim=state["trunk.card_encoder.0.weight"].shape[1] - embeddings.shape[1] - zone_dim,
                              action_dim=state["trunk.action_encoder.0.weight"].shape[1] - 2 * embeddings.shape[1],
                              hidden_dim=state["trunk.memory.weight_hh_l0"].shape[1])
            attach_trunk(model, PolicyNetwork(cfg, zone_dim=zone_dim))
        if "score_fusion.0.weight" in state:
            model.enable_score_fusion(state["score_fusion.0.weight"].shape[0])
        if "house_gate.output.weight" in state:
            model.enable_house_gate(state["house_gate.output.weight"].shape[1])
        if "decision_context.card.weight" in state:
            from decision_context import DecisionContext
            model.decision_context = DecisionContext(model, state["decision_context.action.weight"].shape[0])
        model.load_state_dict(state)
        return model

    def enable_house_gate(self, width=16):
        if not hasattr(self, "trunk"):
            raise ValueError("House card weights require the recurrent policy")
        if not hasattr(self, "house_gate"):
            with torch.random.fork_rng(devices=[]):
                torch.manual_seed(27125)
                self.house_gate = HouseCardGate(self.trunk, width).to(self.action.weight)

    def enable_score_fusion(self, width=None):
        """Append the contextual readout after the end-to-end checkpoint's parameters."""
        if hasattr(self, "score_fusion"):
            return
        if not hasattr(self, "public_action_v1") or not hasattr(self, "trunk"):
            raise ValueError("Score fusion expects the end-to-end policy with public action features")
        hidden = self.public_action_v1[0].out_features
        width = hidden if width is None else width
        with torch.random.fork_rng(devices=[]):
            torch.manual_seed(19265)
            self.score_fusion = nn.Sequential(
                nn.Linear(2 * hidden + 2, width), nn.Tanh(), nn.Linear(width, 3, bias=False)
            ).to(self.action.weight)
        nn.init.zeros_(self.score_fusion[-1].weight)

    def enable_public_actions(self, width=32):
        if hasattr(self, "public_action_v1"):
            return
        # Register last, so carried Adam moments keep their original parameter order.
        if width > self.action.out_features:
            raise ValueError("Public semantic width exceeds its source projection")
        device = self.action.weight.device
        with torch.random.fork_rng(devices=[]):
            torch.manual_seed(146737)
            self.public_action_v1 = nn.Sequential(
                nn.Linear(SEMANTIC_DIM, width), nn.Tanh(), nn.Linear(width, 1, bias=False)
            ).to(device)
        nn.init.zeros_(self.public_action_v1[-1].weight)
        self.register_buffer("public_action_schema", torch.tensor(
            list(public_action_schema()), dtype=torch.uint8, device=device))

    def forward(self, states, actions, old_scores, owners):
        width = self.action.in_features
        if isinstance(self, TacticalAdapter):
            width += self.extra_width + 2
        extra_width = actions.shape[1] - width
        if extra_width not in (0, SEMANTIC_DIM):
            raise ValueError("Unexpected policy action width")
        legacy = actions[:, :width].contiguous()
        logits, values = self.legacy_forward(states, legacy, old_scores, owners)
        if hasattr(self, "public_action_v1"):
            if extra_width != SEMANTIC_DIM:
                raise ValueError("Checkpoint requires public action features")
            layer, activate, score = self.public_action_v1
            context = self.context(states).index_select(0, owners)[:, :layer.out_features]
            source = self.action(legacy[:, :self.action.in_features])[:, :layer.out_features]
            semantic = activate(layer(actions[:, width:]) + context + source)
            logits = logits + score(semantic).flatten()
            if hasattr(self, "score_fusion"):
                base = old_scores * self.base_scale
                correction = logits - base
                scores = torch.stack((base, correction), dim=1)
                features = torch.cat((context.tanh(), semantic, scores.asinh()), dim=1)
                base_change, correction_change, extra = self.score_fusion(features).unbind(1)
                logits = logits + base_change * base + correction_change * correction + extra
        if hasattr(self, "decision_context"):
            queries = self.decision_context.queries(states, actions[:, :self.trunk.action_encoder[0].in_features],
                                                    actions[:, -SEMANTIC_DIM:], owners)
            counts = torch.bincount(owners, minlength=len(states))
            values = values + self.decision_context.critic(states, queries, counts)
        return logits, values

    def legacy_forward(self, states, actions, old_scores, owners):
        encoded = self.action(actions)
        context = self.context(states).index_select(0, owners)
        adjustment = self.score(
            torch.tanh(encoded) * (1 + torch.tanh(context))
        ).flatten()
        house_score = actions[:, self.house_counts] @ self.house_weights
        logits = old_scores * self.base_scale + house_score + adjustment
        return logits, self.value(states).flatten()


def upgrade_public_actions(model, optimizer):
    if hasattr(model, "public_action_v1"):
        return
    if len(optimizer.param_groups) != 1:
        raise ValueError("Expected one Adam group when extending the policy")
    model.enable_public_actions()
    optimizer.param_groups[0]["params"].extend(model.public_action_v1.parameters())


class TacticalAdapter(Adapter):
    """Residual legal-action scorer over public archive, board and card identity information."""

    extra_width = 21

    def __init__(self, coefficients, card_facts, *, value_hidden=48, tactics_hidden=96,
                 tactics_embedding=24, **dimensions):
        super().__init__(coefficients, card_facts, value_hidden=value_hidden, **dimensions)
        self.source_tactics = nn.Embedding(len(card_facts), tactics_embedding, padding_idx=0)
        self.target_tactics = nn.Embedding(len(card_facts), tactics_embedding, padding_idx=0)
        self.tactics = nn.Linear(self.action.in_features + self.extra_width + 2 * tactics_embedding, tactics_hidden)
        self.tactics_context = nn.Linear(self.context.in_features, tactics_hidden)
        self.tactics_score = nn.Linear(tactics_hidden, 1, bias=False)
        nn.init.normal_(self.source_tactics.weight, std=0.08)
        nn.init.normal_(self.target_tactics.weight, std=0.08)
        with torch.no_grad():
            self.source_tactics.weight[0].zero_()
            self.target_tactics.weight[0].zero_()
        nn.init.zeros_(self.tactics_score.weight)

    def legacy_forward(self, states, actions, old_scores, owners):
        old, values = super().legacy_forward(
            states, actions[:, : self.action.in_features], old_scores, owners
        )
        source = self.source_tactics(actions[:, -2].long())
        target = self.target_tactics(actions[:, -1].long())
        terms = torch.cat((actions[:, :-2], source, target), dim=-1)
        h = torch.tanh(
            self.tactics(terms) + self.tactics_context(states).index_select(0, owners)
        )
        return old + self.tactics_score(h).flatten(), values


class InteractionAdapter(TacticalAdapter):
    """Learn how the source card and action relate to the target and public key race."""

    def __init__(self, coefficients, card_facts, *, value_hidden=48, interaction_hidden=48, tactics_hidden=96,
                 **dimensions):
        super().__init__(coefficients, card_facts, value_hidden=value_hidden, tactics_hidden=tactics_hidden, **dimensions)
        width = card_facts.shape[1]
        self.source_context = nn.Linear(22 + width + self.source_tactics.embedding_dim, interaction_hidden)
        self.target_context = nn.Linear(16 + width + self.target_tactics.embedding_dim + 20, interaction_hidden)
        self.interaction_score = nn.Linear(interaction_hidden, 1, bias=False)
        nn.init.zeros_(self.interaction_score.weight)

    def legacy_forward(self, states, actions, old_scores, owners):
        logits, values = super().legacy_forward(states, actions, old_scores, owners)
        width = self.card_facts.shape[1]
        printed = actions[:, self.printed_offset : self.printed_offset + 2 * width]
        source = self.source_tactics(actions[:, -2].long())
        target = self.target_tactics(actions[:, -1].long())
        race = states[:, -GLOBAL_DIM + 25 : -GLOBAL_DIM + 45].index_select(0, owners)
        left = self.source_context(
            torch.cat((actions[:, :22], printed[:, :width], source), dim=1)
        )
        right = self.target_context(
            torch.cat((actions[:, 48:64], printed[:, width:], target, race), dim=1)
        )
        extra = self.interaction_score(left.tanh() * right.tanh()).flatten()
        return logits + extra, values


def tactical_features(frame, menu):
    # Model inputs use the learner's hand and archive and public board only.
    v = menu.values
    packed = np.zeros((len(menu), TacticalAdapter.extra_width + 2), np.float32)
    extra = packed[:, :-2]
    house_menu = bool((v[:, 12] == 1).all())
    houses = (
        v[:, 22:37]
        if house_menu
        else np.broadcast_to(frame.globals[10:25], (len(menu), 15))
    )
    for col, zone in enumerate((1, 2, 3, 4)):
        mask = frame.zones == zone
        cards = frame.card_values[mask]
        matches = houses @ cards[:, 17:32].T
        extra[:, col] = matches.sum(1) / 6
        if col < 2:
            extra[:, 4 + col] = matches @ cards[:, 32]
            extra[:, 6 + col] = matches @ cards[:, 13] / 4
        else:
            extra[:, 6 + col] = matches @ (cards[:, 0] * (1 - cards[:, 5])) / 5
    extra[:, 10] = np.count_nonzero(frame.zones == 2) / 6
    extra[:, 11] = np.count_nonzero(frame.zones == 1) / 8
    extra[:, 12] = extra[:, 1] * v[:, 6]
    extra[:, 13] = extra[:, 5] * v[:, 6]
    extra[:, 14] = float(v[:, 15].any())
    extra[:, 15] = float(v[:, 18].any())
    extra[:, 16] = float(v[:, 13].any())
    extra[:, 17] = float(v[:, 16].any())
    extra[:, 18] = v[:, 60] * (v[:, 57] - v[:, 58])
    extra[:, 19] = v[:, 60] * v[:, 59]
    extra[:, 20] = frame.globals[44] - frame.globals[37]
    packed[:, -2] = menu.source_ids
    packed[:, -1] = menu.target_ids
    return packed


def has_forge_amber(encoded_amber, encoded_cost, *, gain=0):
    # The referee sends scaled float32 values for two integer resource counts.
    amber = round(float(encoded_amber) * 20)
    cost = round(float(encoded_cost) * 10)
    return amber + gain >= cost


def tensors(*arrays):
    return [torch.from_numpy(a) for a in arrays]


class Policy:
    def __init__(self, checkpoint):
        self.contract = checkpoint["contract"]
        self.parent_hash = checkpoint["policy_sha256"]
        self.trunk = network(self.contract["environment"]).eval()
        self.trunk.load_state_dict(checkpoint["model"])
        if model_tensor_hash(self.trunk.state_dict()) != checkpoint["model_sha256"]:
            raise ValueError("Parent trunk identity mismatch")
        self.parent_trunk = self.trunk
        self.encoder = CPUActor(self.trunk)
        self.embedding = self.trunk.card_embedding.weight.detach().numpy()
        self.coefficients = np.asarray(
            checkpoint["house_head"]["coefficients"], np.float64
        )
        self.prophecy_schema = board_schema(self.contract)
        if parent_policy_hash(checkpoint) != checkpoint["policy_sha256"]:
            raise ValueError("Parent policy identity mismatch")
        self.adapter = Adapter(self.coefficients).eval()

    def bind_adapter(self, adapter):
        self.adapter = adapter.eval()
        self.trunk = getattr(adapter, "trunk", self.parent_trunk)
        self.encoder = CPUActor(self.trunk)
        self.embedding = self.trunk.card_embedding.weight.detach().numpy()

    def features(self, frame, hidden, menu, adapter=None):
        adapter = self.adapter if adapter is None else adapter
        state = np.concatenate((hidden[0].reshape(-1).numpy(), frame.globals))
        model = self.trunk
        values = np.ascontiguousarray(menu.values[:, :LEGACY_MENU_DIM])
        sources, targets = (
            self.embedding[menu.source_ids],
            self.embedding[menu.target_ids],
        )
        house = bool((values[:, 12] == 1).all())
        n = len(menu)
        house_embedding = np.zeros((n, self.embedding.shape[1]), np.float32)
        counts = np.zeros((n, 11), np.float32)
        combat = np.zeros((n, 6), np.float32)
        if house:
            public = (frame.zones == 1) | (
                ((frame.zones == 3) | (frame.zones == 4))
                & (frame.card_values[:, 0] > 0)
            )
            cards = frame.card_values[public]
            zones = frame.zones[public]
            houses = cards[:, 17:32].T[values[:, 22:37].argmax(1)]
            for i, zone in enumerate((1, 3, 4)):
                counts[:, i] = houses @ (zones == zone).astype(np.float32)
            hand = houses * (zones == 1)
            counts[:, 3:7] = hand @ cards[:, 13:17]
            counts[:, 7:11] = hand @ cards[:, 32:36]
            card_embeddings = self.embedding[frame.card_ids[public]]
            if hasattr(adapter, "house_gate") and len(card_embeddings):
                with torch.no_grad():
                    weights = adapter.house_gate(
                        torch.from_numpy(card_embeddings), model.zone_embedding(torch.as_tensor(zones).long()),
                        torch.from_numpy(state[None]),
                    )
                    card_embeddings = card_embeddings * weights.numpy()
            house_embedding[:] = (
                houses @ card_embeddings
                / np.sqrt(np.maximum(houses.sum(1, keepdims=True), 1))
            )
            old = np.zeros(n, np.float32)
        else:
            actions = model.action_encoder(
                torch.from_numpy(
                    np.concatenate((values, sources, targets), axis=1)
                ).unsqueeze(0)
            )
            context = hidden[0].unsqueeze(1).expand_as(actions)
            old = (
                model.action_score(
                    torch.cat((context, actions, context * actions), dim=-1)
                )
                .reshape(-1)
                .numpy()
            )
            # Public battle information only. These inputs describe the matchup;
            # PPO is free to learn either sign or ignore them.
            fight = values[:, 18]
            source_hp = (values[:, 53] - values[:, 54]) * 20
            target_hp = (values[:, 57] - values[:, 58]) * 20
            src_damage = np.maximum(0, values[:, 53] * 20 - values[:, 104] * 10)
            dst_damage = np.maximum(0, values[:, 57] * 20 - values[:, 87] * 10)
            combat[:, 0] = fight * (src_damage >= target_hp)
            combat[:, 1] = fight * (dst_damage >= source_hp)
            combat[:, 2] = fight * values[:, 59]
            combat[:, 3] = fight * (target_hp - source_hp) / 10
            combat[:, 4] = values[:, 15] * has_forge_amber(
                frame.globals[25], frame.globals[27], gain=1
            )
            combat[:, 5] = values[:, 60] * has_forge_amber(
                frame.globals[35], frame.globals[37]
            )
        parts = [values, sources, targets, house_embedding, counts, combat]
        if adapter.card_facts is not None:
            lookup = adapter.card_facts.numpy()
            in_hand = np.zeros((n, lookup.shape[1]), dtype=np.float32)
            ready = np.zeros_like(in_hand)
            if house:
                visible = lookup[frame.card_ids[public]]
                in_hand[:] = hand @ visible
                ready[:] = (houses * (zones != 1)) @ visible
            parts.extend(
                (lookup[menu.source_ids], lookup[menu.target_ids], in_hand, ready)
            )
        if isinstance(adapter, TacticalAdapter):
            parts.append(tactical_features(frame, menu))
        if menu.values.shape[1] != LEGACY_MENU_DIM:
            if menu.values.shape[1] != LEGACY_MENU_DIM + SEMANTIC_DIM:
                raise ValueError("Unexpected referee action width")
            parts.append(menu.values[:, LEGACY_MENU_DIM:])
        actions = np.concatenate(parts, axis=1)
        if hasattr(adapter, "decision_context"):
            from decision_context import add_card_readout
            z = frame.zones
            seen = (z > 0) & ((z < 22) | (z >= 26))
            tokens = np.column_stack((frame.card_ids[seen], z[seen], frame.card_values[seen])).astype(np.float32)
            layout = torch.arange(len(tokens))[None]
            old = add_card_readout(adapter, torch.from_numpy(state[None]), torch.from_numpy(actions),
                                   torch.from_numpy(old), torch.zeros(n, dtype=torch.long), torch.tensor([n]),
                                   torch.from_numpy(tokens), layout).detach().numpy()
        return state, actions, old, house

    def decision(
        self, frame, hidden, menu, rng, original=False, *, sampling_profile=None, return_log_probs=False
    ):
        state, actions, base, house = self.features(frame, hidden, menu)
        if original:
            if house:
                counts = actions[:, self.adapter.house_counts]
                logp = torch.from_numpy(counts @ self.coefficients).log_softmax(0)
                probabilities = logp.exp()
            else:
                logits = torch.from_numpy(base)
                logp = logits - logits.logsumexp(0)
                probabilities = logp.softmax(0).double()
            value = 0.0
        else:
            logits, values = self.adapter(
                *tensors(state[None], actions, base),
                torch.zeros(len(menu), dtype=torch.long),
            )
            if sampling_profile is not None:
                scale = (
                    sampling_profile.house_scale
                    if house
                    else sampling_profile.action_scale
                )
                if scale != 1.0:
                    logits = logits * scale
            logp = logits.log_softmax(0)
            if not getattr(self, "greedy_evaluation", False):
                probabilities = logp.softmax(0).double()
            value = float(values[0])
        if getattr(self, "greedy_evaluation", False):
            choice = int(logp.argmax())
        else:
            choice = int(torch.multinomial(probabilities, 1, generator=rng))
        result = choice, float(logp[choice]), value, state, actions, base, house
        return (result, logp) if return_log_probs else result
