"""Decode the frozen Protobuf messages into public NumPy tensors for batched self-play."""

from itertools import chain

import numpy as np

from kf_learning.data import Candidates, Frame


def float_rows(rows, width):
    values = [row.values for row in rows]
    if any(len(row) != width for row in values):
        raise ValueError("Feature row width differs from the frozen metadata")
    flat = np.fromiter(chain.from_iterable(values), dtype=np.float32, count=len(values) * width)
    return flat.reshape(len(values), width)


def validated_frame(cards, globals_array, card_values, metadata):
    result = Frame(
        globals=globals_array,
        card_ids=np.asarray([card.card_id for card in cards], dtype=np.int64),
        zones=np.asarray([card.zone for card in cards], dtype=np.int64),
        card_values=card_values,
    )
    if result.globals.shape != (metadata["global_dim"],):
        raise ValueError("Global feature dimension differs from the frozen metadata")
    if not np.isfinite(result.globals).all() or not np.isfinite(result.card_values).all():
        raise ValueError("Non-finite actor-visible feature")
    if len(cards) and (
        result.card_ids.min() < 0 or result.card_ids.max() >= metadata["card_vocab_size"]
        or result.zones.min() < 1 or result.zones.max() >= 32
    ):
        raise ValueError("Card vocabulary or semantic zone is out of range")
    return result


def validated_candidates(rows, values, metadata):
    result = Candidates(
        values=values,
        source_ids=np.asarray([row.source_id for row in rows], dtype=np.int64),
        target_ids=np.asarray([row.target_id for row in rows], dtype=np.int64),
    )
    if not np.isfinite(result.values).all():
        raise ValueError("Non-finite candidate feature")
    for ids in (result.source_ids, result.target_ids):
        if len(ids) and (ids.min() < 0 or ids.max() >= metadata["card_vocab_size"]):
            raise ValueError("Candidate card vocabulary index is out of range")
    return result


def frame_from_event(event, metadata):
    cards = list(event.cards)
    return validated_frame(cards, np.asarray(getattr(event, "global"), dtype=np.float32),
                           float_rows(cards, metadata["card_dim"]), metadata)


def candidates_from_response(response, metadata):
    rows = list(response.candidates)
    return validated_candidates(rows, float_rows(rows, metadata["action_dim"]), metadata)
