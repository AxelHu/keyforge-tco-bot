"""Run a bounded BC, synchronous self-play PPO, or paired evaluation stage."""

import argparse
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import random
import resource
import sys
import time

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")

import torch

from kf_learning.model import ModelConfig, PolicyNetwork
from kf_learning.optim import update_bc, update_ppo
from kf_learning.protocol import RefereeClient
from kf_learning.rollout import collect_episode


TRAINING_ROOT = Path(__file__).resolve().parents[1]
COMPATIBILITY_FIELDS = (
    "encoder_version", "encoder_hash", "schema_hash", "pool_hash", "card_vocab_size",
    "global_dim", "card_dim", "action_dim",
    "fingerprint_schema",
    "source_id",
)
RESUME_SETTINGS = (
    "seed", "batch_decisions", "epochs", "learning_rate", "max_commands", "max_turns",
    "no_fast_forward", "buffer_mib", "request_timeout", "failure_check_games", "max_failure_rate",
)


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sources_hash():
    """Bind executable inputs without including run reports, tests or prose."""
    entries = []
    paths = [Path(__file__).resolve()]
    paths.extend((TRAINING_ROOT / "python" / "kf_learning").glob("*.py"))
    paths.extend((TRAINING_ROOT / "node").glob("*.mjs"))
    paths.extend((TRAINING_ROOT / "node").glob("package*.json"))
    paths.extend((TRAINING_ROOT / "protocol").glob("*.proto"))
    paths.extend((TRAINING_ROOT / "protocol").glob("*.desc"))
    for path in sorted(paths):
        entries.append([str(path.relative_to(TRAINING_ROOT)), file_hash(path)])
    return hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode()).hexdigest()


def read_plan(path):
    plan = json.loads(path.read_text())
    if plan.get("schema") != "kf-learning-pilot-plan-v1":
        raise ValueError("Unsupported pilot manifest")
    splits = {
        name: [row["localIndex"] for row in plan["deckSplits"][name]]
        for name in ("train", "validation", "test")
    }
    all_indices = [index for split in splits.values() for index in split]
    if len(all_indices) != len(set(all_indices)) or any(len(split) < 2 for split in splits.values()):
        raise ValueError("Train, validation and test deck splits must be disjoint and nonempty")
    if any(not isinstance(index, int) or index < 0 for index in all_indices):
        raise ValueError("Invalid public pool deck index")
    return plan, splits


def choose_device(requested):
    if requested == "auto":
        requested = "cuda" if torch.cuda.is_available() else "cpu"
    if requested == "cuda" and not torch.cuda.is_available():
        raise ValueError("CUDA was requested but is unavailable")
    if requested == "mps" and not torch.backends.mps.is_available():
        raise ValueError("MPS was requested but is unavailable")
    return requested


def configure_torch(seed, threads, device):
    torch.set_num_threads(threads)
    torch.manual_seed(seed)
    if device == "cuda":
        torch.backends.cudnn.benchmark = False
        torch.backends.cudnn.deterministic = True
    torch.use_deterministic_algorithms(True)


def save_checkpoint(output, model, optimizer, generator, metadata, stage, progress, plan_hash, source_hash, args):
    payload = {
        "schema": "kf-learning-checkpoint-v1",
        "stage": stage,
        "model_config": asdict(model.config),
        "model": {name: tensor.detach().cpu() for name, tensor in model.state_dict().items()},
        "optimizer": optimizer.state_dict() if optimizer is not None else None,
        "policy_rng_state": generator.get_state(),
        "torch_rng_state": torch.get_rng_state(),
        "environment": metadata,
        "progress": dict(progress),
        "plan_sha256": plan_hash,
        "training_sources_sha256": source_hash,
        "configuration": vars(args),
        "torch_version": str(torch.__version__),
        "device": str(model.device),
    }
    current = output / "current.pt"
    previous = output / "previous-1.pt"
    older = output / "previous-2.pt"
    temporary = output / "checkpoint.tmp"
    torch.save(payload, temporary)
    if previous.exists():
        previous.replace(older)
    if current.exists():
        current.replace(previous)
    temporary.replace(current)
    return {"path": str(current), "sha256": file_hash(current)}


