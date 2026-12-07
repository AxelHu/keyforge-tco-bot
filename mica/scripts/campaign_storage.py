"""Disk lifecycle for single-writer PPO campaigns on POSIX filesystems."""

from collections import deque
import json
import os


def committed_rows(out):
    """Other processes can observe an append in progress. Only newline-terminated rows commit."""
    try:
        stream = (out / "progress.jsonl").open("rb")
    except FileNotFoundError:
        return []
    with stream:
        return [json.loads(line) for line in stream if line.endswith(b"\n")]


def _journal_tail(stream):
    """Read the last complete row and any interrupted append, including rows larger than a block."""
    end = stream.seek(0, os.SEEK_END)
    blocks = []
    separators = 0
    while end and separators < 2:
        size = min(end, 16384)
        end -= size
        stream.seek(end)
        block = stream.read(size)
        blocks.append(block)
        separators += block.count(b"\n")
    parts = b"".join(reversed(blocks)).rsplit(b"\n", 2)
    previous = json.loads(parts[-2]) if len(parts) > 1 else None
    return previous, parts[-1]


def finish_progress(out):
    pending = out / "pending-progress.json"
    if not pending.exists():
        return
    row = json.loads(pending.read_bytes())
    if (out / f"{row['round']}.pt").is_file():
        record = (json.dumps(row) + "\n").encode()
        with (out / "progress.jsonl").open("a+b") as log:
            previous, partial = _journal_tail(log)
            last_round = previous["round"] if previous is not None else 0
            if last_round == row["round"] - 1 and record.startswith(partial):
                # O_APPEND and a single write on the normal path. A retry fills only the missing suffix.
                log.write(record[len(partial):])
            elif previous != row or partial:
                raise ValueError("Inconsistent campaign journal")
            log.flush()
            os.fsync(log.fileno())
    pending.unlink()


def add_checkpoint_option(parser):
    parser.add_argument(
        "--archive-before-prune", action="store_true",
        help="Keep expired checkpoints until the archive collector confirms NAS readback",
    )
    parser.add_argument(
        "--keep-checkpoint", type=int, action="append", default=[], metavar="ROUND",
        help="Permanently retain this local round in addition to milestones (repeatable)",
    )


class CheckpointRetention:
    """Called under the campaign writer lock, only after the new checkpoint and journal commit."""

    recent = 8
    interval = 100

    def __init__(self, out, last, pins=(), *, archive_before_prune=False):
        self.out = out
        archive_mode = out / ".archive-required"
        if archive_before_prune:
            archive_mode.touch()
        self.wait_for_archive = archive_mode.exists()
        # An existing campaign may already have selected historical models outside this directory.
        # Its first managed round is persisted so a restart never sweeps those pre-upgrade artifacts.
        marker = out / ".checkpoint-managed-from"
        if not marker.exists():
            staged = marker.with_suffix(".tmp")
            staged.write_text(f"{last + 1}\n")
            staged.replace(marker)
        first = int(marker.read_text())
        if not 1 <= first <= last + 1:
            raise ValueError("Invalid checkpoint retention boundary")
        for number in pins:
            if number < 1 or (number <= last and not (out / f"{number}.pt").is_file()):
                raise ValueError(f"Cannot pin checkpoint {number}")
            (out / f"{number}.keep").touch()
        self.pending = deque()
        if last >= first:
            for number in sorted(int(p.stem) for p in out.glob("*.pt") if p.stem.isdecimal()):
                if first <= number <= last and self._temporary(number):
                    self.pending.append(number)

    def _temporary(self, number):
        return number != 1 and number % self.interval != 0

    def committed(self, number, *, safe_through=None):
        if self._temporary(number):
            self.pending.append(number)
        through = number - self.recent
        if safe_through is not None:
            through = min(through, safe_through)
        if self.wait_for_archive:
            try:
                verified = int((self.out / ".archive-verified-through").read_text())
            except (OSError, ValueError):
                return  # An unavailable archive delays expiry, never training.
            through = min(through, verified)
        while self.pending and self.pending[0] <= through:
            expired = self.pending.popleft()
            if not (self.out / f"{expired}.keep").exists():
                (self.out / f"{expired}.pt").unlink(missing_ok=True)
