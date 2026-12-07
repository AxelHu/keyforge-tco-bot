"""Collect complete natural episodes and commit exactly one optimizer batch at a time."""

from copy import deepcopy
import json
import random
import time

from kf_learning.optim import update_bc, update_ppo
from kf_learning.rollout import collect_episode
from train import atomic_json, job_spec, report_resources

from .checkpoint import save
from .statistics import count_episode, sample_bc_fit


def budget_stop(args, accounting, progress, started):
    if progress["games"] >= args.max_games:
        return "game_budget_reached"
    if time.monotonic() - started >= args.wall_seconds:
        return "wall_budget_reached"
    if accounting.commands + args.max_commands > args.command_budget:
        return "command_budget_reached"
    return None


def gather_batch(client, model, generator, args, plan, train_decks, stats, accounting, started):
    trajectories = []
    decisions = 0
    tensor_bytes = 0
    limit = args.buffer_mib * 1024 * 1024
    progress = stats["progress"]
    mode = "teacher" if args.stage == "bc" else "selfplay"
    while decisions < args.batch_decisions:
        stop = budget_stop(args, accounting, progress, started)
        if stop:
            return stop, [], decisions, tensor_bytes
        index = progress["games"]
        seed = args.episode_seed_start + index
        decks = random.Random(seed).sample(train_decks, 2)
        spec = job_spec(plan, decks, seed, index % 2, args)
        generator.manual_seed(spec["policy_seed"])
        accounting.begin(spec)
        episode = collect_episode(
            client, model, spec, mode, generator, fast_forward=not args.no_fast_forward,
            max_tensor_bytes=limit - tensor_bytes,
        )
        accounting.finish(episode)
        count_episode(stats, episode)
        if episode.usable:
            accepted = [trajectory for trajectory in episode.trajectories if trajectory.decisions]
            trajectories.extend(accepted)
            decisions += episode.decisions
            tensor_bytes += sum(trajectory.nbytes for trajectory in accepted)
        # The final response may include additional candidate bytes. Enforce the total at
        # the game boundary as well, before an optimizer step could consume the batch.
        if tensor_bytes > limit:
            return "buffer_limit_reached", [], decisions, tensor_bytes
        rejected = stats["outcomes"]["unusable_games"]
        if progress["games"] >= args.failure_check_games and rejected / progress["games"] > args.max_failure_rate:
            return "excessive_caps_or_errors", [], decisions, tensor_bytes
        del episode
    return None, trajectories, decisions, tensor_bytes


def write_report(output, report, client, accounting, started):
    report["transport"] = client.counters()
    report["invocation_commands"] = accounting.commands
    report["invocation"] = accounting.as_dict()
    report_resources(report, started)
    atomic_json(output / "report.json", report)


def run(client, model, optimizer, generator, args, plan, train_decks, report, stats, accounting, started, output):
    def commit(snapshot):
        checkpoint = save(
            output, model, optimizer, generator, client.metadata, args, report["plan_sha256"],
            report["training_sources_sha256"], report["arm"], report["origin"], snapshot,
        )
        report.update({
            "checkpoint": checkpoint, "statistics": snapshot, "progress": snapshot["progress"],
            "previous_update_decisions": snapshot["previous_update_decisions"],
        })
        write_report(output, report, client, accounting, started)

    if stats["progress"]["decisions"] >= args.decisions:
        raise ValueError("The cumulative decision target must exceed the input checkpoint's progress")
    commit(stats)
    while stats["progress"]["decisions"] < args.decisions:
        pending = deepcopy(stats)
        stop, trajectories, decisions, tensor_bytes = gather_batch(
            client, model, generator, args, plan, train_decks, pending, accounting, started,
        )
        if stop:
            report["status"] = stop
            report["uncommitted_batch"] = {
                "completed_games": pending["progress"]["games"] - stats["progress"]["games"],
                "effective_decisions": decisions,
            }
            return False
        update = update_bc if args.stage == "bc" else update_ppo
        details = update(model, optimizer, trajectories, epochs=args.epochs)
        progress = pending["progress"]
        pending["previous_update_decisions"] = progress["decisions"]
        progress["decisions"] += decisions
        progress["updates"] += 1
        if args.stage == "bc" and (progress["updates"] - 1) % args.diagnostic_every == 0:
            sample_bc_fit(pending, model, trajectories)
        pending["last_update"] = {
            "metrics": details, "decisions": decisions, "batch_tensor_bytes": tensor_bytes,
            "games": progress["games"] - stats["progress"]["games"],
        }
        del trajectories
        commit(pending)
        stats = pending
        print(json.dumps({"event": "update", "stage": args.stage, **progress}), flush=True)
    report["status"] = "decision_budget_reached"
    report["completed_decision_budget"] = True
    report["decision_overshoot"] = stats["progress"]["decisions"] - args.decisions
    return True
