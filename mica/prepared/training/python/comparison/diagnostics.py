"""Aggregate only commands that the referee actually accepted; retain no action trace."""

from collections import Counter

import numpy as np

from kf_learning.protocol import RefereeClient


ACTION_KINDS = (
    "activateProphecy", "returnDiscard", "raiseTide", "keep", "mulligan", "endTurn",
    "takeArchives", "takeSomeArchives", "leaveArchives", "done", "forge", "payForge",
    "house", "play", "discard", "reap", "use", "unstun", "fight", "select", "order", "choose",
)


def new_role_counts():
    return {
        "decisions": 0, "candidate_count": 0, "menus_with_aliases": 0,
        "alias_groups": 0, "aliased_candidate_count": 0,
        "chosen_aliased_decisions": 0, "chosen_alias_size_sum": 0, "chosen_alias_size_max": 0,
        "teacher_label_decisions": 0, "teacher_label_aliased_decisions": 0,
        "teacher_label_alias_size_sum": 0, "teacher_label_alias_size_max": 0,
        "unknown_option_candidates": 0, "menus_with_unknown_options": 0,
        "chosen_unknown_option_decisions": 0,
        "action_kind_counts": {}, "selected_definition_coverage": {},
    }


def count_decision(counts, response, chosen, train_ids, unknown_supported):
    menus = response.candidates
    if len(menus) <= 1:
        return
    keys = [
        (row.source_id, row.target_id, np.asarray(row.values, dtype=np.float32).tobytes())
        for row in menus
    ]
    groups = Counter(keys)
    alias_sizes = [size for size in groups.values() if size > 1]
    chosen_size = groups[keys[chosen]]
    counts["decisions"] += 1
    counts["candidate_count"] += len(menus)
    counts["menus_with_aliases"] += bool(alias_sizes)
    counts["alias_groups"] += len(alias_sizes)
    counts["aliased_candidate_count"] += sum(alias_sizes)
    counts["chosen_aliased_decisions"] += chosen_size > 1
    counts["chosen_alias_size_sum"] += chosen_size
    counts["chosen_alias_size_max"] = max(counts["chosen_alias_size_max"], chosen_size)
    if response.teacher_index >= 0:
        size = groups[keys[response.teacher_index]]
        counts["teacher_label_decisions"] += 1
        counts["teacher_label_aliased_decisions"] += size > 1
        counts["teacher_label_alias_size_sum"] += size
        counts["teacher_label_alias_size_max"] = max(counts["teacher_label_alias_size_max"], size)
    values = list(menus[chosen].values)
    kinds = [index for index, value in enumerate(values[:len(ACTION_KINDS)]) if value > 0.5]
    kind = ACTION_KINDS[kinds[0]] if len(kinds) == 1 else "unrecognized"
    histogram = counts["action_kind_counts"]
    histogram[kind] = histogram.get(kind, 0) + 1
    referenced_ids = {menus[chosen].source_id, menus[chosen].target_id} - {0}
    if not referenced_ids:
        coverage = "no_card_reference"
    elif referenced_ids <= train_ids:
        coverage = "definitions_present_in_training_pool"
    else:
        coverage = "contains_definition_absent_from_training_pool"
    histogram = counts["selected_definition_coverage"]
    histogram[coverage] = histogram.get(coverage, 0) + 1
    if unknown_supported:
        unknown = [row.values[72] > 0.5 for row in menus]
        counts["unknown_option_candidates"] += sum(unknown)
        counts["menus_with_unknown_options"] += any(unknown)
        counts["chosen_unknown_option_decisions"] += unknown[chosen]


class AuditedRefereeClient(RefereeClient):
    def __init__(self, *args, train_definitions=(), **kwargs):
        self.card_definitions = ()
        self.current_response = None
        self.diagnostics = None
        super().__init__(*args, **kwargs)
        self.train_ids = {
            index for index, definition in enumerate(self.card_definitions)
            if definition in train_definitions
        }
        self.unknown_supported = (
            self.metadata["encoder_version"] == "kf-public-features-v2"
            and self.metadata["action_dim"] == 73
        )

    def exchange(self, **fields):
        response = super().exchange(**fields)
        if fields.get("hello"):
            self.card_definitions = tuple(response.metadata.card_definitions)
        return response

    def reset(self, *args, **kwargs):
        self.current_response = None
        self.diagnostics = {
            "learner": new_role_counts(), "teacher": new_role_counts(),
            "unknown_option_flag_supported": self.unknown_supported,
        }
        self.current_response = super().reset(*args, **kwargs)
        return self.current_response

    def step(self, action_index):
        previous = self.current_response
        response = super().step(action_index)
        if previous is not None and response.metrics.commands > previous.metrics.commands:
            # A returned menu is only a proposal. Count the explicit action after acceptance,
            # even if a later forced command in the same response fails the whole episode.
            role = "learner" if previous.active_seat == 0 else "teacher"
            count_decision(self.diagnostics[role], previous, action_index, self.train_ids, self.unknown_supported)
        self.current_response = response
        return response


def combine_diagnostics(rows):
    result = {"learner": new_role_counts(), "teacher": new_role_counts()}
    for row in rows:
        for role in result:
            for name, value in row["diagnostics"][role].items():
                if isinstance(value, dict):
                    histogram = result[role][name]
                    for label, count in value.items():
                        histogram[label] = histogram.get(label, 0) + count
                elif name.endswith("_max"):
                    result[role][name] = max(result[role][name], value)
                else:
                    result[role][name] += value
    return result


def outcome_summary(rows):
    natural = [row for row in rows if row["terminated"] and not row["truncated"] and not row["error"] and row["winner"] in (0, 1)]
    wins = sum(row["winner"] == 0 for row in natural)
    return {
        "attempted_games": len(rows), "natural_games": len(natural),
        "capped_games": sum(row["truncated"] for row in rows),
        "error_games": sum(bool(row["error"]) for row in rows),
        "model_wins": wins, "teacher_wins": len(natural) - wins,
        "natural_subset_win_rate": wins / len(natural) if natural else None,
        "commands": sum(row["commands"] for row in rows),
        "learner_decisions": sum(row["learner_decisions"] for row in rows),
    }


def paired_comparison(rows, first, second, mode):
    selected = {}
    for model in (first, second):
        selected[model] = {}
        for row in rows:
            if row["model_id"] != model or row["mode"] != mode:
                continue
            if row["case_id"] in selected[model]:
                raise ValueError("Duplicate model/mode/case result would corrupt paired denominators")
            selected[model][row["case_id"]] = row
    shared = sorted(set(selected[first]) & set(selected[second]))
    result = {"first": first, "second": second, "mode": mode, "shared_cases": len(shared),
              "both_natural": 0, "first_only_win": 0, "second_only_win": 0,
              "both_win": 0, "both_lose": 0, "incomplete_or_non_natural": 0}
    for case_id in shared:
        a, b = selected[first][case_id], selected[second][case_id]
        if outcome_summary([a, b])["natural_games"] != 2:
            result["incomplete_or_non_natural"] += 1
            continue
        result["both_natural"] += 1
        if a["winner"] == 0 and b["winner"] == 0:
            result["both_win"] += 1
        elif a["winner"] == 0:
            result["first_only_win"] += 1
        elif b["winner"] == 0:
            result["second_only_win"] += 1
        else:
            result["both_lose"] += 1
    result["unpaired_cases"] = len(set(selected[first]) ^ set(selected[second]))
    return result
