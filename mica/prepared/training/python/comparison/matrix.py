"""Validation-only crossed cases with semantic identities separate from replay identity."""

import json
from pathlib import Path

from .identity import canonical_hash


def read_matrix(path, plan):
    matrix = json.loads(Path(path).read_text())
    if matrix.get("schema") != "kf-validation-comparison-v1":
        raise ValueError("Unsupported validation matrix")
    if matrix.get("modelSeat") != 0:
        raise ValueError("This bounded comparison fixes the model at physical seat zero")
    pairs = matrix["pairs"]
    validation = {row["id"]: row["localIndex"] for row in plan["deckSplits"]["validation"]}
    if len(pairs) != 2 or any(len(pair) != 2 or pair[0] == pair[1] for pair in pairs):
        raise ValueError("Two distinct validation deck pairs are required")
    identifiers = [identifier for pair in pairs for identifier in pair]
    if len(set(identifiers)) != 4 or set(identifiers) != set(validation):
        raise ValueError("The matrix must use exactly the four held-out validation decks")
    for name in ("opponents", "environmentSeeds"):
        if len(matrix[name]) != 2 or len(set(matrix[name])) != 2:
            raise ValueError(f"The matrix requires two distinct {name}")
    if set(matrix["opponents"]) != set(plan["evaluation"]["fixedOpponents"]):
        raise ValueError("Matrix teachers differ from the frozen plan")
    if matrix["modes"] != ["greedy", "sample"]:
        raise ValueError("Both fixed greedy and probability-sampling modes are required")
    for seed in matrix["environmentSeeds"]:
        if type(seed) is not int or not 0 <= seed <= 0xffffffff:
            raise ValueError("Environment seeds must be uint32 integers")
    if type(matrix["policySeedBase"]) is not int or not 0 <= matrix["policySeedBase"] < 2**63:
        raise ValueError("Invalid policy seed base")
    for name, maximum in (("maxCommands", 20000), ("maxTurns", 1000)):
        if type(matrix[name]) is not int or not 1 <= matrix[name] <= maximum:
            raise ValueError(f"Invalid {name}")
    return matrix, validation


def cases(matrix, validation):
    result = []
    for pair_index, pair in enumerate(matrix["pairs"]):
        for opponent in matrix["opponents"]:
            for seed in matrix["environmentSeeds"]:
                for swapped in (False, True):
                    deck_ids = list(reversed(pair)) if swapped else list(pair)
                    for first_player in (0, 1):
                        semantics = {
                            "deck_ids": deck_ids, "opponent": opponent,
                            "environment_seed": seed, "first_player": first_player, "model_seat": 0,
                        }
                        case_id = canonical_hash(semantics, "kf-validation-semantic-case-v1")
                        seed_hash = canonical_hash({
                            "case_id": case_id, "base": matrix["policySeedBase"],
                        }, "kf-validation-policy-seed-v1")
                        policy_seed = int(seed_hash[:16], 16) & 0x7fffffffffffffff
                        result.append({
                            "case_id": case_id, "pair_index": pair_index, "semantics": semantics,
                            "spec": {
                                "deck_indices": [validation[identifier] for identifier in deck_ids],
                                "seed": seed, "first_player": first_player, "policy_seed": policy_seed,
                                "max_commands": matrix["maxCommands"], "max_turns": matrix["maxTurns"],
                            },
                        })
    return result


def validate_pool(plan, pool):
    """Check real local-index mapping, not just the manifest's labels."""
    if pool.get("sourcePoolSha256") != plan["selection"]["sourcePoolSha256"]:
        raise ValueError("Actual pool source provenance differs from the frozen plan")
    for rows in plan["deckSplits"].values():
        for row in rows:
            index = row["localIndex"]
            if not 0 <= index < len(pool["decks"]) or pool["decks"][index]["id"] != row["id"]:
                raise ValueError("Actual pool order differs from the selected deck plan")


def training_definitions(plan, pool):
    definitions = set()
    for row in plan["deckSplits"]["train"]:
        for card in pool["decks"][row["localIndex"]]["cards"]:
            definitions.add(card if isinstance(card, str) else card["definition"])
    return definitions
