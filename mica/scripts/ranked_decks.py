"""Versioned matchmaking over physical decks and policy-lineage self-play Elo."""
from bisect import bisect_left, bisect_right
import hashlib
import math
import random
from collections import defaultdict

from set_schedule import eligible_training_groups


ELO_FIRST = "elo-first-v1"
ELO_INTERVALS = "elo-intervals-v1"
# Absolute training-Elo thresholds, not positions, quantiles, per-deck windows or SAS.
SCORE_EDGES = (1500, 1700, 1850, 2000)
SCORE_ANCHOR_WEIGHTS = (1, 1, 1, 2, 3)
LEGACY_PAIRING = "sas-bands-v1"


class EloPairing:
    def __init__(self, book):
        self.rating = book.rating
        # Preserve the sizes of the three exposure tiers; measured Elo determines membership.
        ordered = sorted(book.ids, key=lambda i: (self.rating[i], book.info[i]["sas"], book.info[i]["uuid"]))
        low = len(book.band[0])
        middle = low + len(book.band[1])
        self.bands = (ordered[:low], ordered[low:middle], ordered[middle:])
        self.tier = {i: band for band, members in enumerate(self.bands) for i in members}
        self.pools = {}
        for product in set(book.sets.values()):
            for cross in (False, True):
                self.pools[product, cross] = [i for i in ordered if (book.sets[i] != product) == cross]

    def deal(self, book, rng, band):
        # One fifth of anchor draws retain explicit high-SAS / lower-SAS deck coverage.
        home = rng.choice(book.band[band] if rng.random() < .20 else self.bands[band])
        opener = rng.randrange(2)
        kind = rng.random()
        if kind < .05:
            return [home, home], opener
        product = book.sets[home]
        cross = rng.random() < .75
        pool = self.pools[product, cross]
        if len(pool) <= int(not cross):
            pool = self.pools[product, not cross]
        if kind < .20:
            other_tiers = [i for i in pool if self.tier[i] != self.tier[home]]
            if other_tiers:
                return [home, rng.choice(other_tiers)], opener
        target = self.rating[home]
        left = bisect_left(pool, target - 50, key=self.rating.__getitem__)
        right = bisect_right(pool, target + 50, key=self.rating.__getitem__)
        candidates = [i for i in pool[left:right] if i != home]
        # Thin series and rating tails otherwise replay the same one or two decks.
        if len(candidates) < 8:
            nearby = [i for i in pool[max(0, left-8):right+8] if i != home]
            candidates = sorted(nearby, key=lambda i: abs(self.rating[i] - target))[:8]
        shortlist = rng.sample(candidates, min(6, len(candidates)))
        best_gap = min(abs(self.rating[i] - target) for i in shortlist)
        tied = [i for i in shortlist if abs(self.rating[i] - target) <= best_gap + 10]
        same_sas = [i for i in tied if book.sas_band[i] == book.sas_band[home]]
        return [home, rng.choice(same_sas or tied)], opener


class EloIntervalPairing:
    def __init__(self, book):
        self.tier = {i: bisect_right(SCORE_EDGES, book.rating[i]) for i in book.ids}
        if not all(math.isfinite(book.rating[i]) for i in book.ids):
            raise ValueError("Non-finite matchmaking Elo")
        self.bands = tuple(tuple(i for i in book.ids if self.tier[i] == b)
                           for b in range(len(SCORE_EDGES) + 1))
        self.anchors = tuple(i for i in book.ids for _ in range(SCORE_ANCHOR_WEIGHTS[self.tier[i]]))
        self.pools = {(b, product, cross): tuple(i for i in ids if (book.sets[i] != product) == cross)
                      for b, ids in enumerate(self.bands) for product in sorted(set(book.sets.values()))
                      for cross in (False, True)}
        self.opponent_bands = {}
        for b, current in enumerate(self.bands):
            eligible = [j for j, ids in enumerate(self.bands) if len(ids) > int(j == b)]
            same = [j for j in eligible if j == b]
            adjacent = [j for j in eligible if abs(j-b) == 1]
            wider = [j for j in eligible if abs(j-b) > 1]
            # Choose coverage type first, then a whole score interval, not a nearest-deck list.
            self.opponent_bands[b] = tuple((weight, options) for weight, options
                                            in ((45, same), (40, adjacent), (10, wider)) if options)

    def deal(self, book, rng):
        home = rng.choice(self.anchors)
        opener = rng.randrange(2)
        if rng.random() < .05:
            return [home, home], opener
        choices = self.opponent_bands[self.tier[home]]
        slot = rng.randrange(sum(w for w, _ in choices))
        for w, bands in choices:
            if slot < w:
                target = rng.choice(bands)
                break
            slot -= w
        preferred = self.pools[target, book.sets[home], rng.random() < .75]
        # A tiny product subset must not make one opponent effectively mandatory.
        # Draw in the same score interval instead; the user-selected band never moves.
        count = len(preferred) - int(home in preferred)
        pool = preferred if count >= 4 else self.bands[target]
        home_index = pool.index(home) if target == self.tier[home] and home in pool else None
        index = rng.randrange(len(pool) - int(home_index is not None))
        if home_index is not None and index >= home_index:
            index += 1
        return [home, pool[index]], opener