def load_checkpoint(path, model, optimizer, generator, metadata, stage, plan_hash, source_hash, args):
    checkpoint = torch.load(path, map_location="cpu", weights_only=True)
    if checkpoint.get("schema") != "kf-learning-checkpoint-v1":
        raise ValueError("Unsupported checkpoint")
    if checkpoint["model_config"] != asdict(model.config):
        raise ValueError("Checkpoint network architecture differs")
    for name in COMPATIBILITY_FIELDS:
        if checkpoint["environment"][name] != metadata[name]:
            raise ValueError(f"Checkpoint/environment mismatch: {name}")
    if checkpoint["plan_sha256"] != plan_hash:
        raise ValueError("Checkpoint deck/seed plan differs")
    if checkpoint["training_sources_sha256"] != source_hash:
        raise ValueError("Checkpoint executable sources differ; this CLI requires the frozen training implementation")
    model.load_state_dict(checkpoint["model"])
    if checkpoint["stage"] == stage:
        identity = {
            "torch_version": str(torch.__version__),
            "device": str(model.device),
        }
        for name, expected in identity.items():
            if checkpoint[name] != expected:
                raise ValueError(f"Exact same-stage resume requires matching {name}")
        if checkpoint["configuration"]["threads"] != torch.get_num_threads():
            raise ValueError("Exact same-stage resume requires the original thread count")
        if checkpoint["environment"]["runtime_id"] != metadata["runtime_id"]:
            raise ValueError("Exact same-stage resume requires the original referee runtime identity")
        for name in RESUME_SETTINGS:
            if checkpoint["configuration"][name] != getattr(args, name):
                raise ValueError(f"Exact same-stage resume requires matching {name}")
        if optimizer is not None and checkpoint["optimizer"] is not None:
            optimizer.load_state_dict(checkpoint["optimizer"])
        generator.set_state(checkpoint["policy_rng_state"])
        torch.set_rng_state(checkpoint["torch_rng_state"])
        return dict(checkpoint["progress"])
    return {"games": 0, "accepted_games": 0, "decisions": 0, "commands": 0, "updates": 0}


def job_spec(plan, deck_indices, seed, first_player, args):
    initialization_seed = args.seed if args.seed is not None else plan["seeds"]["modelInitialization"]
    return {
        "deck_indices": deck_indices,
        "seed": seed & 0xffffffff,
        "first_player": first_player,
        "max_commands": args.max_commands or plan["budget"]["maxCommandsPerGame"],
        "max_turns": args.max_turns or plan["budget"]["maxTurnsPerGame"],
        "policy_seed": (seed * 104729 + initialization_seed) & 0x7fffffffffffffff,
    }


def stage_report(args, plan_hash, source_hash, metadata, model):
    return {
        "schema": "kf-learning-stage-report-v1",
        "stage": args.stage,
        "status": "running",
        "plan_sha256": plan_hash,
        "training_sources_sha256": source_hash,
        "environment": metadata,
        "device": str(model.device),
        "torch_version": str(torch.__version__),
        "threads": torch.get_num_threads(),
        "parameters": sum(parameter.numel() for parameter in model.parameters()),
        "configuration": vars(args),
        "episodes": [],
        "updates": [],
        "limitations": [
            "Small functional pilot, not evidence of statistical superiority or convergence.",
            "Only complete decisive natural episodes enter updates; all rejected caps/errors remain in this report.",
            "Gamma=1 and GAE time units are the player's selectable decisions, not referee commands.",
            "Histories are player-visible command-boundary observations, not hidden internal resolution traces.",
            "Full typed rollouts are transient; retained training checkpoints are bounded, so this is not a permanent audit of every past optimizer step.",
            "Command and wall budgets apply to this invocation; game and decision ceilings are cumulative within a resumed stage. Campaigns must pass their remaining shared budget.",
            "Resume starts at the last checkpoint after an optimizer update. Uncommitted collection is replayed; the newer report is not a resume cursor.",
        ],
    }


def report_resources(report, started):
    report["wall_seconds"] = time.monotonic() - started
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report["python_peak_rss_bytes"] = peak if sys.platform == "darwin" else peak * 1024


