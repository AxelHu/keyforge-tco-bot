"""Outcome-only PPO with a direct neural actor or an explicitly requested historical planner."""

import argparse
from collections import Counter
from concurrent.futures import as_completed
from copy import copy
from functools import partial
import fcntl
import json
from pathlib import Path
import time

import games
import game_records as records
from all_set_eval import scored_job
from fit import KEY_TRACE_LAMBDA, checkpoint, optimize
from games import Games, job_spec, read_checkpoint
from campaign_storage import CheckpointRetention, add_checkpoint_option, finish_progress
from neural_plan import controlled_decider, turn_decider
from policy import upgrade_public_actions, public_action_schema
from policy import Adapter, model_tensor_hash, np, torch
from registered_campaign import digest, read, save
from self_play import play_both_record
from set_schedule import eligible_training_groups, empty_costs, longest_first, training_pair


def selected_fallback(actor):
    """Resolve the accepted delegated policy in a selected deployment bundle."""
    manifest = actor.parent.parent / "selection.json"
    if not manifest.is_file():
        return None
    selected = read(manifest)
    if "fallback_actor" not in selected:
        return None
    path = manifest.parent / selected["fallback_actor"]
    if (
        digest(actor) != selected["actor_sha256"]
        or digest(path) != selected["fallback_actor_sha256"]
    ):
        raise ValueError("Selected deployment checkpoint mismatch")
    return path


def fallback_policy(path):
    if getattr(games, "fallback_revision", None) != path:
        artifact = read_checkpoint(path)
        if (
            artifact["parent"] != games.policy.parent_hash
            or model_tensor_hash(artifact["adapter"]) != artifact["adapter_sha256"]
        ):
            raise ValueError("Wrong fallback checkpoint")
        # Share the frozen encoder, not a bound game-specific decision function.
        actor = copy(games.policy)
        actor.__dict__.pop("decision", None)
        actor.adapter = Adapter.restored(actor.coefficients, artifact["adapter"]).eval()
        games.fallback_policy = actor
        games.fallback_revision = path
    return games.fallback_policy


@torch.inference_mode()
def play_deployed_record(job, *, base_actor, turn_critic, directory):
    index, spec, fallback = job
    games.load_adapter(base_actor)
    actor = fallback_policy(fallback)
    controllers, counters = [], []
    for seat in (0, 1):
        decide, stats, delegates_without_plan = turn_decider(
            seat,
            critic=turn_critic,
            path=directory,
            line_search=True,
            focus_prompts=True,
        )
        controllers.append(
            controlled_decider(decide, stats, delegates_without_plan, actor)
        )
        counters.append(stats)
    row, episodes = play_both_record((index, spec, base_actor), controllers=controllers)
    for counter in counters:
        row.search.seats.add().counts.update(counter)
    for seat, c in enumerate(counters):
        if (
            row.sampled[seat] + c["planned"] + c["followed"]
            != row.decisions[seat]
        ):
            raise ValueError("A deployed decision was lost or counted twice")
    return row, episodes


