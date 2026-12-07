"""Balanced same-set and cross-set schedules over admitted, physically distinct decks."""

from collections import defaultdict
import json
from pathlib import Path
import random

# The product on the deck identity controls eligibility, including cross-set reprints.
EXCLUDED_PRODUCTS = frozenset(map(int, json.loads(
    Path(__file__).with_name("excluded_training_products.json").read_bytes()
)))


def eligible_training_groups(groups):
    return {n: group for n, group in groups.items() if int(n) not in EXCLUDED_PRODUCTS}


def training_sets(groups):
    active = sorted(int(n) for n, group in groups.items()
                    if int(n) not in EXCLUDED_PRODUCTS and group["train"])
    if len(active) < 2:
        raise ValueError("Training requires at least two eligible products")
    return active


def training_pair(groups, draw, *, rotate_cota_cross=False):
    active = training_sets(groups)
    width = len(active)
    epoch, slot = divmod(draw, 2 * width)
    position, cross = divmod(slot, 2)
    own = active[position]
    opponent = active[(position + 1 + epoch % (width - 1)) % width] if cross else own
    rng = random.Random(draw)
    left, right = groups[str(own)]["train"], groups[str(opponent)]["train"]
    # The home assignment visits every deck once per cycle, even in the largest sets.
    # Sample its opponent independently so successive cycles encounter different matchups.
    index = (2 * epoch + cross) % len(left)
    if rotate_cota_cross and own == 341 and cross:
        # The deployment skips native CotA mirrors. Rotate its cross-set home
        # slot independently so an even roster still visits both parities.
        index = epoch % len(left)
    if own == opponent:
        other = rng.randrange(len(left) - 1)
        return [left[index], left[other + (other >= index)]]
    return [left[index], rng.choice(right)]


def cross_heavy_pair(groups, draw):
    """Three cross-set games per four. Each lane sees all home sets and both openers."""
    active = training_sets(groups)
    block, sub = divmod(draw, 8)
    epoch, position = divmod(block, len(active))
    turn, lane = divmod(sub, 2)
    home = (position + sub) % len(active)
    same_turn = (epoch + lane) % 4
    home_decks = groups[str(active[home])]["train"]
    index = (8 * epoch + sub) % len(home_decks)
    rng = random.Random(draw)
    if turn == same_turn:
        other = rng.randrange(len(home_decks) - 1)
        return [home_decks[index], home_decks[other + (other >= index)]]
    rank = turn - int(turn > same_turn)
    offset = 1 + (6 * epoch + 2 * rank + (lane ^ (epoch % 2))) % (len(active) - 1)
    away = active[(home + offset) % len(active)]
    return [home_decks[index], rng.choice(groups[str(away)]["train"])]


def exam(groups, split, seed, rounds, include_probe=False):
    """Both models see identical deals. Each deck pairing swaps seats and opening deck."""
    active = sorted(int(n) for n, g in groups.items() if g[split])
    if len(active) < 2 or rounds < 1:
        raise ValueError("Need at least two admitted sets and one exam round")
    rng = random.Random(seed)
    decks = {}
    for number in active:
        decks[number] = groups[str(number)][split].copy()
        rng.shuffle(decks[number])
    deal = seed

    def mirrored(left, right, category):
        nonlocal deal
        for opener in (0, 1):
            yield [left, right], opener, deal, category
            yield [right, left], opener ^ 1, deal, category
            deal += 1

    for r in range(rounds):
        for pos, number in enumerate(active):
            roster = decks[number]
            opponent = active[(pos + 1 + r % (len(active) - 1)) % len(active)]
            other = decks[opponent]

            # Four appearances per set and round: the same-set pairing and the two
            # cross-set seats. Eight rounds cover even the 32-deck held-out sets.
            def offset(n):
                return (4 * r + r // max(1, n // 4)) % n

            start, away = offset(len(roster)), offset(len(other))
            yield from mirrored(
                roster[start], roster[(start + 1) % len(roster)], "same"
            )
            yield from mirrored(
                roster[(start + 2) % len(roster)],
                other[(away + 3) % len(other)],
                "cross",
            )
        if include_probe:
            for group in groups.values():
                for probe in group["probe"]:
                    opponents = decks[active[r % len(active)]]
                    yield from mirrored(
                        probe, opponents[r % len(opponents)], "subset_probe"
                    )


def update_costs(costs, rows, index_set, *, seconds_key="seconds"):
    for row in rows:
        pair = [index_set[index] for index in row["spec"]["deck_indices"]]
        for number in pair:
            costs[number][0] += row[seconds_key]
            costs[number][1] += 1


def longest_first(jobs, costs, index_set):
    # Previous rounds only affect dispatch. The learner still receives game-index order.
    def estimated(job):
        value = 0.0
        for index in job[1]["deck_indices"]:
            total, count = costs.get(index_set[index], (0.0, 0))
            value += total / count if count else 0
        return value

    return sorted(jobs, key=estimated, reverse=True)


def empty_costs():
    return defaultdict(lambda: [0.0, 0])
