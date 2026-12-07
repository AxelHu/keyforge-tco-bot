"""Run a public Mica checkpoint with the reference simulator or a local bot socket."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import zipfile

ROOT = Path(__file__).resolve().parent
RELEASE = json.loads((ROOT / "release.json").read_text())

def asset(directory, name):
    path = (directory / name).resolve()
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != RELEASE["files"][name]:
            raise ValueError(f"Release file checksum mismatch: {path}")
    return path

def train(args, parent, actor, env):
    destination = args.out.resolve()
    offline = args.command == "replay-update"
    example = RELEASE["example"]
    if offline and args.model != example["model"]:
        raise ValueError(f"The example was collected with {example['model']}")
    bus = destination / "bus"
    curriculum = ROOT / ".local/curriculum/curriculum.json"
    if offline:
        archive = asset(args.assets, example["asset"])
        destination.mkdir(parents=True, exist_ok=False)
        ready = bus / example["ready_directory"]
        ready.mkdir(parents=True)
        curriculum = destination / "curriculum.json"
        with zipfile.ZipFile(archive) as batch:
            curriculum.write_bytes(batch.read("curriculum.json"))
            for game in range(example["games"]):
                name = f"{game}.npz"
                (ready / name).write_bytes(batch.read(name))
    else:
        if not curriculum.is_file():
            raise SystemExit("Fresh self-play needs a compatible referee. See mica/README.md.")
        destination.mkdir(parents=True, exist_ok=True)
    common = [sys.executable, "-Bu", str(ROOT / "scripts/async_key_ppo.py"),
              str(parent), str(actor), str(curriculum)]
    flags = ["--bus", str(bus), "--full-network", "--continue-optimizer", "--self-play",
             "--elastic-shards", "--shards", "1", "--games", str(args.games),
             "--rounds", str(args.rounds), "--workers", str(args.workers), "--seed", str(args.seed),
             "--lr", "0.00003", "--target-kl", "0.01", "--learner-threads", str(args.threads),
             "--replay-seats", "2"]
    children = []
    try:
        roles = [("learner", ["--learner-device", args.device])]
        if not offline:
            roles.append(("actor", ["--shard", "0"]))
        for role, tail in roles:
            children.append(subprocess.Popen(common + [str(destination / role)] + flags + tail,
                                             env=env, start_new_session=True))
            if role == "learner":
                deadline = time.monotonic() + 90
                while not (bus / "published.json").is_file():
                    if children[0].poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError("Learner did not publish its starting policy")
                    time.sleep(0.2)
        while any(p.poll() is None for p in children):
            for p in children:
                if p.returncode not in (None, 0):
                    raise SystemExit(f"Training process exited with status {p.returncode}")
            time.sleep(0.4)
        if any(p.returncode for p in children):
            raise SystemExit("Training did not finish")
        print("Completed checkpoint:", destination / "learner" / f"{args.rounds}.pt")
    finally:
        for p in children:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for p in children:
            p.wait()

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, default=ROOT / ".local/assets")
    parser.add_argument("--model", choices=RELEASE["models"], default="main-50789")
    sub = parser.add_subparsers(dest="command", required=True)
    fit = sub.add_parser("train")
    fit.add_argument("--out", type=Path, required=True)
    fit.add_argument("--rounds", type=int, default=1)
    fit.add_argument("--games", type=int, default=4)
    fit.add_argument("--workers", type=int, default=1)
    fit.add_argument("--threads", type=int, default=1)
    fit.add_argument("--seed", type=int, default=5078900)
    fit.add_argument("--device", choices=["cpu","cuda"], default="cpu")
    evaluate = sub.add_parser("evaluate")
    evaluate.add_argument("--out", type=Path, required=True)
    evaluate.add_argument("--workers", type=int, default=2)
    evaluate.add_argument("--rounds", type=int, default=1)
    replay = sub.add_parser("replay-update", help="Fit one PPO update on four recorded self-play games")
    replay.add_argument("--out", type=Path, required=True, help="New directory for this update")
    replay.add_argument("--threads", type=int, default=1)
    replay.add_argument("--device", choices=["cpu","cuda"], default="cpu")
    replay.set_defaults(games=RELEASE["example"]["games"], seed=RELEASE["example"]["seed"],
                        rounds=1, workers=1)
    serve = sub.add_parser("serve")
    serve.add_argument("--socket", type=Path, required=True)
    args = parser.parse_args()
    model = RELEASE["models"][args.model]
    p, a = (asset(args.assets, model[key]) for key in ("parent","actor"))
    env = dict(os.environ, KF_PREPARED=str(ROOT / "prepared"), MICA_PYTHON=sys.executable,
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    if args.command == "serve":
        argv = ["node", str(ROOT / "adapter/keyteki-checkpoint-server.mjs"), str(ROOT),
                str(p), str(a), RELEASE["files"][model["actor"]], str(args.socket.resolve())]
        os.execvpe("node", argv, env)
    elif args.command == "evaluate":
        argv = [sys.executable, str(ROOT/"scripts/all_set_eval.py"), str(p), str(a),
                str(ROOT/".local/curriculum/curriculum.json"), str(args.out.resolve()),
                "--workers",str(args.workers),"--rounds",str(args.rounds),"--seed","1986200000",
                "--actor-only","--packed-observations","--split","test"]
        os.execve(sys.executable, argv, env)
    else:
        train(args, p, a, env)

if __name__ == "__main__":
    main()
