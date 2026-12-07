"""Qualify one broad-set planner on training decks before comparison and confirmation."""

from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys

from all_set_eval import report
from roster_results import records

ROOT = Path("results")
OUT = ROOT / "registered-trial"
SOURCE = Path(__file__).resolve().parent
PILOT_GAIN = 11 / 264


def read(path):
    return json.loads(path.read_text())


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n")
    tmp.replace(path)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def evaluate(
    label, split, seed, rounds, actor, critic, workers, comparison=None, probe=False
):
    path = OUT / label
    if (path / "run.json").is_file():
        return read(path / "run.json")
    if path.exists():
        import time

        path.rename(OUT / f"{label}-interrupted-{time.time_ns()}")
    args = [
        sys.executable,
        "-Bu",
        str(SOURCE / "all_set_eval.py"),
        "qualified/parent.pt",
        str(actor),
        "qualified/roster/curriculum.json",
        str(path),
        "--workers",
        str(workers),
        "--split",
        split,
        "--seed",
        str(seed),
        "--rounds",
        str(rounds),
        "--critic",
        "models/turn-value.pt",
        "--registered-search",
        "--registered-critic",
        str(critic),
        "--registered-lines",
        "focused",
    ]
    if comparison:
        args.extend(["--compare", str(comparison)])
    if probe:
        args.append("--include-probe")
    subprocess.run(args, check=True)
    return read(path / "run.json")


def run():
    OUT.mkdir(exist_ok=True)
    initial = read(ROOT / "summary.json")
    actor = ROOT / initial["checkpoint"]
    if initial["checkpoint"] == "guidance/24.pt":
        baseline = ROOT / "train-guidance"
    elif initial["checkpoint"] == "training/32.pt":
        baseline = ROOT / "train-ppo"
    else:
        raise ValueError("Unrecognized endpoint")
    q = read(ROOT / "broad-value/quality.json")
    critic = (
        ROOT / "broad-value/critic.pt"
        if q["after_brier"] < min(q["calibrated_before_brier"], q["before_brier"])
        else Path("models/turn-value.pt")
    )
    workers = read(ROOT / "calibration/selected.json")["workers"]
    # Branch workers need both an engine for actual games and a separate engine for imagined games.
    # Headroom comes from the same measured machine used to calibrate ordinary play.
    worker_limit = int(os.environ.get("KF_PLANNER_WORKERS", workers))
    workers = min(workers, max(1, worker_limit))
    config = {
        "schema": "kf-registered-trial-v2",
        "actor": digest(actor),
        "critic": digest(critic),
        "critic_path": str(critic),
        "minimum_train_gain": [11, 264],
        "workers": workers,
        "mode": "focused",
        "train_seed": 3916000000,
        "validation_seed": 4110000000,
        "confirmation_seed": 4120000000,
    }
    if (OUT / "plan.json").exists() and read(OUT / "plan.json") != config:
        raise ValueError("Changed planner trial")
    save(OUT / "plan.json", config)
    pilot = evaluate("pilot", "train", 3916000000, 3, actor, critic, workers, baseline)
    result = {
        "pilot": pilot,
        "selected_critic": str(critic),
        "validation": None,
        "comparison_to_incumbent": None,
        "confirmation": None,
    }
    if pilot["paired_difference"]["estimate"] + 1e-12 >= PILOT_GAIN:
        validation = evaluate(
            "candidate",
            "validation",
            4110000000,
            8,
            actor,
            critic,
            workers,
            ROOT / "candidate",
            True,
        )
        compared = report(
            records(OUT / "candidate"),
            records(Path("previous/target-baseline")),
            registered=True,
        )
        result.update(validation=validation, comparison_to_incumbent=compared)
        if compared["paired_difference"]["ci95"][0] > 0:
            result["confirmation"] = evaluate(
                "confirmation",
                "test",
                4120000000,
                8,
                actor,
                critic,
                workers,
                probe=True,
            )
    save(OUT / "finished.json", result)


if __name__ == "__main__":
    run()
