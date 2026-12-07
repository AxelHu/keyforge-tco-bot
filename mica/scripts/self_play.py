"""Outcome-only PPO from both seats of the same sampled policy on independent deck splits."""

import argparse
from collections import defaultdict
import fcntl
import json
import os
from pathlib import Path
import random
import time

import games
import game_records as records
from fit import checkpoint, optimize
from games import Games, job_spec, read_checkpoint, rollout_workers
from campaign_storage import CheckpointRetention, add_checkpoint_option, finish_progress
from set_schedule import eligible_training_groups, empty_costs, longest_first, training_pair
from policy import upgrade_public_actions
from policy import Adapter, model_tensor_hash, np, torch


@torch.inference_mode()
def play_both_record(job, *, controllers=None, record_card_exposure=False, record_history=False,
                     seat_policies=None, collect_episodes=True):
    index, spec, adapter = job
    if seat_policies is None:
        games.load_adapter(adapter)
        seat_policies = (games.policy, games.policy)
    client = games.client
    rng = [
        torch.Generator().manual_seed(spec["policy_seed"] ^ salt)
        for salt in (0, 0x65A03B)
    ]
    memory = [policy.trunk.initial_memory() for policy in seat_policies]
    pending = [[], []]
    histories = None
    if record_history:
        from recurrent_ppo import SeatHistory
        histories = [SeatHistory(record_house_zones=hasattr(policy.adapter, "house_gate")) for policy in seat_policies]
    commands = [-1, -1]
    traces = [defaultdict(list), defaultdict(list)]
    counts = [0, 0]
    decode_frame, decode_menu = games.observation_decoders
    exposure = games.CardExposure(track_contexts=True) if record_card_exposure else None
    start = time.monotonic()
    reply = client.reset(spec, teacher_labels=False, teacher_seats=())
    while not reply.terminated and not reply.truncated and not reply.error:
        seat = reply.active_seat
        if seat not in (0, 1) or reply.teacher_index != -1 or len(reply.candidates) < 2:
            raise ValueError("Invalid self-play decision")
        for event in reply.events:
            who = event.seat
            if event.command != commands[who] + 1:
                raise ValueError("Non-contiguous private history")
            commands[who] = event.command
            pending[who].append(decode_frame(event, client.metadata))
        if commands[0] != commands[1] or not pending[seat]:
            raise ValueError("Missing per-seat private observation")
        policy = seat_policies[seat]
        frames = pending[seat]
        _, memory[seat] = policy.encoder.encode_frames(frames, memory[seat])
        menu = decode_menu(reply, client.metadata)
        if histories is not None:
            histories[seat].append(frames, menu)
        args = frames[-1], memory[seat], menu, rng[seat]
        if controllers is None:
            action, trainable = policy.decision(*args), True
        else:
            action, trainable = controllers[seat](*args)
        choice, logp, value, state, features, base, _ = action
        if exposure is not None:
            exposure.observe(frames[-1], menu, choice, trainable)
        pending[seat] = []
        counts[seat] += 1
        if not trainable or not collect_episodes:
            reply = client.step(choice)
            continue
        trace = traces[seat]
        for key, item in (
            ("states", state),
            ("actions", features),
            ("base", base),
            ("sizes", len(menu)),
            ("choices", choice),
            ("old", logp),
            ("values", value),
        ):
            trace[key].append(item)
        reply = client.step(choice)
    if reply.error or reply.metrics.teacher_calls:
        raise ValueError(
            f"Self-play referee error: {reply.error}, teacher calls {reply.metrics.teacher_calls}"
        )
    row = records.GameRecord(
        game=index,
        spec=spec,
        decisions=counts,
        commands=reply.metrics.commands,
        teacher_calls=reply.metrics.teacher_calls,
        fingerprint=reply.fingerprint,
        stop=reply.stop_reason,
        winner=None,
        seconds=time.monotonic() - start,
    )
    if exposure is not None:
        exposure.write_record(row)
    if controllers is not None:
        row.sampled.extend(len(t["choices"]) for t in traces)
    if (
        reply.truncated
        and reply.stop_reason in ("command-limit", "turn-limit")
        and reply.winner == -1
    ):
        return row, []
    if not reply.terminated or reply.winner not in (0, 1) or not all(counts):
        raise ValueError(f"Invalid terminal self-play game {index}")
    row.winner = int(reply.winner)
    episodes = []
    for seat, trace in enumerate(traces):
        if not trace["choices"]:
            continue
        episodes.append(
            dict(
                states=np.stack(trace["states"]),
                actions=np.concatenate(trace["actions"]),
                base=np.concatenate(trace["base"]),
                sizes=np.asarray(trace["sizes"]),
                choices=np.asarray(trace["choices"]),
                old=np.asarray(trace["old"], np.float32),
                values=np.asarray(trace["values"], np.float32),
                reward=1.0 if reply.winner == seat else -1.0,
                **(histories[seat].pack() if histories is not None else {}),
            )
        )
    return row, episodes


