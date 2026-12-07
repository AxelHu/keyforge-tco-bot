"""Public-information single-turn search, evaluated separately from the raw neural actor."""

from pathlib import Path
import argparse
from game_records import write_records
import json
import os
import random
from multiprocessing.util import Finalize
from functools import partial
import hashlib
import games
from games import Games, evaluation_specs, job_spec, rollout_workers
from policy import PREPARED, tensors, torch
from kf_learning.protocol import RefereeClient
from kf_learning.rollout import candidates_from_response, frame_from_event
from turn_value import public_leaf


@torch.inference_mode()
def turn_decider(
    seat,
    *,
    critic,
    path,
    line_search,
    focus_prompts,
    single_line=False,
    sampling_profile=None,
):
    from collections import Counter

    stats = Counter()
    if not hasattr(games, "branch_client"):
        source = Path(__file__).resolve().parent
        assert games.client.preview_directory is not None
        games.branch_client = RefereeClient(
            str(PREPARED / "bin/node"),
            source / "branch_worker.mjs",
            PREPARED / "config.json",
            path / f"branch-{os.getpid()}.log",
            timeout=120,
        )
        Finalize(games.branch_client, games.branch_client.close, exitpriority=9)
        snapshot = torch.load(critic, weights_only=True, map_location="cpu")
        if "card_facts" in snapshot["state"]:
            from broad_turn_value import broad_leaf, restore_turn_value

            games.leaf = restore_turn_value(snapshot)
            games.leaf_features = partial(
                broad_leaf, card_facts=games.leaf.card_facts.numpy()
            )
        else:
            from turn_value import TurnValue

            games.leaf = TurnValue().eval()
            games.leaf.load_state_dict(snapshot["state"])
            games.leaf_features = public_leaf
    actor = games.policy
    branch_client = games.branch_client
    original = actor.decision

    tie_margin = 0.12 if sampling_profile is None else sampling_profile.tie_margin
    cache = []

    def menu_key(frame, menu):
        # Current legal action semantics, scores on the visible board, and card
        # definitions. No physical id, game seed or hidden dealer data.
        digest = hashlib.blake2b(digest_size=16)
        for value in (
            frame.globals[:46],
            menu.source_ids,
            menu.target_ids,
            menu.values,
        ):
            digest.update(value.tobytes())
        return digest.digest()

    def simulate(house_index, hidden, alternate, forced=()):
        response = branch_client.reset(
            dict(
                deck_indices=[house_index, 0],
                seed=0,
                first_player=0,
                max_commands=30,
                max_turns=1,
            ),
            teacher_labels=False,
        )
        if response.truncated:
            if response.stop_reason == "branch-effect-budget":
                stats["branch_effect_budget"] += 1
                return None
            if response.stop_reason != "unsupported":
                raise ValueError(response.stop_reason)
            stats["unsupported_roots"] += 1
            return None
        memory = hidden
        line = []
        can_branch = False
        archive_fork = target_fork = None
        while True:
            if response.truncated and response.stop_reason == "branch-effect-budget":
                stats["branch_effect_budget"] += 1
                return None
            if response.error:
                raise ValueError(response.error)
            frames = [
                frame_from_event(e, branch_client.metadata) for e in response.events
            ]
            if any(event.seat != seat for event in response.events):
                raise ValueError("Forecast contains another player's observation")
            if not frames:
                raise ValueError("Empty simulated path")
            if response.terminated:
                if response.winner in (0, 1):
                    value = 8.0 if response.winner == seat else -8.0
                elif response.stop_reason == "turn":
                    value = float(
                        games.leaf(
                            torch.from_numpy(games.leaf_features(frames[-1]))[None]
                        )[0]
                    )
                else:
                    return None
                return (value, line, can_branch, target_fork or archive_fork)
            _, memory = actor.encoder.encode_frames(frames, memory)
            options = candidates_from_response(response, branch_client.metadata)
            state_vector, action_features, base_scores, _ = actor.features(
                frames[-1], memory, options
            )
            logits = actor.adapter(
                *tensors(state_vector[None], action_features, base_scores),
                torch.zeros(len(options), dtype=torch.long),
            )[0]
            choice = int(logits.argmax())
            if line_search and not single_line and not can_branch:
                ranked = torch.argsort(logits, descending=True, stable=True).tolist()
                for other in ranked[1:]:
                    same = (
                        options.source_ids[choice] == options.source_ids[other]
                        and options.target_ids[choice] == options.target_ids[other]
                        and (options.values[choice] == options.values[other]).all()
                    )
                    if not same:
                        can_branch = True
                        if alternate:
                            choice = other
                        break
            key = menu_key(frames[-1], options) if line_search else None
            if len(line) < len(forced):
                expected_key, choice = forced[len(line)]
                if expected_key != key or not 0 <= choice < len(options):
                    return None
            if focus_prompts and not forced:
                kinds = set(options.values[:, :22].argmax(axis=1))
                target = target_fork is None and 19 in kinds and kinds <= {9, 19, 21}
                archive = archive_fork is None and {6, 8} <= kinds
                if target or archive:
                    ranked = torch.argsort(
                        logits, descending=True, stable=True
                    ).tolist()
                    alternatives = []
                    seen = {
                        (
                            int(options.source_ids[choice]),
                            int(options.target_ids[choice]),
                            options.values[choice].tobytes(),
                        )
                    }
                    for candidate in ranked:
                        signature = (
                            int(options.source_ids[candidate]),
                            int(options.target_ids[candidate]),
                            options.values[candidate].tobytes(),
                        )
                        if signature in seen:
                            continue
                        seen.add(signature)
                        alternatives.append(candidate)
                        if len(alternatives) == 2:
                            break
                    if alternatives:
                        fork = (tuple(line), key, alternatives)
                        if target:
                            target_fork = fork
                        else:
                            archive_fork = fork
            if line_search:
                line.append((key, choice))
            response = branch_client.step(choice)

    def decide(frame, hidden, menu, rng, unadapted=False):
        if sampling_profile is None:
            observed = original(frame, hidden, menu, rng, unadapted)
        else:
            observed = original(
                frame, hidden, menu, rng, unadapted, sampling_profile=sampling_profile
            )
        selected, _, _, state, features, base, house = observed
        if not house:
            if cache:
                key, choice = cache.pop(0)
                if key == menu_key(frame, menu):
                    stats["followed"] += 1
                    stats["action_changes"] += int(choice != selected)
                    return (choice, *observed[1:])
                cache.clear()
                stats["mismatch"] += 1
            return observed
        cache.clear()
        stats["house"] += 1
        logits = actor.adapter(
            *tensors(state[None], features, base),
            torch.zeros(len(menu), dtype=torch.long),
        )[0]
        prior = (logits - logits.max()).clamp(min=-6)
        plans = []
        for house_index in range(len(menu)):
            plan = simulate(house_index, hidden, False)
            if plan is None:
                stats["fallback"] += 1
                return observed
            plans.append(plan)
        prelim = [
            row[0] + 0.05 * float(prior[house_index])
            for house_index, row in enumerate(plans)
        ]
        for house_index in (
            sorted(range(len(menu)), key=prelim.__getitem__, reverse=True)[:2]
            if line_search
            else ()
        ):
            if not plans[house_index][2]:
                continue
            plan = simulate(house_index, hidden, True)
            if plan is not None and plan[0] > plans[house_index][0] + 0.08:
                plans[house_index] = plan
                stats["alternate_lines"] += 1
        if line_search:
            values = [
                row[0] + 0.05 * float(prior[house_index])
                for house_index, row in enumerate(plans)
            ]
            best = max(range(len(menu)), key=values.__getitem__)
        else:
            values = torch.tensor([row[0] for row in plans]) + 0.05 * prior
            best = int(values.argmax())
        if focus_prompts and plans[best][3]:
            prefix, fork_key, alternatives = plans[best][3]
            for alternative in alternatives:
                stats["focused_probes"] += 1
                trial = simulate(
                    best, hidden, False, prefix + ((fork_key, alternative),)
                )
                if trial is not None and trial[0] > plans[best][0] + 0.08:
                    plans[best] = trial
                    stats["focused_picks"] += 1
            values[best] = plans[best][0] + 0.05 * float(prior[best])
        if values[best] - values[selected] < tie_margin:
            best = selected
        cache.extend(plans[best][1])
        stats["planned"] += 1
        stats["changed"] += int(best != selected)
        return (best, *observed[1:])

    def delegates_without_plan(menu):
        # When there is no cached action and no house to forecast, only the
        # fallback is executed. Its sample advances the same seat generator.
        return not cache and not (menu.values[:, 12] == 1).all()

    return decide, stats, delegates_without_plan


