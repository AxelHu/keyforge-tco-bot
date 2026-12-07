"""Use the frozen self-play actor and identical action sampling on a single CPU thread."""
import hashlib
import json
from pathlib import Path
import struct
import sys
import time

bundle, parent, checkpoint, expected, encoder_hash = sys.argv[1:]
sys.path.insert(0, str(Path(bundle) / "scripts"))
from policy import ACTION_DIM, Adapter, Policy, model_tensor_hash, tensors, torch
from kf_learning.protocol import message_types
from kf_learning.rollout import candidates_from_response, frame_from_event

torch.set_num_threads(1)
torch.set_num_interop_threads(1)
if hashlib.sha256(Path(checkpoint).read_bytes()).hexdigest() != expected:
    raise ValueError("Checkpoint checksum mismatch")
def load(file):
    return torch.load(file, map_location="cpu", weights_only=True)
class LivePolicy(Policy):
    def features(self, frame, hidden, menu, adapter=None):
        state, actions, base, house = super().features(frame, hidden, menu, adapter)
        # A native fight-entry button precedes the defender menu. Without a
        # defender, the training formula would treat its zero HP as a kill.
        fight_entry = (menu.values[:, 18] == 1) & (menu.values[:, 50] == 0)
        active_adapter = self.adapter if adapter is None else adapter
        combat_end = getattr(active_adapter, "printed_offset", ACTION_DIM)
        actions[fight_entry, combat_end - 6 : combat_end - 2] = 0
        return state, actions, base, house


policy = LivePolicy(load(parent))
actor = load(checkpoint)
if actor["parent"] != policy.parent_hash or model_tensor_hash(actor["adapter"]) != actor["adapter_sha256"]:
    raise ValueError("Parent or adapter identity mismatch")
adapter = Adapter.restored(policy.coefficients, actor["adapter"]).eval()
if hasattr(policy, "bind_adapter"):
    policy.bind_adapter(adapter)
elif hasattr(adapter, "trunk"):
    raise ValueError("Recurrent checkpoint needs a runtime that binds its trained trunk")
else:
    policy.adapter = adapter
del actor
metadata = dict(policy.contract["environment"])
if metadata["encoder_hash"] != encoder_hash:
    raise ValueError("Training and live encoder differ")
schema = getattr(policy.adapter, "public_action_schema", None)
schema_hash = bytes(schema.tolist()).hex() if schema is not None else None
if schema_hash:
    from policy import SEMANTIC_DIM
    metadata["action_dim"] += SEMANTIC_DIM
    encoder_hash = hashlib.sha256((encoder_hash + "/" + schema_hash).encode()).hexdigest()
board_schema = getattr(policy, "prophecy_schema", None)
if board_schema:
    encoder_hash = hashlib.sha256((encoder_hash + "/" + board_schema).encode()).hexdigest()
decision_schema = policy.contract.get("decision_context")
if decision_schema:
    from decision_context import CARD_EXTENSION
    metadata["card_dim"] += CARD_EXTENSION
    encoder_hash = hashlib.sha256((encoder_hash + "/" + decision_schema).encode()).hexdigest()
_, Response = message_types()
sessions = {}
rng = torch.Generator()
rng.seed()
print(json.dumps({"sha256": expected, "semanticSchema": schema_hash, "prophecySchema": board_schema, "decisionSchema": decision_schema, "actionDim": metadata["action_dim"], "encoderHash": encoder_hash}), flush=True)
with torch.inference_mode():
    while header := sys.stdin.buffer.read(4):
        size, = struct.unpack("<I", header)
        blocked = None
        if size & 0x80000000:
            size &= 0x7fffffff
            blocked, = struct.unpack("<I", sys.stdin.buffer.read(4))
        if not 0 < size <= 32 * 1024 ** 2:
            raise ValueError("Invalid frame length")
        message = Response.FromString(sys.stdin.buffer.read(size))
        try:
            start = time.perf_counter()
            if message.metadata.encoder_hash != encoder_hash or message.metadata.action_dim != metadata["action_dim"]:
                raise ValueError("Encoder changed")
            hidden = sessions.get(message.fingerprint)
            if hidden is None:
                hidden = policy.trunk.initial_memory()
            frames = [frame_from_event(event, metadata) for event in message.events]
            if len(frames) > 1:
                _, hidden = policy.encoder.encode_frames(frames[:-1], hidden)
            menu = candidates_from_response(message, metadata)
            result = policy.decision(frames[-1], hidden, menu, rng)
            index = result[0]
            resampled = False
            if blocked is not None:
                if len(menu) < 2 or blocked >= len(menu):
                    raise ValueError("Invalid loop exit")
                if index == blocked:
                    state, actions, base = result[3:6]
                    logits, _ = adapter(*tensors(state[None], actions, base), torch.zeros(len(menu), dtype=torch.long))
                    logits[blocked] = -torch.inf
                    index = int(torch.multinomial(logits.softmax(0).double(), 1, generator=rng))
                    resampled = True
            sessions[message.fingerprint] = hidden
            if len(sessions) > 8:
                del sessions[next(iter(sessions))]
            print(json.dumps({"index": index, "resampled": resampled, "inferenceMs": round((time.perf_counter() - start) * 1000, 3)}), flush=True)
        except Exception as exc:
            print(json.dumps({"error": str(exc)}), flush=True)
