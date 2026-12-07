"""Choose actor count and GPU replay width on the actual host, then run an optional PPO pilot."""

import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[3]
CGROUP = Path("/sys/fs/cgroup")


def host_limits():
    affinity = len(os.sched_getaffinity(0))
    quotas, available = [], []
    meminfo = Path("/proc/meminfo").read_text().splitlines()
    available.append(int(next(s.split()[1] for s in meminfo if s.startswith("MemAvailable:"))) * 1024)
    # A container can expose either its own cgroup as root or a host hierarchy.
    memberships = Path("/proc/self/cgroup").read_text().splitlines()
    own = next((s[3:] for s in memberships if s.startswith("0::")), "/")
    leaf = CGROUP / own.lstrip("/")
    for path in (leaf, *leaf.parents):
        if path != CGROUP and CGROUP not in path.parents:
            continue
        cpu = path / "cpu.max"
        if cpu.is_file():
            limit, period = cpu.read_text().split()
            if limit != "max":
                quotas.append(int(limit) / int(period))
        memory, used = path / "memory.max", path / "memory.current"
        if memory.is_file() and used.is_file() and memory.read_text().strip() != "max":
            available.append(int(memory.read_text()) - int(used.read_text()))
    # Some rental images mount v1 controllers separately and expose the whole host in /proc.
    for entry in memberships:
        _, controllers, relative = entry.split(":", 2)
        for controller in ("cpu", "memory"):
            if controller not in controllers.split(","):
                continue
            root = CGROUP / controller
            if not root.is_dir():
                root = CGROUP / controllers
            leaf = root / relative.lstrip("/")
            for path in (leaf, *leaf.parents):
                if path != root and root not in path.parents:
                    continue
                if controller == "cpu":
                    quota, period = path / "cpu.cfs_quota_us", path / "cpu.cfs_period_us"
                    if quota.is_file() and period.is_file():
                        limit = int(quota.read_text())
                        if limit > 0:
                            quotas.append(limit / int(period.read_text()))
                else:
                    limit, used = path / "memory.limit_in_bytes", path / "memory.usage_in_bytes"
                    if limit.is_file() and used.is_file():
                        available.append(max(0, int(limit.read_text()) - int(used.read_text())))
    return {"affinity": affinity, "cpu_quota": min(quotas, default=None),
            "cores": min([affinity, *quotas]), "available_gib": min(available) / 2**30,
            "cpu_model": next((s.split(":", 1)[1].strip() for s in Path("/proc/cpuinfo").read_text().splitlines()
                               if s.startswith("model name")), None)}


def actor_counts(limits):
    cores = max(1, math.floor(limits["cores"]))
    # Leave space for the learner, the bounded rollout batch and OS page cache.
    ceiling = min(32, cores, max(1, int((limits["available_gib"] - 3) / 0.6)))
    if cores < 16:
        candidates = [max(1, round(cores * ratio)) for ratio in (0.5, 0.75, 1)]
    elif cores <= 24:
        candidates = [8 if cores < 20 else 12, 12 if cores < 20 else 16, 16, min(20, cores), cores]
    else:
        candidates = [16, 20, 24, cores]
    return sorted({min(ceiling, n) for n in candidates})


def projected_rate(rows, updates):
    decisions, seconds = 0, 0
    for row in rows:
        # One startup and cold first update, followed by the measured warm updates.
        decisions += row["first_decisions"] + (updates - 1) * (row["decisions"] - row["first_decisions"]) / 2
        seconds += row["outer_s"] - row["loop_s"] + row["first_s"]
        seconds += (updates - 1) * (row["loop_s"] - row["first_s"]) / 2
    return decisions / seconds


def compatible(profile, limits, runtime, counts):
    previous = profile["host"]
    pick = profile["selected"]
    return (previous["cores"] == limits["cores"] and previous["cpu_model"] == limits["cpu_model"]
            and runtime == profile["runtime"] and pick["workers"] in counts
            and pick["width"] in (16, 32, 64) and isinstance(pick["optimized"], bool))


