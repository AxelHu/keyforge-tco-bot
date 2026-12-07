"""Checkpoint and paired validation schedule for bounded synchronous cloud PPO pilots."""

from itertools import combinations
from pathlib import Path
import random

import torch

from comparison.identity import model_tensor_hash


def contract(args, report):
    return {
        "environment": report["environment"], "objective": report["objective"],
        "plan_sha256": report["plan_sha256"], "training_sources_sha256": report["training_sources_sha256"],
        "benchmark_sources": report["benchmark_sources"], "torch_version": str(torch.__version__),
        "cuda_version": torch.version.cuda, "device": args.device,
        **{k: getattr(args, k) for k in ("seed", "episode_seed", "games_per_batch", "max_commands",
                                         "max_turns", "epochs", "learner_sequences", "compact_replay",
                                         "fast_cpu_actor")},
    }


def save_pilot(args, report, model, optimizer, next_batch):
    path = args.output / "pilot.pt"
    temporary = path.with_suffix(".tmp")
    payload = {
        "schema": "kf-v3-cloud-pilot-v1", "contract": contract(args, report),
        "next_batch": next_batch, "model": model.state_dict(), "optimizer": optimizer.state_dict(),
        "model_sha256": report["batches"][-1]["output_model_sha256"],
        "initial_model_sha256": report.get("original_initial_model_sha256", report["initial_model_sha256"]),
        "cpu_rng": torch.get_rng_state(),
        "cuda_rng": torch.cuda.get_rng_state() if args.device == "cuda" else None,
    }
    torch.save(payload, temporary)
    temporary.replace(path)


def load_pilot(args, report, model, optimizer):
    payload = torch.load(Path(args.resume_pilot), map_location="cpu", weights_only=True)
    if payload["schema"] != "kf-v3-cloud-pilot-v1" or payload["contract"] != contract(args, report):
        raise ValueError("Pilot execution contract differs from checkpoint")
    offset = payload["next_batch"]
    if not isinstance(offset, int) or offset < 1 or args.episode_seed + (offset + args.updates) * args.games_per_batch > 2**32:
        raise ValueError("Invalid pilot schedule cursor or episode seed overflow")
    if model_tensor_hash(payload["model"]) != payload["model_sha256"]:
        raise ValueError("Pilot policy tensor hash differs")
    model.load_state_dict(payload["model"])
    optimizer.load_state_dict(payload["optimizer"])
    torch.set_rng_state(payload["cpu_rng"])
    if args.device == "cuda":
        torch.cuda.set_rng_state(payload["cuda_rng"])
    report.update(initial_model_sha256=payload["model_sha256"], resumed_from_batch=offset,
                  original_initial_model_sha256=payload["initial_model_sha256"])
    return offset


def validation_jobs(args, plan, decks, make_spec):
    # Each seed is played twice, swapping both decks and first player. The learner
    # is always seat zero. Cover every unordered deck pair before repeating one.
    pairs = list(combinations(decks, 2))
    random.Random(19431).shuffle(pairs)
    result = []
    for i in range(args.validation_pairs):
        pair = pairs[i % len(pairs)]
        seed = 3141592600 + i
        for side in (0, 1):
            decks_in_order = list(pair if side == 0 else reversed(pair))
            result.append((2 * i + side, make_spec(plan, decks_in_order, seed, (i + side) % 2, args)))
    return result