def train_stage(client, model, optimizer, generator, plan, splits, args, output, report, progress, started):
    decisions_target = args.decisions or plan["budget"][
        "teacherEffectiveDecisions" if args.stage == "bc" else "ppoEffectiveDecisions"
    ]
    maximum_games = args.max_games or plan["budget"]["maxGamesPerTrainingPhase"]
    wall_limit = args.wall_seconds or plan["budget"]["maxWallSeconds"]
    command_limit = args.command_budget or plan["budget"]["maxTotalCommands"]
    seed_start = plan["seeds"]["teacherStart" if args.stage == "bc" else "selfPlayStart"]
    invocation_commands_start = progress["commands"]
    mode = "teacher" if args.stage == "bc" else "selfplay"
    memory_limit = args.buffer_mib * 1024 * 1024
    stop = "decision_budget_reached"
    while progress["decisions"] < decisions_target:
        trajectories = []
        batch_decisions = 0
        batch_bytes = 0
        batch_games = 0
        while batch_decisions < min(args.batch_decisions, decisions_target - progress["decisions"]):
            if progress["games"] >= maximum_games:
                stop = "game_budget_reached"
                break
            if time.monotonic() - started >= wall_limit:
                stop = "wall_budget_reached"
                break
            used_commands = progress["commands"] - invocation_commands_start
            if used_commands + args.max_commands > command_limit:
                stop = "command_budget_reached"
                break
            if trajectories and batch_bytes > memory_limit // 2:
                break
            index = progress["games"]
            decks = random.Random(seed_start + index).sample(splits["train"], 2)
            spec = job_spec(plan, decks, seed_start + index, index % 2, args)
            generator.manual_seed(spec["policy_seed"])
            report["active_episode"] = spec
            episode = collect_episode(
                client, model, spec, mode, generator, fast_forward=not args.no_fast_forward,
                max_tensor_bytes=memory_limit - batch_bytes,
            )
            progress["games"] += 1
            report.pop("active_episode", None)
            progress["commands"] += episode.commands
            report["episodes"].append(episode.summary())
            if episode.usable:
                progress["accepted_games"] += 1
                usable = [trajectory for trajectory in episode.trajectories if trajectory.decisions]
                trajectories.extend(usable)
                batch_decisions += sum(len(trajectory.decisions) for trajectory in usable)
                batch_bytes += sum(trajectory.nbytes for trajectory in usable)
                batch_games += 1
            else:
                # A malformed/error trajectory or a cap is not a zero-reward game.
                del episode
            rejected = progress["games"] - progress["accepted_games"]
            if progress["games"] >= args.failure_check_games and rejected / progress["games"] > args.max_failure_rate:
                stop = "excessive_caps_or_errors"
                trajectories = []
                batch_decisions = 0
            report["progress"] = dict(progress)
            report["transport"] = client.counters()
            report_resources(report, started)
            atomic_json(output / "report.json", report)
            print(json.dumps({"stage": args.stage, "event": "game", "games": progress["games"],
                              "accepted": progress["accepted_games"], "batch_decisions": batch_decisions,
                              "trained_decisions": progress["decisions"], "commands": progress["commands"],
                              "stop": stop}), flush=True)
            if stop != "decision_budget_reached":
                break
        if trajectories:
            if args.stage == "bc":
                update = update_bc(model, optimizer, trajectories, epochs=args.epochs or 4)
            else:
                update = update_ppo(model, optimizer, trajectories, epochs=args.epochs or 3)
            progress["decisions"] += batch_decisions
            progress["updates"] += 1
            update["batch_tensor_bytes"] = batch_bytes
            update["batch_games"] = batch_games
            report["updates"].append(update)
            report["checkpoint"] = save_checkpoint(
                output, model, optimizer, generator, client.metadata, args.stage, progress,
                report["plan_sha256"], report["training_sources_sha256"], args,
            )
            report["progress"] = dict(progress)
            report_resources(report, started)
            atomic_json(output / "report.json", report)
            print(json.dumps({"stage": args.stage, "event": "update", "decisions": progress["decisions"],
                              "update": progress["updates"], "checkpoint": report["checkpoint"]}), flush=True)
        if stop != "decision_budget_reached" or not trajectories:
            break
    report["status"] = stop
    report["completed_decision_budget"] = progress["decisions"] >= decisions_target
    report["progress"] = dict(progress)
    report["invocation_commands"] = progress["commands"] - invocation_commands_start
    return report["completed_decision_budget"]


def evaluation_specs(plan, splits, args):
    split = args.eval_split
    indices = splits[split]
    seed_start = plan["seeds"]["evaluationStart" if split == "test" else "validationStart"]
    units = args.eval_units or plan["evaluation"]["unitsPerCheckpoint"]
    opponents = plan["evaluation"]["fixedOpponents"]
    for unit in range(units):
        first = indices[(unit * 2) % len(indices)]
        second = indices[(unit * 2 + 1) % len(indices)]
        opponent = opponents[unit % len(opponents)]
        for swapped in (False, True):
            decks = [second, first] if swapped else [first, second]
            for first_player in (0, 1):
                yield unit, opponent, job_spec(plan, decks, seed_start + unit, first_player, args)