def carry_ratings(roster, previous, checkpoint):
    """Seed a new pool by physical UUID, including counts and the learned first-seat offset."""
    if previous["checkpoint"] != checkpoint:
        raise ValueError("Deck ratings and starting checkpoint must agree")
    first = previous["first_bonus"]
    if not math.isfinite(first) or abs(first) > 150:
        raise ValueError("Invalid first-seat Elo offset")
    roster["first_bonus"] = first
    for deck in roster["decks"].values():
        entry = previous["decks"].get(deck["uuid"])
        if entry is None:
            continue
        if (not math.isfinite(entry["elo"]) or type(entry["games"]) is not int
                or type(entry["wins"]) is not int or not 0 <= entry["wins"] <= entry["games"]):
            raise ValueError("Invalid saved deck results")
        deck.update(initial_elo=entry["elo"], initial_games=entry["games"], initial_wins=entry["wins"])


class DeckRatings:
    def __init__(self, roster, groups):
        allowed = {i for group in groups.values() for i in group["train"]}
        self.matchmaking = roster.get("matchmaking", LEGACY_PAIRING)
        if self.matchmaking not in (LEGACY_PAIRING, ELO_FIRST, ELO_INTERVALS):
            raise ValueError("Unknown ranked matchmaking version")
        self.elo_pairing = None
        self.info = {int(k): v for k, v in roster["decks"].items()}
        if set(self.info) != allowed or len({d["uuid"] for d in self.info.values()}) != len(allowed):
            raise ValueError("Ranked roster must exactly match the training split")
        for number, group in groups.items():
            if any(int(self.info[i].get("set", number)) != int(number) for i in group["train"]):
                raise ValueError("Ranked deck product does not match its curriculum group")
        groups = eligible_training_groups(groups)
        self.ids = sorted(i for group in groups.values() for i in group["train"])
        self.info = {i: self.info[i] for i in self.ids}
        self.rating = {i: float(d.get("initial_elo", 1500 + 8 * (d["sas"] - 75))) for i, d in self.info.items()}
        self.games = {i: int(d.get("initial_games", 0)) for i,d in self.info.items()}
        self.wins = {i: int(d.get("initial_wins", 0)) for i,d in self.info.items()}
        self.first_bonus = float(roster.get("first_bonus", 0))
        self.band = defaultdict(list)
        self.sas_band = {}
        self.sets = {}
        for set_id, group in groups.items():
            for i in group["train"]:
                sas = self.info[i]["sas"]
                self.sets[i] = set_id
                band = 2 if sas >= 90 else 1 if sas >= 80 else 0
                self.sas_band[i] = band
                self.band[band].append(i)
        if any(len(self.band[b]) < 2 for b in range(3)):
            raise ValueError("Each SAS band needs multiple physical decks")
        self.pools = {}
        for band, ids in self.band.items():
            for set_id in set(self.sets.values()):
                self.pools[band,set_id,True] = [i for i in ids if self.sets[i] != set_id]
                self.pools[band,set_id,False] = [i for i in ids if self.sets[i] == set_id]

    def ratings_for_actor(self):
        return [round(self.rating[i], 2) for i in self.ids]

    def load_actor_ratings(self, values):
        if len(values) != len(self.ids) or any(not math.isfinite(v) for v in values):
            raise ValueError("Invalid published Elo vector")
        self.elo_pairing = None
        self.rating = dict(zip(self.ids, values))

    def deal(self, seed):
        # Mix independently of physical shard assignment and opening seat.
        rng = random.Random(hashlib.blake2b(str(seed).encode(), digest_size=16).digest())
        if self.matchmaking == ELO_INTERVALS:
            if self.elo_pairing is None:
                self.elo_pairing = EloIntervalPairing(self)
            return self.elo_pairing.deal(self, rng)
        pick = rng.random()
        band = 2 if pick < .45 else 1 if pick < .75 else 0
        if self.matchmaking == ELO_FIRST:
            if self.elo_pairing is None:
                self.elo_pairing = EloPairing(self)
            return self.elo_pairing.deal(self, rng, band)
        home = rng.choice(self.band[band])
        opener = rng.randrange(2)
        kind = rng.random()
        if kind < .05:
            return [home, home], opener
        cross = rng.random() < .75
        if kind < .20:
            # Intentional cross-strength exposure also connects the Elo ladder.
            other_band = rng.choice([b for b in range(3) if b != band])
        else:
            other_band = band
        population = self.pools[other_band, self.sets[home], cross]
        if len(population) < 2:
            population = self.band[other_band]
        candidates = rng.sample(population, min(20, len(population)))
        candidates = [i for i in candidates if i != home]
        if not candidates:
            candidates = [i for i in self.band[other_band] if i != home]
        if kind < .20:
            away = rng.choice(candidates)
        else:
            def distance(i):
                return abs(self.rating[i] - self.rating[home]) + 6 * abs(self.info[i]["sas"] - self.info[home]["sas"])
            nearest = sorted(candidates, key=distance)[:4]
            away = rng.choice(nearest)
        return [home, away], opener

    def update(self, results):
        self.elo_pairing = None
        for a, b, opener, winner in results:
            if a not in self.info or b not in self.info or opener not in (0, 1) or winner not in (-1, 0, 1):
                raise ValueError("Invalid deck match result")
            if winner == -1:
                continue
            sign = 1 if opener == 0 else -1
            gap = self.rating[a] - self.rating[b] + sign * self.first_bonus
            predicted = 1 / (1 + 10 ** (-gap / 400))
            error = int(winner == 0) - predicted
            self.first_bonus = max(-150, min(150, self.first_bonus + .25 * sign * error))
            if a == b:
                continue
            delta = 10 * error
            self.rating[a] += delta
            self.rating[b] -= delta
            self.games[a] += 1
            self.games[b] += 1
            self.wins[(a,b)[winner]] += 1
