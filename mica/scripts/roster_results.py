"""Summarize mirrored-deal performance with deck-matchup-clustered intervals."""

from collections import Counter, defaultdict
import argparse
import gzip
import json
from pathlib import Path
import numpy as np


def records(root):
    with gzip.open(root / "games.jsonl.gz", "rt") as f:
        rows = [json.loads(line) for line in f]
    summary = json.loads((root / "run.json").read_text())
    if len(rows) != summary["games"]:
        raise ValueError("Incomplete game log")
    return rows


def interval(rows, scores):
    matchups = defaultdict(list)
    for row, score in zip(rows, scores, strict=True):
        matchups[tuple(sorted(row["spec"]["deck_indices"]))].append(score)
    totals = np.array([(sum(v), len(v)) for v in matchups.values()], dtype=np.float64)
    rng = np.random.default_rng(728508)
    draws = []
    for _ in range(100):
        resampled = totals[rng.integers(len(totals), size=(100, len(totals)))].sum(
            axis=1
        )
        draws.extend(resampled[:, 0] / resampled[:, 1])
    decks = sorted(set(d for pair in matchups for d in pair))
    loo = []
    for deck in decks:
        retained = [
            s for pair, group in matchups.items() if deck not in pair for s in group
        ]
        loo.append(sum(retained) / len(retained))
    return dict(
        estimate=float(np.mean(scores)),
        ci95=np.quantile(draws, [0.025, 0.975]).tolist(),
        deck_pairs=len(matchups),
        decks=len(decks),
        leave_one_deck_out_range=[min(loo), max(loo)],
    )


def summarize(root):
    rows = records(root)
    wins = [int(r["winner"] == 0) for r in rows]
    if any(r["winner"] not in (0, 1, None) for r in rows):
        raise ValueError("Unexpected unscored episode")
    for left, right in zip(rows[::2], rows[1::2], strict=True):
        a, b = left["spec"], right["spec"]
        if (
            a["seed"] != b["seed"]
            or a["first_player"] == b["first_player"]
            or a["deck_indices"] != b["deck_indices"][::-1]
        ):
            raise ValueError("Unmatched mirrored deal")
    return dict(
        games=len(rows),
        wins=sum(wins),
        capped=sum(r["winner"] is None for r in rows),
        **interval(rows, wins),
        search_totals=dict(
            sum((Counter(r.get("search", {})) for r in rows), Counter())
        ),
    )


def compare(first, second, limit=None):
    before, after = records(first), records(second)
    if limit is not None:
        if limit <= 0 or limit % 2 or limit > min(len(before), len(after)):
            raise ValueError("Use a complete, positive prefix of matched deals")
        before, after = before[:limit], after[:limit]
    differences = []
    for b, a in zip(before, after, strict=True):
        if a["spec"] != b["spec"] or a["game"] != b["game"]:
            raise ValueError("Unmatched candidate comparison")
        differences.append(int(a["winner"] == 0) - int(b["winner"] == 0))
    return dict(
        **interval(before, differences),
        gained=differences.count(1),
        lost=differences.count(-1),
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("run", type=Path)
    p.add_argument("--compare", type=Path)
    p.add_argument("--games", type=int, help="Compare the first N scheduled games")
    a = p.parse_args()
    print(
        json.dumps(
            compare(a.run, a.compare, a.games) if a.compare else summarize(a.run),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
