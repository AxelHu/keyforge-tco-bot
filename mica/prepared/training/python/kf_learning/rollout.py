"""Keep each player's event history separate, including forced and opponent commands."""

import time

import numpy as np
import torch

from .data import Candidates, Decision, Episode, Frame, Trajectory


def frame_from_event(event, metadata):
    cards = list(event.cards)
    result = Frame(
        globals=np.asarray(getattr(event, "global"), dtype=np.float32),
        card_ids=np.asarray([card.card_id for card in cards], dtype=np.int64),
        zones=np.asarray([card.zone for card in cards], dtype=np.int64),
        card_values=np.asarray([list(card.values) for card in cards], dtype=np.float32).reshape(
            len(cards), metadata["card_dim"]
        ),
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


def candidates_from_response(response, metadata):
    rows = list(response.candidates)
    result = Candidates(
        values=np.asarray([list(row.values) for row in rows], dtype=np.float32).reshape(
            len(rows), metadata["action_dim"]
        ),
        source_ids=np.asarray([row.source_id for row in rows], dtype=np.int64),
        target_ids=np.asarray([row.target_id for row in rows], dtype=np.int64),
    )
    if not np.isfinite(result.values).all():
        raise ValueError("Non-finite candidate feature")
    for ids in (result.source_ids, result.target_ids):
        if len(ids) and (ids.min() < 0 or ids.max() >= metadata["card_vocab_size"]):
            raise ValueError("Candidate card vocabulary index is out of range")
    return result


@torch.no_grad()
def collect_episode(client, model, spec, mode, generator, fast_forward=True, greedy=False, max_tensor_bytes=256 * 1024 * 1024):
    if mode not in ("teacher", "selfplay", "evaluate"):
        raise ValueError("Unsupported collection mode")
    trajectories = [Trajectory(0), Trajectory(1)]
    memory = [model.initial_memory(), model.initial_memory()]
    started = time.monotonic()
    teacher_seats = (0, 1) if mode == "teacher" else (1,) if mode == "evaluate" else ()
    response = client.reset(
        spec, teacher_labels=bool(teacher_seats), teacher_seats=teacher_seats, fast_forward=fast_forward
    )
    total_bytes = 0
    last_command = [-1, -1]
    while True:
        new_frames = [[], []]
        for event in response.events:
            seat = event.seat
            if seat not in (0, 1) or event.command <= last_command[seat]:
                raise ValueError("Player event chronology is invalid")
            last_command[seat] = event.command
            frame = frame_from_event(event, client.metadata)
            total_bytes += frame.nbytes
            trajectories[seat].frames.append(frame)
            new_frames[seat].append(frame)
        if total_bytes > max_tensor_bytes:
            raise MemoryError("Episode exceeded the configured compact-tensor budget")
        if mode != "teacher":
            for seat in (0, 1):
                if new_frames[seat]:
                    _, memory[seat] = model.encode_frames(new_frames[seat], memory[seat])
        if response.error or response.terminated or response.truncated:
            break
        seat = response.active_seat
        if seat not in (0, 1) or not trajectories[seat].frames:
            raise ValueError("Decision lacks a matching player-visible frame")
        candidates = candidates_from_response(response, client.metadata)
        if not len(candidates):
            raise ValueError("Nonterminal decision has no legal candidate")
        learner = mode == "selfplay" or (mode == "evaluate" and seat == 0)
        if len(candidates) == 1:
            chosen, log_probability, value = 0, 0.0, 0.0
        elif learner:
            chosen, log_probability, value = model.choose(memory[seat], candidates, generator, greedy=greedy)
        else:
            chosen = response.teacher_index
            log_probability, value = 0.0, 0.0
            if not 0 <= chosen < len(candidates):
                raise ValueError("Teacher label is absent or outside the actual legal menu")
        if len(candidates) > 1 and (learner or mode == "teacher"):
            trajectories[seat].decisions.append(Decision(
                event_index=len(trajectories[seat].frames) - 1,
                candidates=candidates,
                chosen=chosen,
                old_log_probability=log_probability,
                old_value=value,
                command=response.metrics.commands,
            ))
            total_bytes += candidates.nbytes
        response = client.step(chosen)
    winner = response.winner if response.terminated and response.winner in (0, 1) else None
    if winner is not None and not response.error and not response.truncated:
        for trajectory in trajectories:
            trajectory.reward = 1.0 if trajectory.seat == winner else -1.0
    return Episode(
        trajectories=trajectories,
        winner=winner,
        terminated=response.terminated,
        truncated=response.truncated,
        error=response.error,
        fingerprint=response.fingerprint,
        commands=response.metrics.commands,
        forced=response.metrics.forced,
        wall_seconds=time.monotonic() - started,
        spec=dict(spec),
        metrics={field.name: getattr(response.metrics, field.name) for field in response.metrics.DESCRIPTOR.fields},
        stop_reason=response.stop_reason,
    )