def play_both(job, *, controllers=None, record_card_exposure=False):
    row, episodes = play_both_record(job, controllers=controllers, record_card_exposure=record_card_exposure)
    return records.legacy_row(row), episodes


def against_tactical_record(job):
    index, spec, adapter = job
    row, episode = games.play(
        (index, spec, adapter, "ppo"), omit_ppo_timeouts=True, record_summary=True
    )
    row.seconds = row.worker_seconds
    row.stop = row.stop_reason if row.HasField("stop_reason") else "victory"
    row.learner_labels = 0
    row.opponent = "tactical-toc-v2"
    if row.teacher_calls < 1:
        raise ValueError("Fixed opponent made no decisions")
    return row, [episode] if episode is not None else []


def against_tactical(job):
    row, episodes = against_tactical_record(job)
    result = records.legacy_row(row)
    result["decisions"] = row.decisions[0]
    return result, episodes


def training_specs(pool, splits, seed, count, aoa_every=0):
    cota = splits["old_train"] + splits["new_train"]
    specs = []
    for i in range(count):
        draw = seed + i
        from_aoa = aoa_every > 0 and draw % aoa_every == aoa_every - 1
        roster = splits["aoa_train"] if from_aoa else cota
        specs.append(
            job_spec(
                pool.plan, random.Random(draw).sample(roster, 2), draw, i % 2, pool.args
            )
        )
    return specs


