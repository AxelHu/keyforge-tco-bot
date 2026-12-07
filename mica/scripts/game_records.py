"""Typed PPO game summaries. Legacy conversion is confined to existing archives and API clients."""

import gzip
import json
import tempfile
from itertools import chain
from pathlib import Path

from game_records_pb2 import GameBatch, GameRecord


def iter_contexts(record):
    table = record.play_contexts
    if len(table.masks) != 3 * len(table.card_ids):
        raise ValueError("Invalid card context mask count")
    masks = iter(table.masks)
    for card in table.card_ids:
        yield card, (next(masks), next(masks), next(masks))


def set_contexts(record, contexts):
    table = record.play_contexts
    table.SetInParent()
    table.card_ids.extend(map(int, contexts))
    table.masks.extend(chain.from_iterable(contexts.values()))


def from_legacy(row):
    fields = row.copy()
    decisions = fields.pop("decisions", ())
    contexts = fields.pop("play_contexts", None)
    search = fields.pop("search", None)
    change = fields.pop("largest_house_change", None)
    record = GameRecord(
        decisions=[decisions] if isinstance(decisions, int) else decisions, **fields
    )
    if change is not None:
        store_house_change(record, change)
    if contexts is not None:
        set_contexts(record, contexts)
    if search is not None:
        record.search.SetInParent()
        for counts in [search] if isinstance(search, dict) else search:
            record.search.seats.add().counts.update(counts)
    return record


def store_house_change(record, change):
    from game_records_pb2 import HouseChoiceChange

    fields = dict(change)
    resources = fields.pop("resources")
    detail = HouseChoiceChange(**fields)
    for counts in resources:
        detail.resources.add(counts=counts)
    record.largest_house_change.CopyFrom(detail)


def deal_options(deal):
    fields = {field.name: value for field, value in deal.ListFields()}
    if "deck_indices" in fields:
        fields["deck_indices"] = list(deal.deck_indices)
    return fields


def legacy_row(record):
    """Compatibility view for callers of the historical rollout functions."""
    row = {field.name: value for field, value in record.ListFields()}
    row["spec"] = deal_options(record.spec)
    row["winner"] = record.winner if record.HasField("winner") else None
    row["decisions"] = list(record.decisions)
    if "sampled" in row:
        row["sampled"] = list(record.sampled)
    if "learner_cards" in row:
        cards = record.learner_cards
        row["learner_cards"] = {
            k: list(getattr(cards, k)) for k in ("hand", "play", "delegated_play")
        }
    if "play_contexts" in row:
        row["play_contexts"] = {
            key: list(masks) for key, masks in iter_contexts(record)
        }
    if "search" in row:
        row["search"] = [dict(seat.counts) for seat in record.search.seats]
    return row


def write_records(directory, name, rows):
    batch = GameBatch(version=1, games=rows)
    payload = batch.SerializeToString()
    target = directory / f"{name}.pb.gz"
    tmp = tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False)
    staged = Path(tmp.name)
    try:
        with (
            tmp,
            gzip.GzipFile(
                filename="", mode="wb", fileobj=tmp, compresslevel=3, mtime=0
            ) as archive,
        ):
            archive.write(payload)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def read_records(directory, name):
    target = directory / f"{name}.pb.gz"
    try:
        archive = gzip.open(target, "rb")
    except FileNotFoundError:
        with gzip.open(directory / f"{name}.json.gz", "rt") as old:
            return [from_legacy(row) for row in json.load(old)]
    with archive:
        batch = GameBatch.FromString(archive.read())
    if not batch.IsInitialized() or batch.version != 1:
        raise ValueError(f"Invalid or unsupported game batch in {target}")
    return batch.games


def write_round(directory, number, rows):
    write_records(directory, f"games-{number}", rows)


def read_round(directory, number):
    return read_records(directory, f"games-{number}")


def update_durations(costs, rows, index_set, field="seconds"):
    for row in rows:
        if row.HasField(field):
            seconds = getattr(row, field)
            for index in row.spec.deck_indices:
                cost = costs[index_set[index]]
                cost[0] += seconds
                cost[1] += 1
