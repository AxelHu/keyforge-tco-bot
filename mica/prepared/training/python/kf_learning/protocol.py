"""Length-prefixed Protobuf subprocess client; JSON is never used on the hot path."""

import os
from pathlib import Path
import select
import struct
import subprocess
import time

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory


PROTOCOL_DIRECTORY = Path(__file__).resolve().parents[2] / "protocol"
MAX_FRAME_BYTES = 32 * 1024 * 1024


def message_types(descriptor_path=PROTOCOL_DIRECTORY / "kf_learning.desc"):
    descriptor_set = descriptor_pb2.FileDescriptorSet()
    descriptor_set.ParseFromString(Path(descriptor_path).read_bytes())
    pool = descriptor_pool.DescriptorPool()
    for descriptor in descriptor_set.file:
        pool.Add(descriptor)
    return tuple(message_factory.GetMessageClass(pool.FindMessageTypeByName(name)) for name in (
        "kf.learning.v1.Request", "kf.learning.v1.Response"
    ))


def read_exact(stream, size: int, deadline: float) -> bytes:
    result = bytearray()
    while len(result) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
            raise TimeoutError("Referee did not complete a binary response before the deadline")
        block = os.read(stream.fileno(), size - len(result))
        if not block:
            raise EOFError("Referee ended inside a binary frame")
        result.extend(block)
    return bytes(result)


def read_message(stream, response_type, timeout: float):
    deadline = time.monotonic() + timeout
    size = struct.unpack("<I", read_exact(stream, 4, deadline))[0]
    if not 0 < size <= MAX_FRAME_BYTES:
        raise ValueError(f"Invalid binary response size: {size}")
    payload = read_exact(stream, size, deadline)
    message = response_type()
    message.ParseFromString(payload)
    return message, size + 4


def metadata_dict(metadata) -> dict:
    names = (
        "encoder_version", "encoder_hash", "runtime_id", "pool_hash", "node_version",
        "platform", "card_vocab_size", "global_dim", "card_dim", "action_dim",
        "teacher_policy", "schema_hash",
        "fingerprint_schema",
        "source_id", "node_sha256", "teacher_version",
    )
    return {name: getattr(metadata, name) for name in names}


class RefereeClient:
    def __init__(self, node: str, worker: str, config: str, stderr_path: str, timeout=90.0):
        self.request_type, self.response_type = message_types()
        self.request_id = 0
        self.timeout = timeout
        self.requests = 0
        self.sent_bytes = 0
        self.received_bytes = 0
        self.closed = False
        self.stderr = Path(stderr_path).open("wb")
        self.process = subprocess.Popen(
            [node, "--max-old-space-size=512", str(Path(worker).resolve()), "--config", str(Path(config).resolve())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            bufsize=0,
        )
        try:
            response = self.exchange(hello=True)
            if response.error:
                raise RuntimeError(response.error)
            self.metadata = metadata_dict(response.metadata)
            if self.metadata["card_vocab_size"] <= 1:
                raise ValueError("Referee did not provide a public card vocabulary")
        except BaseException:
            self.close(graceful=False)
            raise

    def exchange(self, **fields):
        self.request_id += 1
        request = self.request_type(version=1, request_id=self.request_id, **fields)
        payload = request.SerializeToString()
        if len(payload) > MAX_FRAME_BYTES:
            raise ValueError("Request is larger than the protocol limit")
        frame = struct.pack("<I", len(payload)) + payload
        remaining = memoryview(frame)
        while remaining:
            written = self.process.stdin.write(remaining)
            if not written:
                raise BrokenPipeError("Referee stopped accepting binary requests")
            remaining = remaining[written:]
        self.process.stdin.flush()
        self.sent_bytes += len(frame)
        response, received = read_message(self.process.stdout, self.response_type, self.timeout)
        self.received_bytes += received
        self.requests += 1
        if response.version != 1 or response.request_id != self.request_id:
            raise ValueError("Referee response version or request identity mismatch")
        return response

    def reset(self, spec: dict, teacher_labels: bool, fast_forward=True, teacher_seats=()):
        if teacher_labels != bool(teacher_seats) or any(seat not in (0, 1) for seat in teacher_seats):
            raise ValueError("Teacher labels require explicit valid teacher seats")
        return self.exchange(reset={
            "deck_indices": spec["deck_indices"],
            "seed": spec["seed"],
            "first_player": spec["first_player"],
            "fast_forward": fast_forward,
            "teacher_labels": teacher_labels,
            "teacher_seats": list(teacher_seats),
            "max_commands": spec["max_commands"],
            "max_turns": spec["max_turns"],
        })

    def step(self, action_index: int):
        return self.exchange(step={"action_index": action_index})

    def counters(self):
        return {
            "requests": self.requests,
            "sent_bytes": self.sent_bytes,
            "received_bytes": self.received_bytes,
        }

    def close(self, graceful=True):
        if self.closed:
            return
        if self.process.poll() is None and graceful:
            original = self.timeout
            self.timeout = min(2.0, original)
            try:
                self.exchange(close=True)
            except (BrokenPipeError, EOFError, TimeoutError, ValueError, OSError):
                pass
            self.timeout = original
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe is not None:
                pipe.close()
        self.stderr.close()
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.close()
