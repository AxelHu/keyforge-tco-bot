"""Mirrored, set-balanced examinations against the fixed tactical opponent."""

import argparse
from collections import defaultdict
from concurrent.futures import as_completed
from functools import partial
import gzip
import hashlib
import json
import os
from pathlib import Path
import time

from games import Games, job_spec, play, rollout_workers
from neural_plan import planned
from roster_results import interval, records
from sampling_profile import SamplingProfile
from set_schedule import exam


def counts(rows):
    return dict(
        games=len(rows),
        wins=sum(r["winner"] == 0 for r in rows),
        caps=sum(
            r["winner"] is None
            and r.get("stop_reason") in ("command-limit", "turn-limit")
            for r in rows
        ),
        unresolved=sum(
            r["winner"] is None
            and r.get("stop_reason") not in ("command-limit", "turn-limit")
            for r in rows
        ),
    )


def report(rows, previous=None, registered=False):
    main = [r for r in rows if r["category"] != "subset_probe"]
    by_set, by_kind = defaultdict(list), defaultdict(list)
    for row in main:
        by_set[row["sets"][0]].append(row)
        by_kind[row["category"]].append(row)

    def score(r):
        return int(r["winner"] == 0)

    summary = dict(
        games=len(rows),
        competitive={**counts(main), **interval(main, list(map(score, main)))},
        per_learner_set={n: counts(g) for n, g in by_set.items()},
        by_match_type={n: counts(g) for n, g in by_kind.items()},
        subset_probe=counts([r for r in rows if r["category"] == "subset_probe"]),
        planned_houses=sum(r.get("search", {}).get("planned", 0) for r in rows),
    )
    if previous is not None:
        changes = []
        upper = []
        for earlier, now in zip(previous, rows, strict=True):
            changed_search = (
                registered
                and now["policy_mode"] == "registered_search"
                and earlier["policy_mode"] == "actor"
            )
            if (
                not changed_search and earlier["policy_mode"] != now["policy_mode"]
            ) or any(
                earlier[k] != now[k] for k in ("game", "spec", "sets", "category")
            ):
                raise ValueError("Unmatched comparison")
            if now["category"] != "subset_probe":
                changes.append(score(now) - int(earlier["winner"] in (0, None)))
                upper.append(int(now["winner"] in (0, None)) - score(earlier))
        summary["paired_difference"] = interval(main, changes)
        summary["paired_upper"] = interval(main, upper)
    return summary


