"""Bound an individual rollout and retain reproducible failure records for later replay."""

import json
import os
from pathlib import Path
import signal
import time
import traceback

import games
from game_records import GameRecord


def restart_referees():
    # A partial frame after a timeout cannot be reused. Keep the client object so
    # its existing finalizers and its private preview directory stay attached.
    for name in ("client", "branch_client"):
        client = getattr(games, name, None)
        if client is None:
            continue
        node, _, worker, _, config = client.process.args
        metadata = client.metadata
        log = Path(client.stderr.name).with_name(
            f"{name}-{os.getpid()}-{time.time_ns()}.log"
        )
        timeout = client.timeout
        client.close(graceful=False)
        client.__init__(node, worker, config, log, timeout)
        if client.metadata != metadata:
            raise RuntimeError("Restarted referee identity differs")


def record(job, attempt, reason, error, trace=""):
    folder = Path(os.environ["KF_GAME_FAILURES"])
    folder.mkdir(parents=True, exist_ok=True)
    data = dict(
        game=job[0],
        spec=job[1],
        context=list(map(str, job[2:])),
        stage=os.environ.get("KF_GAME_STAGE", ""),
        attempt=attempt,
        reason=reason,
        error=error,
        traceback=trace,
    )
    with (folder / f"{os.getpid()}.jsonl").open("a") as out:
        out.write(json.dumps(data, ensure_ascii=False) + "\n")


def expired(signum, frame):
    raise TimeoutError("Single rollout exceeded its wall-clock budget")


def run_isolated(fn, job):
    """Retry only the isolated game; setup, updates and qualification fail normally."""
    old_handler = signal.signal(signal.SIGALRM, expired)
    try:
        for attempt in (1, 2):
            try:
                signal.setitimer(signal.ITIMER_REAL, 180)
                try:
                    result = fn(job)
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
            except (
                ValueError,
                RuntimeError,
                ArithmeticError,
                IndexError,
                KeyError,
                TypeError,
                AssertionError,
                TimeoutError,
                EOFError,
                BrokenPipeError,
                ConnectionError,
            ) as exc:
                detail = str(exc)
                # These are contracts outside the rules of an individual game.
                if any(
                    key in detail.lower()
                    for key in (
                        "checkpoint",
                        "identity mismatch",
                        "hash mismatch",
                        "learner received a teacher",
                        "decision accounting",
                        "prefix mismatch",
                        "not a training deck",
                    )
                ):
                    raise
                reason = (
                    "opponent-loop-no-exit"
                    if detail.endswith("repeated-public-state/no-legal-exit")
                    else "referee-unresolved"
                )
                record(job, attempt, reason, detail, traceback.format_exc())
                if isinstance(exc, (TimeoutError, EOFError, ConnectionError)):
                    restart_referees()
                if attempt == 2:
                    return dict(
                        game=job[0],
                        spec=job[1],
                        winner=None,
                        stop_reason=reason,
                        error=detail,
                        exception_type=type(exc).__name__,
                        attempts=attempt,
                    )
                continue
            row = result if isinstance(result, dict) else result[0]
            if (
                isinstance(row, dict)
                and row.get("stop_reason")
                and row.get("winner") is None
            ):
                record(job, attempt, row["stop_reason"], row.get("error", ""))
            if isinstance(row, GameRecord) and row.stop_reason and row.winner == -1:
                record(job, attempt, row.stop_reason, row.error)
            return result
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
