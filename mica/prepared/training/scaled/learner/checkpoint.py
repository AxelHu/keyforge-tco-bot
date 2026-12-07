"""Versioned optimizer-boundary checkpoints for scaled training and validation."""

import hashlib
import json
import os
from pathlib import Path

import torch

from comparison.identity import model_tensor_hash
from kf_learning.model import ModelConfig, PolicyNetwork
from train import COMPATIBILITY_FIELDS, RESUME_SETTINGS, file_hash, load_checkpoint, sources_hash


SCALED_ROOT = Path(__file__).resolve().parents[1]
TRAINING_ROOT = SCALED_ROOT.parent
FROZEN_SOURCES = "58548587cfcbac884c223d9cf791b57ae51a04a0c98319923af5335e1a787502"
SCHEMA = "kf-scaled-checkpoint-v1"


def scaled_sources_hash():
    frozen = sources_hash()
    if frozen != FROZEN_SOURCES:
        raise ValueError("Frozen training executable sources differ")
    # Relative names refer to the deployment layout, even when a frozen directory is a symlink.
    files = [SCALED_ROOT / "train.py", *sorted((SCALED_ROOT / "learner").glob("*.py"))]
    files.extend(sorted((TRAINING_ROOT / "python/comparison").glob("*.py")))
    files.extend(sorted((TRAINING_ROOT / "v2/node").glob("*.mjs")))
    files.append(TRAINING_ROOT / "python/initialize_model.py")
    rows = [[str(path.relative_to(TRAINING_ROOT)), file_hash(path)] for path in files]
    value = json.dumps([SCHEMA, frozen, rows], separators=(",", ":")).encode()
    return hashlib.sha256(value).hexdigest()


def network(metadata):
    if metadata["encoder_version"] != "kf-public-features-v2" or (
        metadata["global_dim"], metadata["card_dim"], metadata["action_dim"]
    ) != (64, 40, 73):
        raise ValueError("Scaled training requires the qualified v2 encoder")
    return PolicyNetwork(ModelConfig(**{name: metadata[name] for name in (
        "card_vocab_size", "global_dim", "card_dim", "action_dim"
    )}))


def verify_execution(payload, model, metadata, plan_hash, threads):
    if payload["model_config"] != model.config.to_dict() or payload["plan_sha256"] != plan_hash:
        raise ValueError("Checkpoint architecture or pilot plan differs")
    if payload["torch_version"] != str(torch.__version__) or payload["device"] != str(model.device):
        raise ValueError("Checkpoint qualified Torch or device differs")
    if payload["configuration"]["threads"] != threads or threads != torch.get_num_threads():
        raise ValueError("Checkpoint qualified CPU thread count differs")
    for key in (*COMPATIBILITY_FIELDS, "runtime_id", "teacher_version", "teacher_policy"):
        if payload["environment"][key] != metadata[key]:
            raise ValueError(f"Checkpoint referee identity differs: {key}")


def verify_scaled(payload, model, metadata, plan_hash, source_hash, threads):
    if payload.get("schema") != SCHEMA or payload["training_sources_sha256"] != source_hash:
        raise ValueError("Scaled checkpoint format or executable sources differ")
    if payload["frozen_training_sources_sha256"] != FROZEN_SOURCES:
        raise ValueError("Frozen checkpoint dependency differs")
    verify_execution(payload, model, metadata, plan_hash, threads)
    arm = payload["arm"]
    if (arm, payload["stage"]) not in {("bc", "bc"), ("warm", "ppo"), ("cold", "ppo")}:
        raise ValueError("Invalid training arm")
    if not payload["origin"]["initial_checkpoint_sha256"] or (
        (arm == "warm") != bool(payload["origin"].get("bc_checkpoint_sha256"))
    ):
        raise ValueError("Invalid training lineage")