@torch.inference_mode()
def play_fixed_record(job, *, base_actor, turn_critic, directory, record_card_exposure=False):
    """Train on delegated actions against the same fixed opponent used for evaluation."""
    index, spec, weights = job

    def attempt(_):
        acting_weights = weights if turn_critic is None else base_actor
        games.load_adapter(acting_weights)
        actor = games.policy
        original = actor.decision
        stats = Counter()
        if turn_critic is not None:
            decide, stats, delegates = turn_decider(
                0, critic=turn_critic, path=directory, line_search=True, focus_prompts=True
            )
            choose = controlled_decider(decide, stats, delegates, fallback_policy(weights))
        sampled = []
        exposure = games.CardExposure(track_contexts=turn_critic is None) if record_card_exposure else None

        def action(*args):
            if turn_critic is None:
                result, learn = original(*args), True
            else:
                result, learn = choose(*args)
            sampled.append(learn)
            if exposure is not None:
                frame, _, menu, *_ = args
                exposure.observe(frame, menu, result[0], learn)
            return result

        actor.decision = action
        try:
            row, ep = games.play(
                (index, spec, acting_weights, "ppo"),
                omit_ppo_timeouts=True,
                allow_effect_budget=True,
                record_summary=True,
            )
        finally:
            actor.decision = original
        if len(sampled) != row.decisions[0] or sum(sampled) + stats["planned"] + stats["followed"] != len(sampled):
            raise ValueError("Fixed-opponent PPO decision accounting mismatch")
        if row.winner in (0, 1) and row.teacher_calls < 1:
            raise ValueError("Fixed opponent did not play")
        if exposure is not None:
            exposure.write_record(row)
        row.sampled.append(sum(sampled))
        row.search.seats.add().counts.update(stats)
        episodes = []
        if turn_critic is None:
            if ep is not None:
                if len(ep["choices"]) != row.decisions[0] or "teacher" in ep:
                    raise ValueError("Direct PPO decision accounting mismatch")
                episodes.append(ep)
            return row, episodes
        if ep is not None and any(sampled):
            take = np.array(sampled, dtype=bool)
            action_mask = np.repeat(take, ep["sizes"])
            episodes.append(
                {
                    key: value[action_mask]
                    if key in ("actions", "base")
                    else value[take]
                    if key != "reward"
                    else value
                    for key, value in ep.items()
                }
            )
        return row, episodes

    result = scored_job(attempt, job, True)
    if isinstance(result, dict):
        row = records.from_legacy(result)
        row.decisions.append(0)
        row.sampled.append(0)
        row.search.seats.add()
        row.teacher_calls = 0
        if record_card_exposure:
            games.CardExposure(track_contexts=True).write_record(row)
        return row, []
    return result


def play_direct_record(job, *, record_card_exposure=False, record_history=False):
    play = partial(play_both_record, record_card_exposure=record_card_exposure, record_history=record_history)
    result = scored_job(play, job, True)
    if isinstance(result, dict):
        row = records.from_legacy(result)
        row.decisions.extend((0, 0))
        row.teacher_calls = 0
        if record_card_exposure:
            games.CardExposure(track_contexts=True).write_record(row)
        episodes = []
    else:
        row, episodes = result
    row.sampled.extend(row.decisions)
    row.search.SetInParent()
    return row, episodes


def play_direct_both(job, *, record_card_exposure=False):
    row, episodes = play_direct_record(job, record_card_exposure=record_card_exposure)
    return records.legacy_row(row), episodes


def play_fixed(job, **kwargs):
    row, episodes = play_fixed_record(job, **kwargs)
    return records.legacy_row(row), episodes


def play_deployed(job, **kwargs):
    row, episodes = play_deployed_record(job, **kwargs)
    return records.legacy_row(row), episodes