def evaluate(model, generator, plan, splits, args, output, report, metadata, started):
    base_config = json.loads(Path(args.config).read_text())
    current_opponent = None
    client = None
    command_total = 0
    transport = {"requests": 0, "sent_bytes": 0, "received_bytes": 0}
    command_limit = args.command_budget or plan["budget"]["maxTotalCommands"]
    game_limit = args.max_games or (args.eval_units or plan["evaluation"]["unitsPerCheckpoint"]) * 4
    try:
        for unit, opponent, spec in evaluation_specs(plan, splits, args):
            if time.monotonic() - started > (args.wall_seconds or plan["budget"]["maxWallSeconds"]):
                report["status"] = "wall_budget_reached"
                break
            if len(report["episodes"]) >= game_limit:
                report["status"] = "game_budget_reached"
                break
            if command_total + spec["max_commands"] > command_limit:
                report["status"] = "command_budget_reached"
                break
            if opponent != current_opponent:
                if client is not None:
                    client.close()
                    for name, value in client.counters().items():
                        transport[name] += value
                worker_config = {**base_config, "teacher_policy": opponent}
                config_path = output / "evaluation-worker-config.json"
                atomic_json(config_path, worker_config)
                log_path = output / f"worker-{unit}.log"
                client = RefereeClient(args.node, args.worker, str(config_path), str(log_path), args.request_timeout)
                for name in COMPATIBILITY_FIELDS:
                    if client.metadata[name] != metadata[name]:
                        raise ValueError(f"Evaluation feature/runtime mismatch: {name}")
                current_opponent = opponent
            generator.manual_seed(spec["policy_seed"])
            report["active_episode"] = {**spec, "opponent": opponent, "unit": unit}
            episode = collect_episode(
                client, model, spec, "evaluate", generator, fast_forward=not args.no_fast_forward,
                greedy=True, max_tensor_bytes=args.buffer_mib * 1024 * 1024,
            )
            report.pop("active_episode", None)
            command_total += episode.commands
            row = {**episode.summary(), "unit": unit, "opponent": opponent, "model_seat": 0}
            report["episodes"].append(row)
            report_resources(report, started)
            atomic_json(output / "report.json", report)
            print(json.dumps({"stage": "evaluate", "unit": unit, "opponent": opponent,
                              "winner": episode.winner, "terminated": episode.terminated,
                              "truncated": episode.truncated, "commands": episode.commands}), flush=True)
        else:
            report["status"] = "complete"
    finally:
        if client is not None:
            client.close()
            for name, value in client.counters().items():
                transport[name] += value
    report["transport"] = transport
    rows = report["episodes"]
    clean = [row for row in rows if row["terminated"] and not row["truncated"] and not row["error"] and row["winner"] in (0, 1)]
    report["evaluation"] = {
        "requested_games": (args.eval_units or plan["evaluation"]["unitsPerCheckpoint"]) * 4,
        "completed_games": len(rows),
        "commands": command_total,
        "learner_decisions": sum(row["learner_decisions"] for row in rows),
        "natural_games": len(clean),
        "capped_games": sum(row["truncated"] for row in rows),
        "error_games": sum(bool(row["error"]) for row in rows),
        "model_wins": sum(row["winner"] == 0 for row in clean),
        "teacher_wins": sum(row["winner"] == 1 for row in clean),
        "natural_subset_win_rate": sum(row["winner"] == 0 for row in clean) / len(clean) if clean else None,
        "denominator_qualification": "The natural-game fraction is reported alongside all caps/errors; it is not an all-attempt win rate or superiority estimate.",
    }
    return report["status"] == "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("bc", "ppo", "evaluate"), required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--plan", default=str(TRAINING_ROOT / "pilot-manifest.json"))
    parser.add_argument("--output", required=True)
    parser.add_argument("--node", default="node")
    parser.add_argument("--worker", default=str(TRAINING_ROOT / "node" / "worker.mjs"))
    parser.add_argument("--device", choices=("auto", "cpu", "cuda", "mps"), default="cpu")
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--checkpoint")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--decisions", type=int)
    parser.add_argument("--batch-decisions", type=int, default=1024)
    parser.add_argument("--epochs", type=int)
    parser.add_argument("--learning-rate", type=float, default=3e-4)
    parser.add_argument("--max-games", type=int)
    parser.add_argument("--max-commands", type=int)
    parser.add_argument("--max-turns", type=int)
    parser.add_argument("--command-budget", type=int)
    parser.add_argument("--wall-seconds", type=float)
    parser.add_argument("--buffer-mib", type=int, default=256)
    parser.add_argument("--request-timeout", type=float, default=90)
    parser.add_argument("--failure-check-games", type=int, default=8)
    parser.add_argument("--max-failure-rate", type=float, default=0.25)
    parser.add_argument("--eval-split", choices=("validation", "test"), default="test")
    parser.add_argument("--eval-units", type=int)
    parser.add_argument("--no-fast-forward", action="store_true")
    args = parser.parse_args()
    positive_options = (
        "threads", "batch_decisions", "buffer_mib", "request_timeout", "failure_check_games",
        "decisions", "epochs", "learning_rate", "max_games", "max_commands", "max_turns",
        "command_budget", "wall_seconds", "eval_units",
    )
    for name in positive_options:
        value = getattr(args, name)
        if value is not None and (not math.isfinite(value) or value <= 0):
            parser.error(f"{name} must be positive")
    if not 0 <= args.max_failure_rate < 1:
        parser.error("max-failure-rate must be in [0,1)")
    if args.seed is not None and not 0 <= args.seed < 2**63 - 100000:
        parser.error("seed must be a nonnegative 63-bit integer")
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    if (output / "report.json").exists():
        parser.error("Use a new output directory for each invocation; load a checkpoint explicitly to resume")
    plan_path = Path(args.plan).resolve()
    plan, splits = read_plan(plan_path)
    plan_hash = file_hash(plan_path)
    source_hash = sources_hash()
    device = choose_device(args.device)
    seed = args.seed if args.seed is not None else plan["seeds"]["modelInitialization"]
    args.seed = seed
    args.epochs = args.epochs or (4 if args.stage == "bc" else 3)
    args.max_commands = args.max_commands or plan["budget"]["maxCommandsPerGame"]
    args.max_turns = args.max_turns or plan["budget"]["maxTurnsPerGame"]
    configure_torch(seed, args.threads, device)
    generator = torch.Generator().manual_seed(seed + 100000)
    started = time.monotonic()
    report = None
    with RefereeClient(args.node, args.worker, args.config, str(output / "worker.log"), args.request_timeout) as client:
        config = ModelConfig(**{name: client.metadata[name] for name in (
            "card_vocab_size", "global_dim", "card_dim", "action_dim"
        )})
        model = PolicyNetwork(config).to(device)
        optimizer = torch.optim.Adam(model.parameters(), lr=args.learning_rate) if args.stage != "evaluate" else None
        progress = {"games": 0, "accepted_games": 0, "decisions": 0, "commands": 0, "updates": 0}
        if args.checkpoint:
            progress = load_checkpoint(args.checkpoint, model, optimizer, generator, client.metadata, args.stage, plan_hash, source_hash, args)
        report = stage_report(args, plan_hash, source_hash, client.metadata, model)
        if args.checkpoint:
            report["loaded_checkpoint"] = {"path": str(Path(args.checkpoint).resolve()), "sha256": file_hash(args.checkpoint)}
        if args.stage == "evaluate" and args.checkpoint:
            report["checkpoint"] = dict(report["loaded_checkpoint"])
        else:
            report["checkpoint"] = save_checkpoint(
                output, model, optimizer, generator, client.metadata, args.stage, progress,
                plan_hash, source_hash, args,
            )
        atomic_json(output / "report.json", report)
        try:
            if args.stage == "evaluate":
                metadata = client.metadata
                client.close()
                success = evaluate(model, generator, plan, splits, args, output, report, metadata, started)
            else:
                success = train_stage(client, model, optimizer, generator, plan, splits, args, output, report, progress, started)
                report["transport"] = client.counters()
        except BaseException as error:
            report["status"] = "exception"
            report["exception"] = {"type": type(error).__name__, "message": str(error)}
            if "active_episode" in report:
                report["failed_in_flight_attempt"] = {
                    "spec": report.pop("active_episode"),
                    "error": report["exception"],
                    "outcome": "unknown; excluded from learning and win counts",
                }
            raise
        finally:
            report_resources(report, started)
            atomic_json(output / "report.json", report)
    print(json.dumps({"stage": args.stage, "status": report["status"], "report": str(output / "report.json"),
                      "checkpoint": report["checkpoint"]}), flush=True)
    return 0 if success else 2


if __name__ == "__main__":
    sys.exit(main())