def start_from(path, model, optimizer, generator, metadata, plan_hash, source_hash, args):
    path = Path(path).resolve()
    digest = file_hash(path)
    payload = torch.load(path, map_location="cpu", weights_only=True)
    if payload["configuration"]["seed"] != args.seed:
        raise ValueError("Checkpoint initialization seed differs")
    if payload.get("schema") == "kf-learning-checkpoint-v1":
        if payload["stage"] != "initialization" or payload["optimizer"] is not None or any(payload["progress"].values()):
            raise ValueError("Only a qualified untrained initialization may cross the frozen format boundary")
        verify_execution(payload, model, metadata, plan_hash, args.threads)
        load_checkpoint(path, model, None, generator, metadata, args.stage, plan_hash, FROZEN_SOURCES, args)
        if model_tensor_hash(model.state_dict()) != payload["configuration"].get("model_tensor_sha256"):
            raise ValueError("Initialization tensor identity differs")
        return ("bc" if args.stage == "bc" else "cold"), {"initial_checkpoint_sha256": digest}, None

    verify_scaled(payload, model, metadata, plan_hash, source_hash, args.threads)
    model.load_state_dict(payload["model"])
    origin = dict(payload["origin"])
    if payload["stage"] != args.stage:
        if payload["stage"] != "bc" or args.stage != "ppo" or payload["progress"]["updates"] < 1:
            raise ValueError("Only a trained BC model may initialize a new PPO stage")
        return "warm", {**origin, "bc_checkpoint_sha256": digest}, None
    for name in (*RESUME_SETTINGS, "diagnostic_every", "episode_seed_start"):
        if payload["configuration"][name] != getattr(args, name):
            raise ValueError(f"Exact same-stage resume requires matching {name}")
    optimizer.load_state_dict(payload["optimizer"])
    generator.set_state(payload["policy_rng_state"])
    torch.set_rng_state(payload["torch_rng_state"])
    return payload["arm"], origin, payload["statistics"]


def save(output, model, optimizer, generator, metadata, args, plan_hash, source_hash, arm, origin, stats):
    current = output / "current.pt"
    previous = output / "previous-1.pt"
    older = output / "previous-2.pt"
    temporary = output / "checkpoint.tmp"
    payload = {
        "schema": SCHEMA, "stage": args.stage, "arm": arm, "origin": origin,
        "model_config": model.config.to_dict(), "model": model.state_dict(),
        "optimizer": optimizer.state_dict(), "policy_rng_state": generator.get_state(),
        "torch_rng_state": torch.get_rng_state(), "environment": metadata,
        "progress": stats["progress"], "statistics": stats, "configuration": vars(args),
        "plan_sha256": plan_hash, "training_sources_sha256": source_hash,
        "frozen_training_sources_sha256": FROZEN_SOURCES,
        "torch_version": str(torch.__version__), "device": str(model.device),
    }
    torch.save(payload, temporary)
    if current.exists():
        # Hard-link the old current before replacing it, so a process kill never removes current.
        link = output / "rotation.tmp"
        link.unlink(missing_ok=True)
        os.link(current, link)
        if previous.exists():
            previous.replace(older)
        link.replace(previous)
    temporary.replace(current)
    return {"path": str(current.resolve()), "sha256": file_hash(current)}


def load_inference_model(path, metadata, plan_hash, device, threads, args=None):
    path = Path(path).resolve()
    payload = torch.load(path, map_location="cpu", weights_only=True)
    model = network(metadata).to(device)
    verify_scaled(payload, model, metadata, plan_hash, scaled_sources_hash(), threads)
    model.load_state_dict(payload["model"])
    model.eval()
    return model, {
        "checkpoint": {"path": str(path), "sha256": file_hash(path)},
        "model_tensor_sha256": model_tensor_hash(model.state_dict()),
        "origin_stage": payload["stage"], "origin_progress": payload["progress"],
        "initialization_seed": payload["configuration"]["seed"], "arm": payload["arm"],
        "origin": payload["origin"], "invocation_target_decisions": payload["configuration"]["decisions"],
        "episode_seed_start": payload["configuration"]["episode_seed_start"],
        "previous_update_decisions": payload["statistics"]["previous_update_decisions"],
        "model_config": payload["model_config"], "training_sources_sha256": payload["training_sources_sha256"],
        "frozen_training_sources_sha256": FROZEN_SOURCES, "plan_sha256": plan_hash,
        "qualified_torch_version": payload["torch_version"], "qualified_device": payload["device"],
        "qualified_threads": threads,
    }
