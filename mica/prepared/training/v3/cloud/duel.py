"""Compare one cloud pilot with its verified initialization on paired validation games."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing as mp
from multiprocessing.util import Finalize
import os
from pathlib import Path
import sys

for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[key] = "1"
ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "training/python"), str(ROOT / "training")]
import torch
from comparison.identity import model_tensor_hash
from kf_learning.protocol import RefereeClient
from kf_learning.rollout import collect_episode
from train import atomic_json, configure_torch, file_hash, job_spec, read_plan
from v3.cpu_actor import CPUActor
from v3.learner.checkpoint import network, sources_hash


class DuelPolicy:
    def __init__(self, players):
        self.players = players
        self.next_seat = iter((0, 1))

    def initial_memory(self):
        seat = next(self.next_seat)
        return seat, self.players[seat].initial_memory()

    def encode_frames(self, frames, state):
        seat, memory = state
        encoded, memory = self.players[seat].encode_frames(frames, memory)
        return encoded, (seat, memory)

    def choose(self, state, candidates, generator, greedy=False):
        seat, memory = state
        return self.players[seat].choose(memory, candidates, generator, greedy)


def prepare(args):
    global client, players, episode_bytes
    ck = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    contract = ck["contract"]
    configure_torch(contract["seed"], 1, "cpu")
    torch.set_num_interop_threads(1)
    client = RefereeClient(str(args.node), ROOT / "training/v3/batched_node/encoding_worker.mjs",
                           args.config, args.output / f"referee-{os.getpid()}.log", timeout=30)
    Finalize(client, client.close, exitpriority=10)
    if client.metadata != contract["environment"] or sources_hash() != contract["training_sources_sha256"]:
        raise ValueError("Duel environment differs from training")
    start = network(client.metadata).eval()
    trained = network(client.metadata).eval()
    trained.load_state_dict(ck["model"])
    if (model_tensor_hash(start.state_dict()) != ck["initial_model_sha256"]
            or model_tensor_hash(trained.state_dict()) != ck["model_sha256"]):
        raise ValueError("Duel policies differ from the bound initialization or checkpoint")
    players = (CPUActor(trained), CPUActor(start))
    episode_bytes = 48 * 2**20


def play(job):
    pair, seat, spec = job
    policies = players if seat == 0 else tuple(reversed(players))
    generator = torch.Generator().manual_seed(spec["policy_seed"])
    with torch.inference_mode():
        game = collect_episode(client, DuelPolicy(policies), spec, "selfplay", generator, max_tensor_bytes=episode_bytes)
    return dict(pair=pair, trained_seat=seat, **game.summary())


def main():
    from itertools import combinations
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--config", default=ROOT / "config.json", type=Path)
    parser.add_argument("--node", default=ROOT / "bin/node", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--pairs", default=96, type=int)
    parser.add_argument("--workers", default=8, type=int)
    args = parser.parse_args()
    if min(args.pairs, args.workers) < 1:
        parser.error("Pairs and workers must be positive")
    ck = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    plan_file = ROOT / "training/v3/pilot-manifest.json"
    if ck["schema"] != "kf-v3-cloud-pilot-v1" or file_hash(plan_file) != ck["contract"]["plan_sha256"]:
        raise ValueError("Invalid pilot or validation plan")
    plan, splits = read_plan(plan_file)
    pairs = list(combinations(splits["validation"], 2))
    args.seed, args.max_turns, args.max_commands = [ck["contract"][k] for k in ("seed", "max_turns", "max_commands")]
    jobs = []
    for i in range(args.pairs):
        first = (i // len(pairs) + i) % 2
        spec = job_spec(plan, list(pairs[i % len(pairs)]), 3182000000 + i, first, args)
        jobs.extend((i, seat, spec) for seat in (0, 1))
    args.output.mkdir(parents=True, exist_ok=False)
    ctx = mp.get_context("forkserver")
    ctx.set_forkserver_preload(["torch", "numpy"])
    with ProcessPoolExecutor(max_workers=min(args.workers, len(jobs)), mp_context=ctx,
                             initializer=prepare, initargs=(args,)) as workers:
        rows = list(workers.map(play, jobs))
    scores = [0, 0, 0]
    for a, b in zip(rows[::2], rows[1::2], strict=True):
        if any(g["error"] or g["truncated"] or not g["terminated"] or g["winner"] not in (0, 1) for g in (a, b)):
            raise ValueError("Unresolved validation duel")
        scores[(a["winner"] == 0) + (b["winner"] == 1)] += 1
    result = dict(schema="kf-v3-cloud-pilot-duel-v1", initial_model_sha256=ck["initial_model_sha256"],
                  trained_model_sha256=ck["model_sha256"], plan_sha256=file_hash(plan_file),
                  wins=scores[1]+2*scores[2], games=len(rows), pair_scores_0_1_2=scores, episodes=rows)
    atomic_json(args.output / "duel.json", result)
    print(json.dumps({k: v for k, v in result.items() if k != "episodes"}))


if __name__ == "__main__":
    main()