def controlled_decider(decide, stats, delegates_without_plan, fallback, advice=None):
    """Return whether an executed action was drawn from the fallback network."""

    def choose(frame, hidden, menu, rng, unadapted=False):
        if fallback is not None:
            fallback.greedy_evaluation = getattr(
                games.policy, "greedy_evaluation", False
            )
            if delegates_without_plan(menu):
                if advice is not None:
                    advice.append(("fallback", False))
                return fallback.decision(frame, hidden, menu, rng, unadapted), True
        previous = (
            stats["planned"],
            stats["followed"],
            stats["changed"] + stats["action_changes"],
        )
        # Preserve the deployed proposal's random stream for planned and unplanned
        # moves. If the planner delegates, sample the new policy using the same draw.
        fallback_rng = rng.clone_state() if fallback is not None else None
        result = decide(frame, hidden, menu, rng, unadapted)
        if stats["planned"] > previous[0]:
            kind = "house"
        elif stats["followed"] > previous[1]:
            kind = "line"
        else:
            kind = "fallback"
        if advice is not None:
            advice.append(
                (kind, stats["changed"] + stats["action_changes"] > previous[2])
            )
        if kind == "fallback" and fallback is not None:
            result = fallback.decision(frame, hidden, menu, fallback_rng, unadapted)
        return result, kind == "fallback"

    return choose


