"""Run one bounded v3 teacher-BC or self-play PPO stage."""

import argparse
import json
import math
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT.parent / "python"), str(ROOT.parent)]

from train import atomic_json, configure_torch, file_hash, read_plan, report_resources
import torch

from comparison.matrix import validate_pool
from kf_learning.protocol import RefereeClient
from scaled.learner.checkpoint import FROZEN_SOURCES
from scaled.learner.statistics import InvocationAccounting, initial_statistics
from v3.learner.checkpoint import bind_objective, network, sources_hash, start_from
from v3.learner.rewards import KEY_AMBER, TERMINAL, reward_spec
from v3.learner.stage import run_stage


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("config", "output", "checkpoint"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--stage", choices=("bc", "ppo"), required=True)
    parser.add_argument("--reward-profile", choices=(TERMINAL, KEY_AMBER), default=TERMINAL)
    parser.add_argument("--potential-weight", type=float, help="Default 0.10 for key-amber-potential")
    parser.add_argument("--plan", default=str(ROOT / "pilot-manifest.json"))
    parser.add_argument("--worker", default=str(ROOT / "node/worker.mjs"))
    parser.add_argument("--node", default="node")
    parser.add_argument("--device", choices=("cpu",), default="cpu")
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--episode-seed-start", "--episode-seed-base", type=int, required=True)
    parser.add_argument("--decisions", type=int, required=True, help="Cumulative target, rounded up to a full batch")
    parser.add_argument("--batch-decisions", type=int, default=1024)
    parser.add_argument("--epochs", type=int)
    parser.add_argument("--learning-rate", type=float, default=3e-4)
    parser.add_argument("--max-games", type=int, default=32768)
    parser.add_argument("--max-commands", type=int, default=1200)
    parser.add_argument("--max-turns", type=int, default=180)
    parser.add_argument("--command-budget", type=int, required=True)
    parser.add_argument("--wall-seconds", type=float, required=True)
    parser.add_argument("--buffer-mib", type=int, default=256)
    parser.add_argument("--request-timeout", type=float, default=90)
    parser.add_argument("--failure-check-games", type=int, default=8)
    parser.add_argument("--max-failure-rate", type=float, default=0.25)
    parser.add_argument("--diagnostic-every", type=int, default=8)
    parser.add_argument("--no-fast-forward", action="store_true")
    args = parser.parse_args(argv)
    if args.epochs is None:
        args.epochs = 4 if args.stage == "bc" else 3
    for key in ("threads", "decisions", "batch_decisions", "epochs", "learning_rate", "max_games", "max_commands",
                "max_turns", "command_budget", "wall_seconds", "buffer_mib", "request_timeout",
                "failure_check_games", "diagnostic_every"):
        value = getattr(args, key)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"{key} must be finite and positive")
    if not 0 <= args.max_failure_rate < 1 or not 0 <= args.seed < 2**63 - 100000:
        parser.error("Invalid maximum failure rate or initialization seed")
    if args.episode_seed_start < 0 or args.episode_seed_start + args.max_games > 2**32:
        parser.error("Episode seeds must fit uint32 without wraparound")
    try:
        reward_spec(args.stage, args.reward_profile, args.potential_weight)
    except ValueError as error:
        parser.error(str(error))
    return args


def main():
    args = arguments()
    source_hash = sources_hash()
    bind_objective(args, source_hash)
    started = time.monotonic()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Use a fresh invocation directory and an explicit checkpoint")
    accounting = InvocationAccounting(output)
    report = {
        "schema": "kf-v3-stage-report-v1", "status": "starting", "stage": args.stage,
        "configuration": vars(args), "completed_decision_budget": False,
        "objective": args.objective, "objective_sources_sha256": args.objective_sources_sha256,
        "training_sources_sha256": source_hash, "frozen_training_sources_sha256": FROZEN_SOURCES,
    }
    atomic_json(output / "report.json", report)
    client = None
    try:
        plan, splits = read_plan(Path(args.plan))
        config = json.loads(Path(args.config).read_text())
        pool_path = Path(config["pool_path"])
        if not pool_path.is_absolute():
            raise ValueError("Worker configuration requires an absolute pool_path")
        validate_pool(plan, json.loads(pool_path.read_text()))
        plan_hash = file_hash(args.plan)
        report.update(plan_sha256=plan_hash, loaded_checkpoint={
            "path": str(Path(args.checkpoint).resolve()), "sha256": file_hash(args.checkpoint),
        })
        configure_torch(args.seed, args.threads, args.device)
        generator = torch.Generator().manual_seed(args.seed + 100000)
        with RefereeClient(args.node, args.worker, args.config, str(output / "worker.log"), args.request_timeout) as client:
            if client.metadata["pool_hash"] != file_hash(pool_path):
                raise ValueError("Referee pool differs from the validated deck pool")
            model = network(client.metadata).to(args.device)
            optimizer = torch.optim.Adam(model.parameters(), lr=args.learning_rate)
            arm, origin, stats = start_from(args.checkpoint, model, optimizer, generator, client.metadata,
                                            plan_hash, source_hash, args, report["loaded_checkpoint"]["sha256"])
            report.update(status="running", arm=arm, origin=origin, environment=client.metadata,
                          device=args.device, torch_version=str(torch.__version__), threads=args.threads,
                          parameters=sum(p.numel() for p in model.parameters()))
            success = run_stage(client, model, optimizer, generator, args, plan, splits["train"], report,
                                stats or initial_statistics(), accounting, started, output)
    except BaseException as error:
        report.update(status="exception", exception={"type": type(error).__name__, "message": str(error)})
        raise
    finally:
        if client is not None:
            report["transport"] = client.counters()
        report.update(invocation=accounting.as_dict(), invocation_commands=accounting.commands)
        report_resources(report, started)
        atomic_json(output / "report.json", report)
    print(json.dumps({"status": report["status"], "checkpoint": report["checkpoint"], "progress": report["progress"]}),
          flush=True)
    return 0 if success else 2


if __name__ == "__main__":
    sys.exit(main())
