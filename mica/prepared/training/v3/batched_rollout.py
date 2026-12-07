"""Synchronous multi-referee self-play with one owner of all policy tensors.

Each slot owns a referee and each game owns its sampling RNG. Responses are consumed
in slot order, never thread completion order. Both seats retain their complete visible
history, including forced actions, while only real choices become PPO decisions.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from threading import Condition
import time

import torch

from kf_learning.data import Decision, Episode, Trajectory
from kf_learning.protocol import RefereeClient
from v3.batched_features import candidates_from_response, frame_from_event
from v3.batched_inference import BatchedInference
from v3.batched_protocol import PackedRefereeClient, packed_candidates, packed_frame


@dataclass
class Game:
    number: int
    spec: dict
    counters: dict
    generator: torch.Generator
    started: float = field(default_factory=time.monotonic)
    trajectories: list = field(default_factory=lambda: [Trajectory(0), Trajectory(1)])
    last_command: list = field(default_factory=lambda: [-1, -1])
    tensor_bytes: int = 0

    def finish(self, response):
        winner = response.winner if response.terminated and response.winner in (0, 1) else None
        if winner is not None and not response.error and not response.truncated:
            for trajectory in self.trajectories:
                trajectory.reward = 1.0 if trajectory.seat == winner else -1.0
        return Episode(
            trajectories=self.trajectories, winner=winner,
            terminated=response.terminated, truncated=response.truncated,
            error=response.error, fingerprint=response.fingerprint,
            commands=response.metrics.commands, forced=response.metrics.forced,
            wall_seconds=time.monotonic() - self.started, spec=dict(self.spec),
            metrics={f.name: getattr(response.metrics, f.name)
                     for f in response.metrics.DESCRIPTOR.fields},
            stop_reason=response.stop_reason,
        )


class BatchedCollector:
    def __init__(self, node, worker, config, output, workers, feature_reader="standard"):
        if not 1 <= workers <= 32:
            raise ValueError("Require between one and 32 referee slots")
        self.feature_reader = feature_reader
        if feature_reader == "standard":
            self.client_type = RefereeClient
            self.decode_frame = frame_from_event
            self.decode_menu = candidates_from_response
        elif feature_reader == "packed":
            self.client_type = PackedRefereeClient
            self.decode_frame = packed_frame
            self.decode_menu = packed_candidates
        else:
            raise ValueError("Unknown batched feature reader")
        self.node = node
        self.worker = Path(worker)
        self.config = Path(config)
        self.output = Path(output)
        self.workers = workers
        self.clients = []
        self.executor = None
        self.failed = False

    @property
    def metadata(self):
        return self.clients[0].metadata

    @property
    def node_pids(self):
        return [client.process.pid for client in self.clients]

    def __enter__(self):
        if self.executor is not None or self.failed:
            raise RuntimeError("Collector is already open or has failed")
        self.clients = [None] * self.workers
        startup = Condition()
        starting = 0

        def start_client(slot):
            nonlocal starting
            with startup:
                if self.failed:
                    return
                starting += 1
            try:
                # Register before the constructor task finishes, even if submit()
                # or result() in the main thread has already been interrupted.
                self.clients[slot] = self.client_type(
                    self.node, self.worker, self.config, self.output / f"node-{slot}.log", 30,
                )
            finally:
                with startup:
                    starting -= 1
                    startup.notify_all()

        def await_constructors():
            # An interrupted native Thread.join is insufficient proof of completion
            # on Python 3.12. No new constructor starts once rollback sets failed.
            with startup:
                startup.wait_for(lambda: starting == 0)

        self.executor = ThreadPoolExecutor(max_workers=self.workers,
                                           thread_name_prefix="kf-referee")
        try:
            futures = []
            for slot in range(self.workers):
                futures.append(self.executor.submit(start_client, slot))
            for future in futures:
                future.result()
            if any(client.metadata != self.metadata for client in self.clients):
                raise ValueError("Referee identities differ between slots")
        except BaseException as error:
            self._abort(error, await_constructors)
            raise
        return self

    def _abort(self, cause=None, await_constructors=None):
        if self.executor is None:
            return
        self.failed = True
        errors = []

        def cleanup(action, *args, **kwargs):
            # The benchmark wall alarm is one-shot. Retry interrupted operations
            # with their original subprocess/hello deadlines; never spin on a
            # persistently failing operation or suppress the triggering error.
            for _ in range(3):
                try:
                    action(*args, **kwargs)
                    return True
                except (KeyboardInterrupt, TimeoutError) as error:
                    errors.append(error)
                except BaseException as error:
                    errors.append(error)
                    break
            return False

        def wake_reader(client):
            if client.process.poll() is None:
                try:
                    client.process.terminate()
                except ProcessLookupError:
                    pass

        if await_constructors is None:
            # Wake blocked exchanges before joining or closing any pipes.
            for client in self.clients:
                if client is not None:
                    cleanup(wake_reader, client)
        complete = cleanup(self.executor.shutdown, wait=True, cancel_futures=True)
        if await_constructors is not None and not cleanup(await_constructors):
            complete = False
        for client in self.clients:
            if client is not None and not cleanup(client.close, graceful=False):
                complete = False
        if complete:
            self.executor = None
        if errors:
            primary = cause if cause is not None else errors.pop(0)
            for secondary in errors:
                primary.add_note(f"Additional referee cleanup error: {secondary!r}")
            if cause is None:
                raise primary

    def close(self):
        if self.executor is None:
            return
        if self.failed:
            self._abort()
            return
        try:
            futures = [self.executor.submit(client.close) for client in self.clients]
            for future in futures:
                future.result()
            self.executor.shutdown(wait=True)
            self.executor = None
        except BaseException as error:
            self._abort(error)
            raise

    def __exit__(self, error_type, error, traceback):
        if error is not None:
            self._abort(error)
        else:
            self.close()

    @torch.no_grad()
    def collect(self, model, jobs, max_tensor_bytes=48 * 2**20):
        if self.executor is None or self.failed:
            raise RuntimeError("Collector is not available")
        if not jobs or max_tensor_bytes <= 0:
            raise ValueError("A nonempty fixed job schedule and positive tensor cap are required")
        numbers = [number for number, _ in jobs]
        if numbers != sorted(set(numbers)):
            raise ValueError("Game schedule must have unique increasing game numbers")
        try:
            return self._collect(model, jobs, max_tensor_bytes)
        except BaseException:
            self.failed = True
            raise

    def _collect(self, model, jobs, max_tensor_bytes):
        inference = BatchedInference(model)
        memories = model.initial_memory().expand(1, 2 * self.workers, -1).clone()
        slots = [None] * self.workers
        pending = [None] * self.workers
        schedule = iter(jobs)
        results = []
        stats = {
            "scheduler": "fixed-slot-overlap-decode-v2", "feature_reader": self.feature_reader, "rounds": 0,
            "response_wait_s": 0.0, "feature_decode_s": 0.0,
            "policy_and_dispatch_s": 0.0, "finish_s": 0.0,
            "encode_streams": 0, "encoded_frames": 0,
            "choice_batch_histogram": {}, "slot_games": [[] for _ in slots],
            "timing_note": "Wait measures the host waiting for the next completed referee exchange. "
                           "Feature decoding can overlap other referees' work, pipe I/O and wire parsing. "
                           "Policy includes tensor packing, synchronized inference and step submission. "
                           "Times are host wall intervals; referee CPU and GPU kernel time are separate.",
        }

        def start_game(slot):
            job = next(schedule, None)
            if job is None:
                slots[slot] = None
                pending[slot] = None
                return
            number, spec = job
            client = self.clients[slot]
            slots[slot] = Game(number, dict(spec), client.counters(),
                               torch.Generator().manual_seed(spec["policy_seed"]))
            stats["slot_games"][slot].append(number)
            memories[:, 2 * slot:2 * slot + 2].zero_()
            pending[slot] = self.executor.submit(
                client.reset, spec, teacher_labels=False, teacher_seats=(), fast_forward=True
            )

        started = time.perf_counter()
        for slot in range(self.workers):
            start_game(slot)
        while any(future is not None for future in pending):
            stats["rounds"] += 1
            slot_by_future = {future: slot for slot, future in enumerate(pending) if future is not None}
            ready = as_completed(slot_by_future)
            sequences = [[] for _ in range(2 * self.workers)]
            choices = []
            forced_slots = []
            finished = []
            for _ in slot_by_future:
                phase = time.perf_counter()
                future = next(ready)
                stats["response_wait_s"] += time.perf_counter() - phase
                phase = time.perf_counter()
                slot = slot_by_future[future]
                response = future.result()
                game = slots[slot]
                if response.metrics.commands > game.spec["max_commands"]:
                    raise ValueError("Referee command limit exceeded")
                first_command = game.last_command[0] + 1
                if not response.error:
                    command_count = response.metrics.commands - first_command + 1
                    if command_count <= 0 or len(response.events) != 2 * command_count:
                        raise ValueError("Expected both player events for every new command")
                for index, event in enumerate(response.events):
                    seat = event.seat
                    # A failed command may return a partial observation. Only successful
                    # replies can become PPO samples and must contain every ordered pair.
                    if not response.error and (seat != index % 2 or
                            event.command != first_command + index // 2):
                        raise ValueError("Player event pair differs from the referee command order")
                    if seat not in (0, 1) or event.command <= game.last_command[seat]:
                        raise ValueError("Player event chronology is invalid")
                    game.last_command[seat] = event.command
                    frame = self.decode_frame(event, self.metadata)
                    game.tensor_bytes += frame.nbytes
                    if game.tensor_bytes > max_tensor_bytes:
                        raise MemoryError("Episode exceeded the configured compact-tensor budget")
                    game.trajectories[seat].frames.append(frame)
                    sequences[2 * slot + seat].append(frame)
                if response.error or response.terminated or response.truncated:
                    finished.append((slot, response))
                else:
                    seat = response.active_seat
                    if seat not in (0, 1) or not game.trajectories[seat].frames:
                        raise ValueError("Decision lacks a matching player-visible frame")
                    menu = self.decode_menu(response, self.metadata)
                    if not len(menu):
                        raise ValueError("Nonterminal decision has no legal candidate")
                    if len(menu) == 1:
                        forced_slots.append(slot)
                    else:
                        game.tensor_bytes += menu.nbytes
                        if game.tensor_bytes > max_tensor_bytes:
                            raise MemoryError("Decision exceeded the configured compact-tensor budget")
                        choices.append((slot, seat, menu, response.metrics.commands))
                stats["feature_decode_s"] += time.perf_counter() - phase

            # Only decoding follows arrival order. Model inputs, actions and slot
            # refill retain the same order as the original complete-round barrier.
            choices.sort(key=lambda row: row[0])
            forced_slots.sort()
            finished.sort(key=lambda row: row[0])
            stats["encode_streams"] += sum(bool(frames) for frames in sequences)
            stats["encoded_frames"] += sum(len(frames) for frames in sequences)

            phase = time.perf_counter()
            memories = inference.encode(sequences, memories)
            if choices:
                indices = torch.tensor([2 * slot + seat for slot, seat, _, _ in choices],
                                       dtype=torch.long, device=model.device)
                selected = inference.choose(
                    memories.index_select(1, indices), [menu for _, _, menu, _ in choices],
                    [slots[slot].generator for slot, _, _, _ in choices],
                )
                count = str(len(choices))
                histogram = stats["choice_batch_histogram"]
                histogram[count] = histogram.get(count, 0) + 1
                for (slot, seat, menu, command), (chosen, logp, value) in zip(
                    choices, selected, strict=True
                ):
                    trajectory = slots[slot].trajectories[seat]
                    trajectory.decisions.append(Decision(
                        event_index=len(trajectory.frames) - 1, candidates=menu, chosen=chosen,
                        old_log_probability=logp, old_value=value, command=command,
                    ))
                    pending[slot] = self.executor.submit(self.clients[slot].step, chosen)
            elif model.device.type == "cuda":
                # No menu transfer synchronizes an encode-only final/forced round.
                torch.cuda.synchronize(model.device)
            for slot in forced_slots:
                pending[slot] = self.executor.submit(self.clients[slot].step, 0)
            stats["policy_and_dispatch_s"] += time.perf_counter() - phase

            phase = time.perf_counter()
            for slot, response in finished:
                game = slots[slot]
                episode = game.finish(response)
                results.append({
                    "game": game.number, "episode": episode,
                    "transport": {name: value - game.counters[name] for name, value
                                  in self.clients[slot].counters().items()},
                })
                start_game(slot)
            stats["finish_s"] += time.perf_counter() - phase
        stats["wall_s"] = time.perf_counter() - started
        results.sort(key=lambda row: row["game"])
        if [row["game"] for row in results] != [number for number, _ in jobs]:
            raise ValueError("Collected games differ from the fixed schedule")
        return results, stats