def run(args):
    limits = host_limits()
    counts = actor_counts(limits)
    if args.describe:
        print(json.dumps(dict(host=limits, actor_candidates=counts), indent=2))
        return
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    reference_workers = min(16, max(counts))
    counts = sorted(set([*counts, reference_workers]))
    results = {}
    ready = json.loads((ROOT / "ready.json").read_text())
    runtime = {k: ready[k] for k in ("cuda_device", "cuda_build", "torch")}
    prior = json.loads(args.prior_profile.read_text()) if args.prior_profile else None
    reuse = prior is not None and compatible(prior, limits, runtime, counts)
    horizon = args.train_updates or args.project_updates

    def case(label, workers, width, optimized=True, pilot=False):
        destination = out / label
        command = [sys.executable, "-B", str(ROOT / "training/v3/cloud_benchmark.py"),
                   "--config", str(args.config.resolve()), "--node", str(args.node.resolve()),
                   "--worker", str(ROOT / "training/v3/batched_node/encoding_worker.mjs"),
                   "--workers", str(workers), "--games-per-batch", "32", "--learner-sequences", str(width),
                   "--epochs", "3", "--device", "cuda", "--dynamic-games", "--fast-cpu-actor",
                   "--compact-replay", "--overlap-shard-reads", "--output", str(destination),
                   "--updates", str(args.train_updates if pilot else 3), "--wall-seconds", str(args.wall_seconds)]
        if optimized:
            command += ["--preload-actors", "--buffered-shards"]
        if pilot:
            command += ["--save-pilot", "--validation-pairs", str(args.validation_pairs),
                        "--episode-seed", str(args.train_episode_seed)]
        start = time.perf_counter()
        print("Running", label, workers, width, flush=True)
        with (out / (label + ".log")).open("w") as log:
            subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=True)
        seconds = time.perf_counter() - start
        report = json.loads((destination / "report.json").read_text())
        if report["status"] != "complete" or any(row["natural_games"] != 32 or row["actual_epochs"] != 3
                                                for row in report["batches"]):
            raise RuntimeError(f"Incomplete pilot or calibration case {label}")
        row = dict(workers=workers, width=width, optimized=optimized, outer_s=seconds,
                   loop_s=report["loop_wall_s"], decisions=report["effective_decisions"],
                   first_s=report["batches"][0]["wall_s"], first_decisions=report["batches"][0]["effective_decisions"],
                   startup_s=report["actor_node_startup_s"], loop_dps=report["effective_decisions_per_loop_s"],
                   outer_dps=report["effective_decisions"] / seconds,
                   ppo_s=sum(w["wall_s"] for w in report["resource_usage"]["windows"] if w["phase"] == "ppo_update"))
        results[label] = row
        print(json.dumps(row), flush=True)
        return row

    reference = case("reference-a", reference_workers, 32, False)
    if reuse:
        pick = prior["selected"]
        challenger = case("confirm", pick["workers"], pick["width"], pick["optimized"])
        winner = max([reference, challenger], key=lambda r: projected_rate([r], horizon))
    else:
        for n in counts:
            case(f"actors-{n}", n, 32)
        best = max(counts, key=lambda n: projected_rate([results[f"actors-{n}"]], horizon))
        for width in (16, 64):
            case(f"width-{width}", best, width)
        selected = max([results[f"actors-{best}"], results["width-16"], results["width-64"]],
                       key=lambda r: projected_rate([r], horizon))
        challenger = case("confirm", best, selected["width"])
        second = case("reference-b", reference_workers, 32, False)
        score = projected_rate([selected, challenger], horizon)
        winner = challenger if score > projected_rate([reference, second], horizon) else second

    def hashes(label):
        report = json.loads((out / label / "report.json").read_text())
        return [(b["ordered_trajectories_sha256"], b["output_model_sha256"]) for b in report["batches"]]
    reference_hashes = hashes("reference-a")
    for label, row in results.items():
        if row["width"] == 32 and hashes(label) != reference_hashes:
            raise ValueError(f"Matched-width case {label} changed trajectories or model tensors")
    profile = dict(host=limits, runtime=runtime,
                   selected={k: winner[k] for k in ("workers", "width", "optimized")})
    (out / "profile.json").write_text(json.dumps(profile, indent=2))
    summary = dict(**profile, actor_candidates=counts, prior_matched=reuse, projected_updates=horizon, cases=results)
    def record():
        tmp = out / "calibration.tmp"
        tmp.write_text(json.dumps(summary, indent=2))
        tmp.replace(out / "calibration.json")
    record()
    if args.train_updates:
        case("training", winner["workers"], winner["width"], winner["optimized"], pilot=True)
        record()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--describe", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--node", type=Path, default=ROOT / "bin/node")
    parser.add_argument("--prior-profile", type=Path,
                        help="Recheck a matching prior GPU, Torch, CPU model and quota against the reference")
    parser.add_argument("--project-updates", type=int, default=64,
                        help="Amortization horizon when calibrating without training")
    parser.add_argument("--train-updates", type=int, default=0)
    parser.add_argument("--train-episode-seed", type=int, default=3860100000)
    parser.add_argument("--validation-pairs", type=int, default=24)
    parser.add_argument("--wall-seconds", type=int, default=1800)
    args = parser.parse_args()
    if not args.describe and not args.output:
        parser.error("Provide --output for calibration")
    if args.project_updates < 1:
        parser.error("Projection horizon must be positive")
    if min(args.train_updates, args.validation_pairs) < 0:
        parser.error("Budgets must be nonnegative")
    run(args)


if __name__ == "__main__":
    main()
