"""Create one qualified, untrained checkpoint with hello only and no games."""

import argparse
import json
import math
from pathlib import Path
import sys
import time

from train import (
    TRAINING_ROOT, atomic_json, choose_device, configure_torch, file_hash,
    read_plan, report_resources, save_checkpoint, sources_hash,
)
import torch

from comparison.identity import implementation_hash, model_tensor_hash
from comparison.matrix import validate_pool
from kf_learning.model import ModelConfig, PolicyNetwork
from kf_learning.protocol import RefereeClient


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("config", "plan", "output"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--worker", default=str(TRAINING_ROOT / "node" / "worker.mjs"))
    parser.add_argument("--node", default="node")
    parser.add_argument("--device", choices=("cpu", "cuda", "mps"), default="cpu")
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--request-timeout", type=float, default=90)
    args = parser.parse_args()
    if args.threads <= 0 or not math.isfinite(args.request_timeout) or args.request_timeout <= 0:
        parser.error("threads and request-timeout must be positive")
    output = Path(args.output).resolve()
    if output.exists():
        parser.error("Use a new output directory for model initialization")
    plan, _ = read_plan(Path(args.plan))
    args.seed = args.seed if args.seed is not None else plan["seeds"]["modelInitialization"]
    if not 0 <= args.seed < 2**63 - 100000:
        parser.error("seed must be a nonnegative 63-bit integer")
    config = json.loads(Path(args.config).read_text())
    pool_path = Path(config["pool_path"])
    if not pool_path.is_absolute():
        parser.error("The worker config must use an absolute pool_path")
    validate_pool(plan, json.loads(pool_path.read_text()))
    device = choose_device(args.device)
    configure_torch(args.seed, args.threads, device)
    output.mkdir(parents=True)
    started = time.monotonic()
    args.initializer_sources_sha256 = implementation_hash(__file__)
    report = {
        "schema": "kf-model-initialization-report-v1", "status": "running",
        "episodes": [], "commands": 0, "progress": {
            "games": 0, "accepted_games": 0, "decisions": 0, "commands": 0, "updates": 0,
        },
        "plan_sha256": file_hash(args.plan), "training_sources_sha256": sources_hash(),
        "initializer_sources_sha256": args.initializer_sources_sha256,
        "device": device, "threads": args.threads, "torch_version": str(torch.__version__),
        "configuration": vars(args),
    }
    atomic_json(output / "report.json", report)
    try:
        with RefereeClient(args.node, args.worker, args.config, str(output / "worker.log"), args.request_timeout) as client:
            if client.metadata["pool_hash"] != file_hash(pool_path):
                raise ValueError("Worker pool differs from the validated initialization pool")
            model = PolicyNetwork(ModelConfig(**{name: client.metadata[name] for name in (
                "card_vocab_size", "global_dim", "card_dim", "action_dim"
            )})).to(device)
            args.model_tensor_sha256 = model_tensor_hash(model.state_dict())
            generator = torch.Generator().manual_seed(args.seed + 100000)
            report["checkpoint"] = save_checkpoint(
                output, model, None, generator, client.metadata, "initialization", report["progress"],
                report["plan_sha256"], report["training_sources_sha256"], args,
            )
            report["environment"] = dict(client.metadata)
            report["model_tensor_sha256"] = args.model_tensor_sha256
            report["parameters"] = sum(parameter.numel() for parameter in model.parameters())
        report["transport"] = client.counters()
        report["status"] = "complete"
    except BaseException as error:
        report["status"] = "exception"
        report["exception"] = {"type": type(error).__name__, "message": str(error)}
        raise
    finally:
        report_resources(report, started)
        atomic_json(output / "report.json", report)
    print(json.dumps({"status": report["status"], "checkpoint": report["checkpoint"],
                      "model_tensor_sha256": report["model_tensor_sha256"], "commands": 0}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
