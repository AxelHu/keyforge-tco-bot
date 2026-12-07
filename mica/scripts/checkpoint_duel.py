"""Play two recurrent checkpoints on identical deals with the policies swapping seats."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import as_completed
from copy import copy
from functools import lru_cache, partial
import gzip
import hashlib
import json
from pathlib import Path

import games
from all_set_eval import scored_job
from game_records import legacy_row
from roster_results import interval
from self_play import play_both_record
from set_schedule import exam


@lru_cache(maxsize=2)
def seat_policy(path):
    # load_adapter validates the parent and tensor hash and binds the trained trunk.
    # The loader rebinds attributes on its shared Policy. Retain the references for this seat.
    games.load_adapter(path)
    return copy(games.policy)


def play_match(job, paths, candidate_seat):
    actors = [seat_policy(p) for p in paths]
    if candidate_seat == 1:
        actors.reverse()
    row, _ = play_both_record(job, seat_policies=actors, collect_episodes=False)
    return legacy_row(row)


def schedule(pool, groups, seed, rounds):
    source = list(exam(groups, "test", seed, rounds))
    for index in range(0, len(source), 2):
        decks, opener, deal, category = source[index]
        # Keep the referee inputs and both seat RNGs identical across legs. Only
        # the checkpoint occupying each physical seat changes on the return leg.
        spec = games.job_spec(pool.plan, decks, deal, opener, pool.args)
        for seat in (0, 1):
            yield index + seat, spec, seat, category


def summarize(rows):
    pairs = defaultdict(list)
    for r in rows:
        pairs[r["game"] // 2].append(r)
    sweep = Counter()
    for legs in pairs.values():
        a, b = sorted(legs, key=lambda r: r["game"])
        assert (
            a["candidate_seat"] == 0
            and b["candidate_seat"] == 1
            and a["spec"] == b["spec"]
        )
        if any(r["winner"] is None for r in (a, b)):
            sweep["incomplete"] += 1
        else:
            sweep[
                ("incumbent_swept", "split", "candidate_swept")[
                    sum(r["winner"] == r["candidate_seat"] for r in (a, b))
                ]
            ] += 1
    groups = {}
    for category in ("all", "same", "cross"):
        subset = [r for r in rows if category == "all" or r["category"] == category]
        decisive = [r for r in subset if r["winner"] is not None]
        scores = [int(r["winner"] == r["candidate_seat"]) for r in decisive]
        groups[category] = dict(
            games=len(subset),
            wins=sum(scores),
            losses=len(scores) - sum(scores),
            unscored=dict(
                Counter(
                    r.get("stop") or r.get("stop_reason", "unknown")
                    for r in subset
                    if r["winner"] is None
                )
            ),
            **interval(decisive, scores),
        )
    return dict(groups=groups, deal_pairs=dict(sweep))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("parent", "candidate", "incumbent", "curriculum", "output"):
        parser.add_argument(k, type=Path)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--rounds", type=int, default=32)
    a = parser.parse_args()
    paths = (a.candidate.resolve(), a.incumbent.resolve())
    hashes = [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths]
    a.output.mkdir(parents=True, exist_ok=False)
    groups = json.loads(a.curriculum.read_bytes())["set_groups"]
    pool = games.Games(
        a.parent,
        a.output,
        a.workers,
        reference=True,
        curriculum=a.curriculum,
        packed_observations=True,
    )
    jobs = {}
    rows = []
    try:
        for i, spec, seat, category in schedule(pool, groups, a.seed, a.rounds):
            fn = partial(play_match, paths=paths, candidate_seat=seat)
            future = pool.pool.submit(scored_job, fn, (i, spec, paths[0]), True)
            jobs[future] = (seat, category)
        with gzip.open(a.output / "games.jsonl.gz", "wt") as log:
            for f in as_completed(jobs):
                row = f.result()
                row["candidate_seat"], row["category"] = jobs[f]
                if row.get("teacher_calls", 0) or (
                    row["winner"] is not None and not all(row["decisions"])
                ):
                    raise ValueError("Invalid duel decision accounting")
                rows.append(row)
                log.write(json.dumps(row) + "\n")
                if len(rows) % 128 == 0:
                    print(f"{len(rows)}/{len(jobs)}", flush=True)
    finally:
        pool.close()
    report = dict(
        seed=a.seed,
        rounds=a.rounds,
        candidate_sha256=hashes[0],
        incumbent_sha256=hashes[1],
        games=len(rows),
        **summarize(rows),
    )
    (a.output / "run.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
