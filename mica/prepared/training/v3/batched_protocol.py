"""Read the qualified Node writer's packed float32 fields as contiguous little-endian bytes."""

from functools import lru_cache

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
import numpy as np

from kf_learning.protocol import PROTOCOL_DIRECTORY, RefereeClient
from v3.batched_features import validated_candidates, validated_frame


@lru_cache(maxsize=1)
def packed_response_type():
    descriptors = descriptor_pb2.FileDescriptorSet.FromString(
        (PROTOCOL_DIRECTORY / "kf_learning.desc").read_bytes()
    )
    # The Node encoder emits field 3 of these messages as packed fixed-width
    # float data. Repeated bytes preserves the individual length-delimited segments.
    expected = {"Event": "global", "CardToken": "values", "Candidate": "values"}
    converted = set()
    pool = descriptor_pool.DescriptorPool()
    for file in descriptors.file:
        for message in file.message_type:
            if message.name not in expected:
                continue
            field, = [value for value in message.field if value.name == expected[message.name]]
            if (field.number != 3 or field.label != field.LABEL_REPEATED
                    or field.type != field.TYPE_FLOAT or not field.options.packed):
                raise ValueError("Frozen descriptor does not declare the expected packed floats")
            field.type = field.TYPE_BYTES
            field.options.ClearField("packed")
            converted.add(message.name)
        pool.Add(file)
    if converted != set(expected):
        raise ValueError("Packed feature fields are missing from the frozen descriptor")
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("kf.learning.v1.Response"))


def require_known_fields(response):
    # Removing an unknown field (also in a nested message) strictly reduces wire
    # size by at least its tag. This rejects wrong wire types, including individual
    # unpacked floats, without materializing two full serialized responses.
    before = response.ByteSize()
    response.DiscardUnknownFields()
    if response.ByteSize() != before:
        raise ValueError("Unknown field or unexpected wire type in packed referee reply")


class PackedRefereeClient(RefereeClient):
    def __init__(self, node, worker, config, stderr_path, timeout=90.0):
        reader = packed_response_type()
        # Complete the qualified original hello before switching the local reader.
        super().__init__(node, worker, config, stderr_path, timeout)
        self.response_type = reader

    def exchange(self, **fields):
        response = super().exchange(**fields)
        require_known_fields(response)
        return response


def packed_row(segments, width):
    if len(segments) == 1:
        data = segments[0]
    else:
        if any(len(segment) % 4 for segment in segments):
            raise ValueError("Packed feature segment breaks a float32 value")
        data = b"".join(segments)
    if len(data) != width * 4:
        raise ValueError("Packed feature row width differs from the frozen metadata")
    return data


def packed_matrix(rows, width):
    data = b"".join(packed_row(row.values, width) for row in rows)
    # Match the ordinary decoder's writable, native float32 arrays.
    return np.frombuffer(data, dtype="<f4").reshape(len(rows), width).astype(np.float32, copy=True)


def packed_frame(event, metadata):
    cards = list(event.cards)
    vector = packed_row(getattr(event, "global"), metadata["global_dim"])
    globals_array = np.frombuffer(vector, dtype="<f4").astype(np.float32, copy=True)
    return validated_frame(cards, globals_array, packed_matrix(cards, metadata["card_dim"]), metadata)


def packed_candidates(response, metadata):
    rows = list(response.candidates)
    return validated_candidates(rows, packed_matrix(rows, metadata["action_dim"]), metadata)