def all_set_specs(pool, groups, seed, count):
    return [
        job_spec(
            pool.plan,
            training_pair(groups, seed + i),
            seed + i,
            ((seed + i) // 2) % 2,
            pool.args,
        )
        for i in range(count)
    ]


def run(a):
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    torch.set_num_threads(2)
    torch.manual_seed(72962)
    torch.use_deterministic_algorithms(True)
    parent, initial = read_checkpoint(a.parent), read_checkpoint(a.initial)
    if (
        initial["stage"] != ("targeted" if a.fresh_ppo_lr is not None else "ppo")
        or initial["parent"] != parent["policy_sha256"]
        or initial["adapter_sha256"] != model_tensor_hash(initial["adapter"])
        or not initial["optimizer"]
    ):
        raise ValueError("Expected a verified PPO checkpoint and optimizer")
    manifest = json.loads(a.curriculum.read_text())
    splits = manifest["splits"]
    groups = manifest.get("set_groups")
    if groups is not None:
        groups = eligible_training_groups(groups)
        if not groups:
            raise ValueError("No eligible training products")
        if a.aoa_every:
            raise ValueError("The all-set curriculum already includes AoA")
        training = [i for group in groups.values() for i in group["train"]]
    else:
        training = splits["old_train"] + splits["new_train"]
    dispatch = a.dispatch or ("longest-first" if groups else "fifo")
    if dispatch == "longest-first" and not groups:
        raise ValueError(
            "Need a set-stratified curriculum to estimate matchup durations"
        )
    if a.aoa_every:
        if len(splits.get("aoa_train", [])) < 2:
            raise ValueError("Separate AoA training decks are required")
        training += splits["aoa_train"]
    if len(set(training)) != len(training) or set(training).intersection(
        splits["test"]
        + splits["validation"]
        + splits.get("cross_set", [])
        + splits.get("probe", [])
    ):
        raise ValueError("Overlapping deck sets")
    contract = dict(
        schema="kf-two-seat-ppo-v1",
        pool=manifest["pool_hash"],
        training_indices=training,
        parent=initial["parent"],
        initial=initial["adapter_sha256"],
        seed=a.seed,
        games_per_round=a.games_per_round,
        credit_clock="turn",
        teacher_calls=0,
    )
    if a.opponent_rounds:
        contract.pop("teacher_calls")
        contract.update(
            schema="kf-fixed-opponent-then-self-ppo-v1",
            opponent_rounds=a.opponent_rounds,
            opponent_physical_bindings="d42b94be31ffb23ef1a9bc62219677544d4f92642f5929d432e58b3d0e917bdb",
            learner_labels=0,
            opponent="tactical-toc-v2",
        )
    if a.fresh_ppo_lr is not None:
        contract["fresh_ppo_lr"] = a.fresh_ppo_lr
    if groups:
        contract["set_groups"] = groups
        contract["schedule"] = "balanced-within-and-across-sets-v1"
    if a.aoa_every:
        contract["aoa_every"] = a.aoa_every
        contract["aoa_train_indices"] = splits["aoa_train"]
    plan = a.out / "plan.json"
    if plan.exists():
        if json.loads(plan.read_text()) != contract:
            raise ValueError("Incompatible continuation")
    else:
        if any(a.out.glob("*.pt")):
            raise ValueError("Missing continuation contract")
        plan.write_text(json.dumps(contract, indent=2))
    finish_progress(a.out)
    last = max(
        (int(f.stem) for f in a.out.glob("*.pt") if f.stem.isnumeric()), default=0
    )
    costs = empty_costs()
    index_set = {
        i: number for number, group in (groups or {}).items() for i in group["train"]
    }
    if dispatch == "longest-first":
        for earlier in range(1, last + 1):
            records.update_durations(costs, records.read_round(a.out, earlier), index_set)
    pins = list(getattr(a, "keep_checkpoint", ()))
    if a.opponent_rounds:
        pins.append(a.opponent_rounds)
    retention = CheckpointRetention(
        a.out, last, pins,
        archive_before_prune=getattr(a, "archive_before_prune", False),
    )
    previous = a.out / f"{last}.pt" if last else a.initial
    ck = read_checkpoint(previous)
    if (
        ck["parent"] != initial["parent"]
        or model_tensor_hash(ck["adapter"]) != ck["adapter_sha256"]
    ):
        raise ValueError("Bad resume checkpoint")
    model = Adapter.restored(parent["house_head"]["coefficients"], ck["adapter"]).to(
        a.device
    )
    start_fresh = not last and a.fresh_ppo_lr is not None
    lr = a.fresh_ppo_lr if start_fresh else ck["optimizer"]["param_groups"][0]["lr"]
    opt = torch.optim.Adam(model.parameters(), lr=lr)
    if not start_fresh:
        opt.load_state_dict(ck["optimizer"])
    upgrade_public_actions(model, opt)
    use_fixed = last < a.opponent_rounds
    pool = Games(
        a.parent,
        a.out,
        a.workers,
        reference=not use_fixed,
        curriculum=a.curriculum,
        qualified_opponent=use_fixed,
    )
    if splits["old_train"] != pool.splits["train"] or set(training).intersection(
        pool.splits["validation"] + pool.splits["test"]
    ):
        pool.close()
        raise ValueError(
            "Expanded training includes an original holdout or changes its base split"
        )
    try:
        for r in range(last + 1, a.rounds + 1):
            if use_fixed and r > a.opponent_rounds:
                pool.close()
                use_fixed = False
                pool = Games(
                    a.parent, a.out, a.workers, reference=True, curriculum=a.curriculum
                )
            seed = a.seed + (r - 1) * a.games_per_round
            if groups:
                specs = all_set_specs(pool, groups, seed, a.games_per_round)
            else:
                specs = training_specs(
                    pool, splits, seed, a.games_per_round, a.aoa_every
                )
            jobs = [(i, spec, previous) for i, spec in enumerate(specs)]
            if dispatch == "longest-first":
                jobs = longest_first(jobs, costs, index_set)
            started = time.monotonic()
            completed = sorted(
                pool.pool.map(against_tactical_record if use_fixed else play_both_record, jobs),
                key=lambda item: item[0].game,
            )
            rows = [row for row, _ in completed]
            episodes = [episode for _, pair in completed for episode in pair]
            del completed
            if dispatch == "longest-first":
                records.update_durations(costs, rows, index_set)
            seconds = time.monotonic() - started
            records.write_round(a.out, r, rows)
            decisions = sum(len(ep["choices"]) for ep in episodes)
            if not decisions:
                raise ValueError("No completed games")
            t = time.monotonic()
            fit = optimize(
                model,
                opt,
                episodes,
                "ppo",
                r,
                epochs=2,
                batch_size=512,
                credit_clock="turn",
            )
            info = dict(
                round=r,
                games=len(rows),
                completed=sum(row.winner in (0, 1) for row in rows),
                episodes=len(episodes),
                decisions=decisions,
                rollout_seconds=seconds,
                fit_seconds=time.monotonic() - t,
                teacher_calls=sum(x.teacher_calls for x in rows),
                **(
                    {
                        "opponent": "tactical-toc-v2" if use_fixed else "self",
                        "learner_labels": 0,
                        "wins_against_fixed": sum(row.winner == 0 for row in rows)
                        if use_fixed
                        else None,
                    }
                    if a.opponent_rounds
                    else {}
                ),
                **({"dispatch": dispatch} if groups else {}),
                **fit,
            )
            previous = a.out / f"{r}.pt"
            pending = a.out / "pending-progress.tmp"
            pending.write_text(json.dumps(info))
            pending.replace(a.out / "pending-progress.json")
            checkpoint(previous, model, opt, initial["parent"], r, "ppo")
            finish_progress(a.out)
            retention.committed(r)
            print(json.dumps(info), flush=True)
    finally:
        pool.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("parent", "initial", "curriculum", "out"):
        p.add_argument(name, type=Path)
    p.add_argument(
        "--workers", type=int, help="Defaults to the effective CPU and memory budget"
    )
    p.add_argument(
        "--dispatch",
        choices=("fifo", "longest-first"),
        help="Prioritize historically long matchups; gradient order stays fixed",
    )
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--rounds", type=int, required=True)
    p.add_argument(
        "--opponent-rounds",
        type=int,
        default=0,
        help="Initial on-policy rounds against the fixed tactical opponent, with zero learner labels",
    )
    p.add_argument("--games-per-round", type=int, default=64)
    p.add_argument(
        "--aoa-every",
        type=int,
        default=0,
        help="Sample both decks from the AoA training split in every Nth game",
    )
    p.add_argument("--device", choices=("cuda", "cpu"), default="cpu")
    p.add_argument(
        "--fresh-ppo-lr",
        type=float,
        help="Start a fresh PPO optimizer after a targeted guidance checkpoint",
    )
    add_checkpoint_option(p)
    a = p.parse_args()
    if a.fresh_ppo_lr is not None and not 0 < a.fresh_ppo_lr <= 1:
        p.error("Expected a positive finite learning rate at most 1")
    if a.workers is None:
        a.workers = rollout_workers()
    if not 0 <= a.opponent_rounds < a.rounds:
        p.error("Reserve at least one final teacher-free self-play round")
    if a.aoa_every < 0 or min(a.workers, a.rounds, a.games_per_round) < 1:
        p.error("Use positive budgets")
    a.out.mkdir(exist_ok=True, parents=True)
    with (a.out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(a)


if __name__ == "__main__":
    main()