def scored_job(fn, job, search):
    if os.getenv("KF_GAME_FAILURES"):
        from game_recovery import run_isolated

        result = run_isolated(fn, job)
        return result if search or isinstance(result, dict) else result[0]
    for attempt in (1, 2):
        try:
            result = fn(job)
            return result if search else result[0]
        except (ValueError, RuntimeError) as error:
            detail = str(error)
            if "Public branch failure:" in detail:
                raise
            no_exit = detail.endswith(
                "AI loop guard halted: repeated-public-state/no-legal-exit"
            )
            if not no_exit and not any(
                message in detail
                for message in (
                    "Effect budget exceeded",
                    "Cannot convert undefined or null to object",
                )
            ):
                raise
            if attempt == 2:
                return dict(
                    game=job[0],
                    spec=job[1],
                    winner=None,
                    stop_reason="opponent-loop-no-exit"
                    if no_exit
                    else "referee-unresolved",
                    error=detail,
                    attempts=2,
                )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("parent", "adapter", "curriculum", "out"):
        p.add_argument(name, type=Path)
    p.add_argument(
        "--native-cota-actor",
        type=Path,
        help="Use a qualified first-series checkpoint when both decks are native Call of the Archons",
    )
    p.add_argument(
        "--fallback-actor",
        type=Path,
        help="PPO policy used only when the public planner delegates a decision",
    )
    p.add_argument("--critic", type=Path)
    p.add_argument(
        "--registered-critic",
        type=Path,
        help="Turn scorer for newly supported registered decks only",
    )
    p.add_argument("--rounds", type=int, default=8)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument(
        "--split", choices=("train", "validation", "test"), default="validation"
    )
    p.add_argument("--workers", type=int)
    p.add_argument("--greedy", action="store_true")
    p.add_argument("--include-probe", action="store_true")
    p.add_argument(
        "--registered-lines",
        choices=("single", "alternate", "focused"),
        default="single",
    )
    p.add_argument(
        "--registered-search",
        action="store_true",
        help="Use public registered deck sheets to plan one line per house outside native CotA/AoA",
    )
    p.add_argument(
        "--compare",
        type=Path,
        help="Earlier evaluation using the identical schedule and search settings",
    )
    p.add_argument(
        "--sampling-profile",
        type=Path,
        help="Terminal-trained sampling scales for non-specialist matchups",
    )
    p.add_argument("--actor-only", action="store_true",
                   help="Require the supplied actor to choose every learner action on every deck")
    p.add_argument("--packed-observations", action="store_true", help="Use the packed reader in actor-only evaluation")
    a = p.parse_args()
    if a.packed_observations and not a.actor_only:
        p.error("Packed observations require --actor-only")
    if a.actor_only and any((a.critic, a.registered_critic, a.registered_search,
                             a.native_cota_actor, a.fallback_actor, a.sampling_profile)):
        p.error("Actor-only evaluation requires a single actor and no planner or specialist")
    profile = None
    if a.sampling_profile:
        if not a.registered_search or a.greedy or a.fallback_actor:
            p.error(
                "Sampling profiles require sampled registered search with the selected actor"
            )
        with a.adapter.open("rb") as handle:
            profile = SamplingProfile.load(
                a.sampling_profile, hashlib.file_digest(handle, "sha256").hexdigest()
            )
    os.environ["KF_GREEDY_EVALUATION"] = "1" if a.greedy else "0"
    if a.fallback_actor and not a.registered_search:
        p.error("The deployment fallback requires public search")
    if a.native_cota_actor and not a.critic:
        p.error("The native first-series policy requires its public turn critic")
    if a.registered_critic and not a.registered_search:
        p.error("Registered critic requires registered search")
    if a.registered_search and not a.critic:
        p.error("Registered search requires a turn critic")
    workers = rollout_workers() if a.workers is None else a.workers
    if workers < 1:
        p.error("Use a positive worker count")
    manifest = json.loads(a.curriculum.read_text())
    groups = manifest["set_groups"]
    index_set = {i: int(n) for n, g in groups.items() for ix in g.values() for i in ix}
    decks = json.loads(a.curriculum.with_name("pool.json").read_text())["decks"]
    schedule = list(exam(groups, a.split, a.seed, a.rounds, a.include_probe))
    # The frozen turn planner can reconstruct native CotA/AoA decks only.
    # Direct-play matches avoid preview JSON writes and branch worker creation entirely.
    batches = defaultdict(list)
    for i, (pair, first, seed, kind) in enumerate(schedule):
        sets = [index_set[j] for j in pair]
        search = (
            bool(a.critic)
            and all(n in (341, 435) for n in sets)
            and all(
                not (
                    decks[j].get("legacyPrintings") or decks[j].get("anomalyPrintings")
                )
                for j in pair
            )
        )
        if a.registered_search and not search:
            search = "registered"
        batches[search].append((i, pair, first, seed, kind, sets))
    a.out.mkdir(parents=True, exist_ok=False)
    start = time.monotonic()
    rows = []
    with gzip.open(a.out / "in-progress.jsonl.gz", "wt") as log:
        for search, chunk in batches.items():
            pool = Games(
                a.parent, a.out, workers, public_preview=search, curriculum=a.curriculum,
                packed_observations=a.packed_observations,
            )
            fn = (
                partial(
                    planned,
                    critic=(a.registered_critic or a.critic)
                    if search == "registered"
                    else a.critic,
                    path=a.out,
                    line_search=True,
                    focus_prompts=search != "registered"
                    or a.registered_lines == "focused",
                    single_line=search == "registered"
                    and a.registered_lines == "single",
                    allow_eval_caps=True,
                )
                if search
                else partial(play, allow_eval_caps=True)
            )
            try:
                futures = {}
                for i, pair, first, seed, kind, sets in chunk:
                    spec = job_spec(pool.plan, pair, seed, first, pool.args)
                    native_specialist = (
                        a.native_cota_actor is not None
                        and search is True
                        and sets == [341, 341]
                    )
                    actor = a.native_cota_actor if native_specialist else a.adapter
                    match_policy = fn
                    if a.fallback_actor and not native_specialist:
                        match_policy = partial(fn, fallback_actor=a.fallback_actor)
                    if profile is not None and not native_specialist:
                        match_policy = partial(fn, sampling_profile=profile)
                    future = pool.pool.submit(
                        scored_job, match_policy, (i, spec, actor, "evaluate"), search
                    )
                    futures[future] = (i, kind, sets)
                for future in as_completed(futures):
                    i, kind, sets = futures[future]
                    row = future.result()
                    if row["game"] != i:
                        raise ValueError("Mismatched completion")
                    row.update(
                        category=kind,
                        sets=sets,
                        policy_mode="registered_search"
                        if search == "registered"
                        else "turn_search"
                        if search
                        else "actor",
                    )
                    rows.append(row)
                    log.write(json.dumps(row, separators=(",", ":")) + "\n")
                    if len(rows) % 64 == 0:
                        log.flush()
                        print(f"{len(rows)}/{len(schedule)}", flush=True)
            finally:
                pool.close()
    rows.sort(key=lambda r: r["game"])
    summary = report(
        rows, records(a.compare) if a.compare else None, a.registered_search
    )
    summary.update(seconds=time.monotonic() - start, split=a.split, greedy=a.greedy)
    if not a.critic:
        with a.adapter.open("rb") as handle:
            summary.update(decision_mode="actor", actor_sha256=hashlib.file_digest(handle, "sha256").hexdigest(),
                           seed=a.seed, rounds=a.rounds)
    if a.sampling_profile:
        with a.sampling_profile.open("rb") as handle:
            summary["sampling_profile_sha256"] = hashlib.file_digest(
                handle, "sha256"
            ).hexdigest()
    if a.fallback_actor:
        with a.fallback_actor.open("rb") as handle:
            summary["fallback_actor_sha256"] = hashlib.file_digest(
                handle, "sha256"
            ).hexdigest()
    if a.native_cota_actor:
        with a.native_cota_actor.open("rb") as handle:
            summary["native_cota_actor_sha256"] = hashlib.file_digest(
                handle, "sha256"
            ).hexdigest()
    with gzip.open(a.out / "games.tmp.gz", "wt") as final:
        for row in rows:
            final.write(json.dumps(row, separators=(",", ":")) + "\n")
    (a.out / "games.tmp.gz").replace(a.out / "games.jsonl.gz")
    (a.out / "run.json").write_text(json.dumps(summary, indent=2))
    (a.out / "in-progress.jsonl.gz").unlink()
    print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