@torch.inference_mode()
def planned(
    job,
    *,
    critic,
    path,
    line_search,
    focus_prompts,
    allow_eval_caps=False,
    single_line=False,
    collect_guidance=False,
    collect_turn_values=False,
    fallback_actor=None,
    sampling_profile=None,
    record_summary=False,
):
    if sampling_profile is not None and (
        collect_guidance or fallback_actor is not None
    ):
        raise ValueError(
            "A sampling profile requires the same deployed actor throughout the game"
        )
    if collect_guidance and fallback_actor is not None:
        raise ValueError("Supervised trajectories require the original planner")
    actor = games.policy
    original = actor.decision
    decide, stats, delegates_without_plan = turn_decider(
        0,
        critic=critic,
        path=path,
        line_search=line_search,
        focus_prompts=focus_prompts,
        single_line=single_line,
        sampling_profile=sampling_profile,
    )
    advice = []
    if collect_guidance or fallback_actor is not None:
        fallback = None
        if fallback_actor is not None:
            from deployed_ppo import fallback_policy

            fallback = fallback_policy(fallback_actor)
        choose = controlled_decider(
            decide,
            stats,
            delegates_without_plan,
            fallback,
            advice if collect_guidance else None,
        )

        def action(*args):
            return choose(*args)[0]

        actor.decision = action
    else:
        actor.decision = decide
    try:
        row, episode = games.play(
            job,
            allow_eval_caps=allow_eval_caps,
            omit_ppo_timeouts=collect_guidance,
            allow_effect_budget=collect_guidance,
            collect_turn_values=collect_turn_values,
            record_summary=record_summary,
        )
        if record_summary:
            row.search.seats.add().counts.update(stats)
        else:
            row["search"] = dict(stats)
        if collect_guidance:
            if episode is not None:
                from search_guidance import apply_advice

                counts = apply_advice(actor.adapter, episode, advice)
                if record_summary:
                    row.supervision.update(counts)
                else:
                    row["supervision"] = counts
            return row, episode
        return row
    finally:
        actor.decision = original


def main():
    p = argparse.ArgumentParser()
    for k in ("parent", "adapter", "critic", "out"):
        p.add_argument(k, type=Path)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--games", type=int, required=True)
    p.add_argument("--workers", type=int)
    p.add_argument(
        "--split", choices=("train", "validation", "test"), default="validation"
    )
    p.add_argument("--balance-openers", action="store_true")
    p.add_argument("--line-search", action="store_true")
    p.add_argument(
        "--focus-prompts",
        action="store_true",
        help="Also compare alternative targets or archive choices in the highest-valued turn line",
    )
    a = p.parse_args()
    if a.focus_prompts:
        a.line_search = True
    if a.workers is None:
        a.workers = rollout_workers()
    if a.games < 2 or a.games % 2 or a.workers < 1:
        p.error("Use a positive even number of games and a positive worker count")
    a.out.mkdir(exist_ok=False, parents=True)
    pool = Games(a.parent, a.out, a.workers, public_preview=True)
    try:
        if a.split != "train":
            specs = evaluation_specs(
                pool.plan,
                pool.splits[a.split],
                pool.args,
                a.seed,
                a.games,
                a.balance_openers,
            )
        else:
            specs = []
            for deal in range(a.games // 2):
                seed = a.seed + deal
                decks = random.Random(seed).sample(pool.splits["train"], 2)
                for side in (0, 1):
                    specs.append(
                        job_spec(
                            pool.plan,
                            decks if side == 0 else decks[::-1],
                            seed,
                            (deal + side) % 2,
                            pool.args,
                        )
                    )
        jobs = [(i, spec, a.adapter, "evaluate") for i, spec in enumerate(specs)]
        rows = list(
            pool.pool.map(
                partial(
                    planned,
                    record_summary=True,
                    critic=a.critic,
                    path=a.out,
                    line_search=a.line_search,
                    focus_prompts=a.focus_prompts,
                ),
                jobs,
            )
        )
        write_records(a.out, "games", rows)
        summary = dict(
            games=len(rows),
            wins=sum(r.winner == 0 for r in rows),
            search={
                k: sum(r.search.seats[0].counts.get(k, 0) for r in rows)
                for k in (
                    "house",
                    "planned",
                    "changed",
                    "followed",
                    "action_changes",
                    "mismatch",
                    "alternate_lines",
                    "focused_probes",
                    "focused_picks",
                )
            },
        )
        (a.out / "run.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary), flush=True)
    finally:
        pool.close()


if __name__ == "__main__":
    main()
