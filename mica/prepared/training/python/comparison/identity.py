"""Content identities and strict inference-only loading of frozen checkpoints."""

import hashlib
import json
from pathlib import Path
import struct
import sys

import torch

from kf_learning.model import ModelConfig, PolicyNetwork
from train import file_hash, load_checkpoint, sources_hash


def canonical_hash(value, domain):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(domain.encode() + b"\0" + payload).hexdigest()


def implementation_hash(entrypoint):
    entrypoint = Path(entrypoint).resolve()
    root = entrypoint.parent
    paths = [entrypoint, *sorted((root / "comparison").glob("*.py"))]
    rows = [[str(path.relative_to(root)), file_hash(path)] for path in paths]
    return canonical_hash(rows, "kf-comparison-implementation-v1")


def model_tensor_hash(state):
    """Hash names, shapes, dtypes and exact CPU bytes, independently of torch.save metadata."""
    digest = hashlib.sha256(b"kf-model-tensors-v1\0")
    for name, value in sorted(state.items()):
        if not isinstance(value, torch.Tensor):
            raise TypeError("A model state must contain only tensors")
        tensor = value.detach().cpu().contiguous()
        header = json.dumps({
            "name": name, "shape": list(tensor.shape), "dtype": str(tensor.dtype),
            "byte_order": sys.byteorder,
        }, sort_keys=True, separators=(",", ":")).encode()
        payload = tensor.reshape(-1).view(torch.uint8).numpy().tobytes()
        digest.update(struct.pack("<I", len(header)))
        digest.update(header)
        digest.update(struct.pack("<Q", len(payload)))
        digest.update(payload)
    return digest.hexdigest()


def load_inference_model(path, metadata, plan_hash, device, threads, args):
    path = Path(path).resolve()
    payload = torch.load(path, map_location="cpu", weights_only=True)
    if payload.get("schema") != "kf-learning-checkpoint-v1":
        raise ValueError("Unsupported checkpoint format")
    if payload["torch_version"] != str(torch.__version__):
        raise ValueError("This comparison requires the checkpoint's qualified Torch version")
    if payload["device"] != device or payload["configuration"]["threads"] != threads:
        raise ValueError("This comparison requires the checkpoint's device and thread count")
    if payload["environment"]["runtime_id"] != metadata["runtime_id"]:
        raise ValueError("The base referee must match the checkpoint's qualified execution identity")
    config = ModelConfig(**{name: metadata[name] for name in (
        "card_vocab_size", "global_dim", "card_dim", "action_dim"
    )})
    model = PolicyNetwork(config).to(device)
    generator = torch.Generator()
    # A new inference experiment, not a same-stage training resume. The original loader
    # still checks architecture, plan, executable sources and every environment binding.
    load_checkpoint(path, model, None, generator, metadata, "cross-evaluation", plan_hash, sources_hash(), args)
    model.eval()
    identity = {
        "checkpoint": {"path": str(path), "sha256": file_hash(path)},
        "model_tensor_sha256": model_tensor_hash(model.state_dict()),
        "origin_stage": payload["stage"],
        "origin_progress": payload["progress"],
        "model_config": payload["model_config"],
        "training_sources_sha256": payload["training_sources_sha256"],
        "plan_sha256": payload["plan_sha256"],
        "qualified_torch_version": payload["torch_version"],
        "qualified_device": payload["device"],
        "qualified_threads": payload["configuration"]["threads"],
    }
    return model, identity