def run(a):
    planner = a.historical_turn_planner
    cap = getattr(a, "key_credit_cap", None)
    if cap is not None and (not 0 <= cap <= 1 or planner or a.paired_deals):
        raise ValueError("Key credit requires direct, unpaired PPO and a cap in [0, 1]")
    torch.set_num_threads(2)
    torch.manual_seed(90271)
    torch.use_deterministic_algorithms(True)
    parent, initial = read_checkpoint(a.parent), read_checkpoint(a.actor)
    if (
        initial["parent"] != parent["policy_sha256"]
        or model_tensor_hash(initial["adapter"]) != initial["adapter_sha256"]
    ):
        raise ValueError("Invalid initial actor")
    groups = eligible_training_groups(read(a.curriculum)["set_groups"])
    decks = read(a.curriculum.with_name("pool.json"))["decks"]
    training = {i for g in groups.values() for i in g["train"]}
    if training & {
        i
        for g in groups.values()
        for k in ("validation", "test", "probe")
        for i in g[k]
    }:
        raise ValueError("Overlapping decks")

    def native(i):
        d = decks[i]
        return (
            (d.get("expansion") or 341) in (341, 435)
            and not d.get("legacyPrintings")
            and not d.get("anomalyPrintings")
        )

    a.out.mkdir(exist_ok=True, parents=True)
    contract = dict(
        schema="kf-deployed-fallback-ppo-v1" if planner else "kf-direct-actor-ppo-v1",
        parent=initial["parent"],
        actor=digest(a.actor),
        curriculum=digest(a.curriculum),
        seed=a.seed,
        rounds=a.rounds,
        games=a.games,
        lr=a.lr,
        epochs=2,
        teacher_calls=0,
    )
    if cap is not None:
        contract["key_credit"] = dict(
            method="win-residual-gae-v1", cap=cap, gamma=1, trace_lambda=KEY_TRACE_LAMBDA
        )
    packed = getattr(a, "packed_observations", False)
    if packed:
        if planner:
            raise ValueError("Packed observations require direct neural PPO")
        contract["packed_observations"] = True
    if planner:
        contract.update(native=digest(a.native), broad=digest(a.broad))
    until = getattr(a, "until", None)
    if until is not None:
        contract["training_deadline_utc"] = until
    fallback = a.initial_fallback or (selected_fallback(a.actor) if planner else None)
    starting_weights = fallback or a.actor
    if fallback:
        contract["initial_fallback"] = digest(fallback)
    if getattr(a, "continue_optimizer", False):
        contract["continue_optimizer"] = True
    if a.fixed_opponent:
        contract.pop("teacher_calls")
        contract.update(opponent="tactical-toc-v2", learner_teacher_labels=False)
    rotate_cota = getattr(a, "rotate_cota_cross", False)
    exposure = getattr(a, "record_card_exposure", False)
    dispatch = getattr(a, "dispatch", "fifo")
    if dispatch == "longest-first":
        contract["dispatch"] = dispatch
    if rotate_cota:
        contract["rotate_cota_cross"] = True
    if exposure:
        contract["record_card_exposure"] = True
    if a.paired_deals:
        contract.update(
            paired_deals=True,
            sibling_baseline_weight=0.5,
            policy_seed_xor=0x47153DE0132,
        )
    plan = a.out / "plan.json"
    if plan.exists() and read(plan) != contract:
        raise ValueError("Incompatible deployed PPO resume")
    if not plan.exists() and any(a.out.glob("*.pt")):
        raise ValueError("Checkpoints have no plan")
    save(plan, contract)
    finish_progress(a.out)
    last = max((int(p.stem) for p in a.out.glob("*.pt") if p.stem.isdigit()), default=0)
    if last == a.rounds:
        return
    retention = CheckpointRetention(
        a.out, last, getattr(a, "keep_checkpoint", ()),
        archive_before_prune=getattr(a, "archive_before_prune", False),
    )
    previous = a.out / f"{last}.pt" if last else starting_weights
    ck = read_checkpoint(previous)
    if (
        ck["parent"] != initial["parent"]
        or model_tensor_hash(ck["adapter"]) != ck["adapter_sha256"]
    ):
        raise ValueError("Invalid resume")
    key_credit = None
    if cap is not None:
        saved_credit = ck.get("key_credit")
        if last and (saved_credit is None or saved_credit["cap"] != cap):
            raise ValueError("Missing or inconsistent key credit calibration on resume")
        weight = cap
        if saved_credit is not None:
            weight = float(np.clip(saved_credit["next_weight"], -cap, cap))
        key_credit = dict(cap=cap, weight=weight)
    model = Adapter.restored(parent["house_head"]["coefficients"], ck["adapter"]).to(
        a.device
    )
    opt = torch.optim.Adam(model.parameters(), lr=a.lr)
    if last or getattr(a, "continue_optimizer", False):
        if ck["stage"] != "ppo" or not ck.get("optimizer"):
            raise ValueError("Continuing PPO requires its saved optimizer state")
        opt.load_state_dict(ck["optimizer"])
        if any(group["lr"] != a.lr for group in opt.param_groups):
            raise ValueError("The saved PPO optimizer has a different learning rate")
    upgrade_public_actions(model, opt)
    index_set = {i: number for number, group in groups.items() for i in group["train"]}
    costs = empty_costs()
    duration_field = "worker_seconds" if a.fixed_opponent else "seconds"

    if dispatch == "longest-first":
        for completed_round in range(1, last + 1):
            records.update_durations(costs, records.read_round(a.out, completed_round), index_set, duration_field)
    n_native = max(1, round(a.workers * 0.1))
    pools = {}
    try:
        slots = ((True, n_native), (False, a.workers - n_native)) if planner else ((False, a.workers),)
        for k, n in slots:
            pools[k] = Games(
                a.parent,
                a.out,
                n,
                reference=not a.fixed_opponent,
                public_preview=(True if k else "registered") if planner else False,
                curriculum=a.curriculum,
                packed_observations=packed,
            )
        workers_by_mode = {
            original: partial(
                play_fixed_record if a.fixed_opponent else play_deployed_record,
                base_actor=a.actor,
                turn_critic=(a.native if original else a.broad) if planner else None,
                directory=a.out,
                **({"record_card_exposure": True} if exposure else {}),
            )
            for original in pools
        }
        if not planner and not a.fixed_opponent:
            workers_by_mode[False] = partial(play_direct_record, record_card_exposure=exposure)
        for r in range(last + 1, a.rounds + 1):
            if until is not None and r > 1 and time.time() >= until:
                break
            started = time.monotonic()
            jobs = []
            for i in range(a.games):
                slot = (r - 1) * a.games + i
                seed = a.seed + (slot // 2 if a.paired_deals else slot)
                pair = training_pair(groups, seed, rotate_cota_cross=rotate_cota)
                if not set(pair) <= training:
                    raise ValueError("Non-training matchup")
                original = planner and all(native(j) for j in pair)
                # The first-set specialist is frozen in both the incumbent and challenger.
                if original and all(
                    (decks[j].get("expansion") or 341) == 341 for j in pair
                ):
                    continue
                p = pools[original]
                spec = job_spec(p.plan, pair, seed, (seed // 2) % 2, p.args)
                if a.paired_deals and i % 2:
                    spec["policy_seed"] ^= contract["policy_seed_xor"]
                jobs.append((i, spec, original))
            if dispatch == "longest-first":
                jobs = longest_first(jobs, costs, index_set)
            pending = [
                pools[original].pool.submit(workers_by_mode[original], (i, spec, previous))
                for i, spec, original in jobs
            ]
            results = sorted(
                (f.result() for f in as_completed(pending)), key=lambda v: v[0].game
            )
            rows = [v[0] for v in results]
            if dispatch == "longest-first":
                records.update_durations(costs, rows, index_set, duration_field)
            if until is not None and sum(
                v.winner in (0, 1) for v in rows
            ) < 0.8 * len(rows):
                raise RuntimeError(
                    "Too few scored games for a reliable PPO update; see per-game failures"
                )
            paired = {}
            if a.paired_deals:
                decisive_pairs = agreed = 0
                for (left, le), (right, re) in zip(
                    results[::2], results[1::2], strict=True
                ):
                    sibling = type(left.spec)()
                    sibling.CopyFrom(left.spec)
                    sibling.policy_seed ^= contract["policy_seed_xor"]
                    if (
                        sibling != right.spec
                        or left.game % 2
                        or right.game != left.game + 1
                    ):
                        raise ValueError("Mismatched sibling deal")
                    if left.winner not in (0, 1) or right.winner not in (0, 1):
                        continue
                    decisive_pairs += 1
                    agreed += left.winner == right.winner
                    for row, trajectories, winner in (
                        (left, le, right.winner),
                        (right, re, left.winner),
                    ):
                        seats = [seat for seat, n in enumerate(row.sampled) if n]
                        for seat, episode in zip(seats, trajectories, strict=True):
                            episode["sibling_reward"] = 1.0 if winner == seat else -1.0
                paired = {"decisive_pairs": decisive_pairs, "agreed_pairs": agreed}
            episodes = [e for _, ee in results for e in ee]
            elapsed = time.monotonic() - started
            records.write_round(a.out, r, rows)
            started = time.monotonic()
            fit = optimize(
                model,
                opt,
                episodes,
                "ppo",
                r,
                epochs=2,
                batch_size=384,
                credit_clock="paired-outcome" if a.paired_deals else "outcome",
                key_credit=key_credit,
            )
            if not planner:
                trained = sum(len(ep["choices"]) for ep in episodes)
                expected = sum(sum(row.decisions) for row in rows if row.winner in (0, 1))
                if trained != expected:
                    raise ValueError("Direct PPO decision accounting mismatch")
                # The feature at 12 marks a house decision. Count exactly the
                # menus present in the optimizer batch, including both self-play seats.
                houses = sum(int(np.logical_and.reduceat(
                    ep["actions"][:, 12] == 1, ep["sizes"].cumsum() - ep["sizes"]
                ).sum()) for ep in episodes)
                if a.fixed_opponent and houses != sum(
                    row.houses for row in rows if row.winner in (0, 1)
                ):
                    raise ValueError("Direct PPO house decision accounting mismatch")
            coverage = sum(
                (Counter(seat.counts) for row in rows for seat in row.search.seats), Counter()
            )
            info = dict(
                public_action_schema=public_action_schema().hex(),
                round=r,
                games=len(rows),
                completed=sum(v.winner in (0, 1) for v in rows),
                episodes=len(episodes),
                decisions=sum(len(ep["choices"]) for ep in episodes),
                total_decisions=sum(sum(v.decisions) for v in rows),
                **({} if planner else {"decision_mode": "actor", "trained_house_decisions": houses}),
                planned=coverage["planned"],
                followed=coverage["followed"],
                teacher_calls=sum(v.teacher_calls for v in rows),
                rollout_seconds=elapsed,
                fit_seconds=time.monotonic() - started,
                **fit,
                **paired,
            )
            save(a.out / "pending-progress.json", info)
            previous = a.out / f"{r}.pt"
            calibration = fit.get("key_credit")
            checkpoint(previous, model, opt, initial["parent"], r, "ppo", key_credit=calibration)
            if calibration is not None:
                key_credit["weight"] = calibration["next_weight"]
            finish_progress(a.out)
            retention.committed(r)
            print(json.dumps(info), flush=True)
    finally:
        for p in pools.values():
            p.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("parent", "actor"):
        p.add_argument(key, type=Path)
    for key in ("native", "broad"):
        p.add_argument(key, type=Path, nargs="?", help="Turn scorer for historical planner reproduction")
    for key in ("curriculum", "out"):
        p.add_argument(key, type=Path)
    p.add_argument("--continue-optimizer", action="store_true", help="Carry the starting PPO checkpoint's Adam state into this run")
    p.add_argument(
        "--initial-fallback",
        type=Path,
        help="Override the selected delegated policy with this starting checkpoint",
    )
    p.add_argument(
        "--fixed-opponent",
        action="store_true",
        help="Use tactical-toc-v2 in the opponent seat",
    )
    p.add_argument(
        "--until", type=int, help="UTC timestamp to stop starting further PPO batches"
    )
    p.add_argument(
        "--dispatch", choices=("fifo", "longest-first"), default="fifo",
        help="Dispatch historically longer set matchups first within each synchronous PPO batch",
    )
    p.add_argument(
        "--key-credit-cap", type=float,
        help="Use win-calibrated key-gap GAE with this absolute slope limit (0 uses GAE without keys)",
    )
    p.add_argument("--packed-observations", action="store_true",
                   help="Decode referee float32 rows directly from their packed wire representation")
    p.add_argument("--workers", type=int, required=True)
    p.add_argument("--rounds", type=int, default=24)
    p.add_argument("--games", type=int, default=44)
    p.add_argument("--seed", type=int, default=3951000000)
    p.add_argument("--lr", type=float, default=0.00008)
    p.add_argument("--device", choices=("cpu", "cuda"), default="cuda")
    p.add_argument(
        "--paired-deals",
        action="store_true",
        help="Replay each deal with independent actor randomness and use the sibling outcome as a training-only baseline",
    )
    p.add_argument("--rotate-cota-cross", action="store_true", help="Visit every CotA home deck in cross-set training matches")
    p.add_argument("--record-card-exposure", action="store_true", help="Record distinct observed hand cards and chosen plays at learner decisions")
    p.add_argument("--historical-turn-planner", action="store_true",
                   help="Reproduce a historical hybrid rollout and its delegated-action updates")
    add_checkpoint_option(p)
    a = p.parse_args()
    if a.historical_turn_planner and (a.native is None or a.broad is None):
        p.error("Historical planning requires the native and broad turn scorers")
    if a.record_card_exposure and a.historical_turn_planner and not a.fixed_opponent:
        p.error("Card exposure telemetry for planned self-play is unsupported")
    if a.paired_deals and a.games % 2:
        p.error("Paired-deal training requires an even number of games per round")
    if a.workers < (2 if a.historical_turn_planner else 1) or min(a.games, a.rounds) <= 0 or not 0 < a.lr <= 1:
        p.error("Invalid training schedule")
    a.out.mkdir(exist_ok=True, parents=True)
    with (a.out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(a)
