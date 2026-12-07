"""Training-only score distributions over the exact legal menu on student trajectories."""

from collections import Counter
import json
import os
from pathlib import Path
import random

from set_schedule import eligible_training_groups
from games import play
from policy import np

RANK_SEED = 3912000000


def ranked_deal(groups, draw):
    active = sorted(n for n, g in eligible_training_groups(groups).items() if g["train"])
    visit, slot = divmod(draw, len(active))
    home = active[slot]
    deck = groups[home]["train"][visit % len(groups[home]["train"])]
    # Keep every series equally represented, with three cross-set games per four.
    cross = visit % 4 != 0
    cross_visit = visit - 1 - visit // 4
    away = (
        active[(slot + 1 + cross_visit % (len(active) - 1)) % len(active)]
        if cross
        else home
    )
    other = random.Random(RANK_SEED + draw).choice(
        [i for i in groups[away]["train"] if i != deck]
    )
    return home, [deck, other], (visit // 2) % 2


def rank_target(scores, size, teacher):
    target = np.zeros(size, dtype=np.float32)
    if scores is None:
        target[teacher] = 1
        return target, 1.0, None
    scores = np.asarray(scores, dtype=np.float64)
    if (
        scores.shape != (size,)
        or not np.isfinite(scores).all()
        or scores[teacher] < scores.max() - 1e-7
    ):
        raise ValueError("Unaligned teacher ranking")
    # Half-point bands avoid treating insignificant score differences as strict preferences.
    gaps = np.minimum(np.rint(2 * (scores.max() - scores)), 32).astype(np.int64)
    bands, index, counts = np.unique(gaps, return_inverse=True, return_counts=True)
    probability = np.exp(-bands / 4)
    target[:] = 0.35 * (probability / probability.sum())[index] / counts[index]
    target[gaps == 0] += 0.65 / counts[0]
    weight = min(2.0, float(gaps.max()) / 4)
    return target, weight, gaps


def collect_ranked(job):
    path = Path(os.environ["KF_RANK_LABEL_FILE"])
    try:
        row, episode = play(job, allow_demo_caps=True, allow_effect_budget=True, record_summary=True)
        if episode is None:
            return row, None
        proof = json.loads(path.read_text())
    finally:
        path.unlink(missing_ok=True)
    if (
        proof["seed"] != row.spec.seed
        or proof["fingerprint"] != row.fingerprint
    ):
        raise ValueError("Score journal did not match the completed game")
    targets, weights, audit = [], [], Counter()
    for i, (item, size, teacher, picked) in enumerate(
        zip(
            proof["rows"],
            episode["sizes"],
            episode["teacher"],
            episode["choices"],
            strict=True,
        )
    ):
        label, scores = item
        if label != teacher:
            raise ValueError("Guarded teacher choice mismatch")
        target, weight, gaps = rank_target(scores, size, teacher)
        public = episode["states"][i, 128:]
        threat = (public[26] > 0.6 and public[34] >= public[27] - 0.1) or (
            public[36] > 0.6 and public[44] >= public[37] - 0.1
        )
        if gaps is None:
            audit["guard_fallback"] += 1
        elif weight == 0:
            audit["tied"] += 1
        else:
            audit["informative"] += 1
            audit["sampled_top"] += int(gaps[picked] == 0)
            audit["near_key"] += int(threat)
        targets.append(target)
        weights.append(weight * (2 if threat else 1))
    if len(targets) != row.decisions[0]:
        raise ValueError("Incomplete ranked trajectory")
    episode["rank_target"] = np.concatenate(targets)
    episode["rank_weight"] = np.asarray(weights, dtype=np.float32)
    row.ranking.update(audit)
    return row, episode
