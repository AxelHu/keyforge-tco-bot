"""Fixed-size summaries for committed batches and invocation-local referee use."""

import hashlib
import json

import numpy as np
import torch

from comparison.diagnostics import ACTION_KINDS
from kf_learning.model import masked_distribution
from train import atomic_json


def initial_statistics():
    return {
        "progress": dict.fromkeys(("games", "accepted_games", "commands", "decisions", "updates"), 0),
        "outcomes": dict.fromkeys(("capped_games", "error_games", "unusable_games", "seat0_wins",
                                   "seat1_wins", "forced_commands", "observed_decisions"), 0),
        "referee_totals": dict.fromkeys(("commands", "forced", "decisions", "skipped_ipc",
                                         "teacher_calls", "guard_interventions"), 0),
        "stop_reasons": dict.fromkeys(("victory", "command-limit", "turn-limit", "error", "other"), 0),
        "fingerprints": {"chain_sha256": hashlib.sha256(b"kf-scaled-games-v1").hexdigest(),
                         "last": None, "missing": 0},
        "previous_update_decisions": 0,
        "last_update": None,
        "bc_fit": {"sampled_updates": 0, "sampled_decisions": 0, "by_teacher_action_kind": {}},
    }


def count_episode(stats, episode):
    progress = stats["progress"]
    progress["games"] += 1
    progress["commands"] += episode.commands
    progress["accepted_games"] += int(episode.usable)
    outcomes = stats["outcomes"]
    outcomes["capped_games"] += int(episode.truncated)
    outcomes["error_games"] += int(bool(episode.error))
    outcomes["unusable_games"] += int(not episode.usable)
    outcomes["forced_commands"] += episode.forced
    outcomes["observed_decisions"] += episode.decisions
    for key in stats["referee_totals"]:
        stats["referee_totals"][key] += episode.metrics.get(key, 0)
    reason = episode.stop_reason if episode.stop_reason in stats["stop_reasons"] else "other"
    stats["stop_reasons"][reason] += 1
    if episode.usable:
        outcomes[f"seat{episode.winner}_wins"] += 1
    fingerprints = stats["fingerprints"]
    row = [episode.spec, episode.fingerprint, episode.commands, episode.winner, bool(episode.error),
           episode.terminated, episode.truncated]
    value = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    fingerprints["chain_sha256"] = hashlib.sha256(bytes.fromhex(fingerprints["chain_sha256"]) + value).hexdigest()
    fingerprints["last"] = episode.fingerprint
    fingerprints["missing"] += int(not episode.fingerprint)


@torch.no_grad()
def sample_bc_fit(stats, model, trajectories):
    """Post-update top-1 and NLL on every teacher label of selected training batches."""
    fit = stats["bc_fit"]
    batch_groups = {}
    batch_decisions = 0
    for trajectory in trajectories:
        logits, mask, _ = model.trajectory_outputs(trajectory)
        dist = masked_distribution(logits, mask)
        chosen = torch.tensor([d.chosen for d in trajectory.decisions], device=model.device)
        losses = (-dist.log_prob(chosen)).cpu().tolist()
        guesses = dist.logits.argmax(dim=-1).cpu().tolist()
        for decision, guess, nll in zip(trajectory.decisions, guesses, losses, strict=True):
            features = decision.candidates.values[decision.chosen, :len(ACTION_KINDS)]
            indices = np.flatnonzero(features > 0.5)
            kind = ACTION_KINDS[indices[0]] if len(indices) == 1 else "unrecognized"
            row = batch_groups.setdefault(kind, {"decisions": 0, "correct_top1": 0, "nll_sum": 0.0})
            row["decisions"] += 1
            row["correct_top1"] += int(guess == decision.chosen)
            row["nll_sum"] += nll
        batch_decisions += len(trajectory.decisions)
    for kind, counts in batch_groups.items():
        total = fit["by_teacher_action_kind"].setdefault(kind, dict.fromkeys(counts, 0))
        for key, value in counts.items():
            total[key] += value
    fit["last_sample"] = {"update": stats["progress"]["updates"], "decisions": batch_decisions,
                          "by_teacher_action_kind": batch_groups}
    fit["sampled_decisions"] += batch_decisions
    fit["sampled_updates"] += 1


class InvocationAccounting:
    """Persist the maximum possible in-flight cost before allowing each game to start."""

    def __init__(self, output):
        self.path = output / "accounting.json"
        self.commands = 0
        self.completed_games = 0
        self.active_episode = None
        self.counts = initial_statistics()
        self.write()

    def begin(self, spec):
        if self.active_episode is not None:
            raise RuntimeError("Another game is still in flight")
        self.active_episode = spec
        self.write()

    def finish(self, episode):
        if self.active_episode != episode.spec or not 0 <= episode.commands <= episode.spec["max_commands"]:
            raise ValueError("Referee returned an unexpected episode or command count")
        self.commands += episode.commands
        self.completed_games += 1
        self.active_episode = None
        count_episode(self.counts, episode)
        self.write()

    def as_dict(self):
        reserved = self.active_episode["max_commands"] if self.active_episode is not None else 0
        return {
            "schema": "kf-scaled-invocation-accounting-v1",
            "known_commands_lower_bound": self.commands,
            "conservative_commands_upper_bound": self.commands + reserved,
            "completed_games": self.completed_games,
            "active_episode": self.active_episode,
            "accepted_games": self.counts["progress"]["accepted_games"],
            "outcomes": self.counts["outcomes"], "fingerprints": self.counts["fingerprints"],
            "stop_reasons": self.counts["stop_reasons"], "referee_totals": self.counts["referee_totals"],
        }

    def write(self):
        atomic_json(self.path, self.as_dict())
