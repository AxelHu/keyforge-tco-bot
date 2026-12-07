"""Version-three source, objective and execution identities for scaled checkpoint storage."""

import hashlib
from pathlib import Path

import torch

from comparison.identity import canonical_hash, model_tensor_hash
from kf_learning.model import ModelConfig, PolicyNetwork
from scaled.learner import checkpoint as scaled
from train import RESUME_SETTINGS, file_hash

from .rewards import reward_spec


ROOT = Path(__file__).resolve().parents[1]


def sources_hash():
    files = [ROOT / "train.py", *sorted((ROOT / "learner").glob("*.py")), *sorted((ROOT / "node").glob("*.mjs"))]
    rows = [[str(path.relative_to(ROOT)), file_hash(path)] for path in files]
    return canonical_hash([scaled.scaled_sources_hash(), rows], "kf-v3-training-sources-v1")


def validate_encoder(metadata):
    dimensions = tuple(metadata[key] for key in ("global_dim", "card_dim", "action_dim"))
    if metadata["encoder_version"] != "kf-public-features-v3" or dimensions != (64, 54, 107):
        raise ValueError("Training requires the v3 encoder and its global/card/action layout")


def network(metadata):
    validate_encoder(metadata)
    return PolicyNetwork(ModelConfig(**{key: metadata[key] for key in (
        "card_vocab_size", "global_dim", "card_dim", "action_dim"
    )}))


def bind_objective(args, source_hash):
    args.objective = reward_spec(args.stage, args.reward_profile, args.potential_weight)
    args.objective_sources_sha256 = canonical_hash([source_hash, args.objective], "kf-v3-objective-v1")


def check_objective(payload, source_hash):
    config = payload["configuration"]
    if payload["training_sources_sha256"] != source_hash:
        raise ValueError("Checkpoint training sources differ")
    spec = reward_spec(payload["stage"], config["reward_profile"], config["potential_weight"])
    identity = canonical_hash([source_hash, spec], "kf-v3-objective-v1")
    if config.get("objective") != spec or config.get("objective_sources_sha256") != identity:
        raise ValueError("Checkpoint reward specification or objective/source identity differs")
    return spec


def read_checkpoint(path):
    # current.pt can rotate atomically. Keep the same open file for the digest,
    # reward validation, model and RNG state, even during a concurrent rotation.
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
        stream.seek(0)
        payload = torch.load(stream, map_location="cpu", weights_only=True)
    return payload, digest.hexdigest()


def start_from(path, model, optimizer, generator, metadata, plan_hash, source_hash, args, expected_sha=None):
    payload, digest = read_checkpoint(path)
    if expected_sha is not None and digest != expected_sha:
        raise ValueError("Checkpoint changed after invocation setup")
    if payload["configuration"]["seed"] != args.seed:
        raise ValueError("Checkpoint initialization seed differs")
    if payload.get("schema") == "kf-learning-checkpoint-v1":
        if (payload["stage"] != "initialization" or payload["optimizer"] is not None or
                any(payload["progress"].values()) or payload["training_sources_sha256"] != scaled.FROZEN_SOURCES):
            raise ValueError("A new v3 arm requires a qualified untrained initialization")
        scaled.verify_execution(payload, model, metadata, plan_hash, args.threads)
        if model_tensor_hash(payload["model"]) != payload["configuration"].get("model_tensor_sha256"):
            raise ValueError("Initialization tensors differ")
        model.load_state_dict(payload["model"])
        return ("bc" if args.stage == "bc" else "cold"), {"initial_checkpoint_sha256": digest}, None

    scaled.verify_scaled(payload, model, metadata, plan_hash, source_hash, args.threads)
    spec = check_objective(payload, source_hash)
    origin = dict(payload["origin"])
    if payload["stage"] != args.stage:
        if payload["stage"] != "bc" or args.stage != "ppo" or payload["progress"]["updates"] < 1:
            raise ValueError("Only trained BC may start a new PPO arm")
        model.load_state_dict(payload["model"])
        return "warm", {**origin, "bc_checkpoint_sha256": digest}, None
    if spec != args.objective:
        raise ValueError("Same-stage resume requires the original reward profile and weight")
    for key in (*RESUME_SETTINGS, "diagnostic_every", "episode_seed_start"):
        if getattr(args, key) != payload["configuration"][key]:
            raise ValueError(f"Exact same-stage resume requires matching {key}")
    model.load_state_dict(payload["model"])
    optimizer.load_state_dict(payload["optimizer"])
    generator.set_state(payload["policy_rng_state"])
    torch.set_rng_state(payload["torch_rng_state"])
    return payload["arm"], origin, payload["statistics"]


def load_inference_model(path, metadata, plan_hash, device, threads, args=None):
    path = Path(path).resolve()
    payload, digest = read_checkpoint(path)
    model = network(metadata).to(device)
    source_hash = sources_hash()
    scaled.verify_scaled(payload, model, metadata, plan_hash, source_hash, threads)
    objective = check_objective(payload, source_hash)
    model.load_state_dict(payload["model"])
    model.eval()
    config = payload["configuration"]
    return model, {
        "checkpoint": {"path": str(path), "sha256": digest},
        "model_tensor_sha256": model_tensor_hash(model.state_dict()), "origin": payload["origin"],
        "origin_stage": payload["stage"], "origin_progress": payload["progress"], "arm": payload["arm"],
        "initialization_seed": config["seed"], "invocation_target_decisions": config["decisions"],
        "episode_seed_start": config["episode_seed_start"],
        "previous_update_decisions": payload["statistics"]["previous_update_decisions"],
        "model_config": payload["model_config"], "plan_sha256": plan_hash,
        "training_sources_sha256": source_hash, "frozen_training_sources_sha256": scaled.FROZEN_SOURCES,
        "qualified_torch_version": payload["torch_version"], "qualified_device": device,
        "qualified_threads": threads, "objective": objective,
        "objective_sources_sha256": config["objective_sources_sha256"],
    }
