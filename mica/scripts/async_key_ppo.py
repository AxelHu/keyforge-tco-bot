"""Asynchronous whole-game PPO with versioned behavior policies and V-trace corrections.

Actors on one or more BW notebooks communicate through the team's private POSIX mount.
Only the learner writes weights. Completed episodes enter training exactly once.
"""

from collections import deque
import argparse
import fcntl
from concurrent.futures import FIRST_COMPLETED, wait
from functools import partial
import hashlib
import json
import math
import os
import sys
from pathlib import Path
import shutil
import time
import zipfile

import numpy as np
import torch

from deployed_ppo import play_direct_record, play_fixed_record
from game_records import deal_options, from_legacy
from game_records_pb2 import TrajectoryHeader
from fit import (
    Dataset,
    KEY_TRACE_LAMBDA,
    checkpoint,
    key_credit_batch,
    key_gap,
    normalize_advantages,
)
from games import Games, job_spec, read_checkpoint
from campaign_storage import CheckpointRetention, add_checkpoint_option, committed_rows, finish_progress
from policy import board_schema, upgrade_public_actions, public_action_schema
from policy import Adapter
from registered_campaign import read, save
from set_schedule import cross_heavy_pair, training_pair
from ranked_decks import DeckRatings


# A published policy may issue slots from this many batches beyond its own round.
ISSUE_WINDOW = 2


def configure_kl_rate(optimizer, initial_rate, schedule, *, continuing_run):
    for group in optimizer.param_groups:
        saved = group.get("kl_lr_schedule")
        rate = group["lr"]
        if schedule is None:
            if rate != initial_rate:
                raise ValueError("PPO checkpoint learning rate mismatch")
            group.pop("kl_lr_schedule", None)
            continue
        if saved is None:
            if continuing_run or rate != initial_rate:
                raise ValueError("Adaptive PPO checkpoint lacks its initial learning rate or schedule")
        elif saved != schedule:
            raise ValueError("Adaptive PPO learning rate schedule mismatch")
        if not schedule["min_lr"] <= rate <= schedule["max_lr"]:
            raise ValueError("Adaptive PPO checkpoint learning rate out of bounds")
        group["kl_lr_schedule"] = schedule


def adapt_kl_rate(optimizer, kl, schedule):
    """Choose the next round's Adam rate using drift from this learner's round-start policy."""
    if not math.isfinite(kl) or kl < 0:
        raise ValueError("Invalid learner reference KL")
    for group in optimizer.param_groups:
        rate = group["lr"]
        if kl > 2 * schedule["target"]:
            group["lr"] = max(schedule["min_lr"], rate / schedule["factor"])
        elif 0 < kl < schedule["target"] / 2:
            group["lr"] = min(schedule["max_lr"], rate * schedule["factor"])


def traced_targets(values, keys, outcome, rho):
    """PPO applies the current-action ratio. Trace only later actions in its advantage."""
    adv = np.empty_like(values)
    target = np.empty_like(values)
    shaped = values + keys
    next_critic_correction = next_policy_correction = 0.0
    for i in reversed(range(len(values))):
        terminal = i == len(values) - 1
        next_v = outcome if terminal else float(values[i + 1])
        next_shaped = outcome if terminal else float(shaped[i + 1])
        adv[i] = next_shaped - shaped[i] + KEY_TRACE_LAMBDA * next_policy_correction
        next_policy_correction = float(rho[i]) * adv[i]
        next_critic_correction = float(rho[i]) * (
            next_v - values[i] + next_critic_correction
        )
        target[i] = values[i] + next_critic_correction
    return adv, target


def fit_batch(model, optimizer, episodes, credit, round_id):
    ds = Dataset(episodes, False, "cpu", credit_clock="outcome")
    order = np.arange(ds.n)
    with torch.no_grad():
        ref, vals = [], []
        for ix in np.array_split(order, max(1, ds.n // 384)):
            dist, v = ds.distribution(model, ix)
            ref.append(dist.log_prob(ds.chosen[ix]))
            vals.append(v)
        reference = torch.cat(ref)
        values = torch.cat(vals).numpy()
    log_ratio = reference - ds.logp
    if not torch.isfinite(log_ratio).all():
        raise ValueError("Non-finite behavior importance ratio")
    rho = log_ratio.clamp(max=0).exp().numpy()
    advantages, targets = [], []
    offset = 0
    for ep in episodes:
        end = offset + len(ep["choices"])
        states = ep["states"]
        keys = key_gap(states)
        a, v = traced_targets(
            values[offset:end], credit["weight"] * keys, ep["reward"], rho[offset:end]
        )
        advantages.append(a)
        targets.append(v)
        offset = end
    if offset != ds.n:
        raise ValueError("Trace length mismatch")
    advantage = torch.from_numpy(normalize_advantages(np.concatenate(advantages)))
    target = torch.from_numpy(np.concatenate(targets))
    _, new_credit = key_credit_batch(episodes, **credit)
    # IMPACT's clipped target-worker correction, with a fixed pre-update target for both passes.
    worker_correction = (-log_ratio).clamp(max=np.log(2.0)).exp()
    rng = np.random.default_rng(781312 + round_id)
    for epoch in range(2):
        rng.shuffle(order)
        total_kl = 0.0
        for start in range(0, ds.n, 384):
            ix = order[start : start + 384]
            dist, value = ds.distribution(model, ix)
            logp = dist.log_prob(ds.chosen[ix])
            ratio = (
                worker_correction[ix] * (logp - ds.logp[ix]).clamp(-20.0, 20.0).exp()
            )
            objective = torch.minimum(
                ratio * advantage[ix], ratio.clamp(0.84, 1.16) * advantage[ix]
            )
            loss = (
                -objective.mean()
                - 0.003 * dist.entropy().mean()
                + 0.25 * (value - target[ix]).square().mean()
            )
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(
                model.parameters(), 1.0, error_if_nonfinite=True
            )
            optimizer.step()
            dl = (logp - reference[ix]).detach()
            total_kl += len(ix) * float((dl.exp() - 1 - dl).mean())
        if total_kl / ds.n > 0.025:
            break
    return dict(
        key_credit=new_credit,
        mean_trace_ratio=float(rho.mean()),
        mean_abs_behavior_log_ratio=float(log_ratio.abs().mean()),
        reference_kl=total_kl / ds.n,
    )


def store_game(path, row, episodes, version, shard, *, self_play=False, legacy_hash=False, ranked=False):
    if isinstance(row, dict):
        row = from_legacy(row)
    sampled = row.sampled
    seats = 2 if self_play else 1
    if len(sampled) != seats or (self_play and row.teacher_calls):
        raise ValueError("Unexpected learner seats or teacher call")
    resolved = row.winner in (0, 1)
    if len(episodes) != (seats if resolved else 0):
        raise ValueError("Resolved games must contain every learner seat")
    payload = {}
    houses = row.houses if not self_play else 0
    for seat, ep in enumerate(episodes):
        if "teacher" in ep or len(ep["choices"]) != sampled[seat]:
            raise ValueError("Invalid actor trajectory")
        if self_play:
            if ep["reward"] != (1.0 if row.winner == seat else -1.0):
                raise ValueError("Self-play reward has the wrong seat perspective")
            starts = ep["sizes"].cumsum() - ep["sizes"]
            houses += int(np.logical_and.reduceat(ep["actions"][:, 12] == 1, starts).sum())
            payload.update({f"s{seat}_{key}": value for key, value in ep.items()})
        else:
            payload.update(ep)
    if legacy_hash:
        # Resume the archived experiment's schedule identity with the original bytes.
        spec = deal_options(row.spec)
        identity = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    else:
        identity = row.spec.SerializeToString(deterministic=True)
    header = TrajectoryHeader(
        format_version=1, game=row.game, winner=row.winner if resolved else None, houses=houses,
        sampled=sampled, teacher_calls=row.teacher_calls, version=version, shard=shard,
        spec_hash=hashlib.sha256(identity).hexdigest(), self_play=self_play,
        seed=row.spec.seed if row.spec.HasField("seed") else row.spec.policy_seed,
    )
    if ranked:
        header.ranked_deal.CopyFrom(row.spec)
    tmp = path.with_suffix(".part")
    payload["header"] = np.frombuffer(header.SerializeToString(), dtype=np.uint8)
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for name, value in payload.items():
            with archive.open(name + ".npy", "w", force_zip64=True) as field:
                np.lib.format.write_array(field, np.asanyarray(value), allow_pickle=False)
    tmp.replace(path)


def legacy_header(old):
    fields = old.copy()
    sampled = fields.pop("sampled")
    return TrajectoryHeader(format_version=1, sampled=sampled if isinstance(sampled, list) else [sampled], **fields)


def read_header(batch):
    raw = batch["header"]
    if raw.dtype == np.uint8 and raw.ndim == 1:
        header = TrajectoryHeader.FromString(raw.tobytes())
    elif raw.dtype.kind == "U" and raw.ndim == 0:
        header = legacy_header(json.loads(str(raw)))
    else:
        raise ValueError("Unexpected trajectory header representation")
    if not header.IsInitialized() or header.format_version != 1:
        raise ValueError("Invalid or unsupported trajectory header")
    return header


def read_episodes(batch, header, self_play):
    if isinstance(header, dict):
        header = legacy_header(header)
    if header.self_play != self_play:
        raise ValueError("Cannot mix self-play and fixed-opponent trajectories")
    if not self_play:
        if "reward" not in batch:
            return []
        ep = {key: batch[key] for key in batch.files if key != "header"}
        ep["reward"] = float(ep["reward"])
        return [ep]
    if header.teacher_calls or len(header.sampled) != 2:
        raise ValueError("Invalid self-play header")
    if header.winner not in (0, 1):
        if batch.files != ["header"]:
            raise ValueError("Unresolved game contains trajectories")
        return []
    seats = []
    for seat in (0, 1):
        prefix = f"s{seat}_"
        ep = {key[len(prefix):]: batch[key] for key in batch.files if key.startswith(prefix)}
        ep["reward"] = float(ep["reward"])
        if (ep["reward"] != (1.0 if header.winner == seat else -1.0)
            or len(ep["choices"]) != header.sampled[seat]):
            raise ValueError("Wrong reward or sample count in stored self-play seat")
        seats.append(ep)
    return seats


class ShardWindow:
    """Bound outstanding games per actor and retain every version they could still use."""

    def __init__(self, shards, width):
        self.counts = [0] * shards
        self.frontier = [0] * shards
        self.pending = [set() for _ in range(shards)]
        self.width = width
        self.bounds = deque()
        self.safe = 0

    def advance(self, version, slots):
        for slot in slots:
            number, shard = divmod(slot, len(self.counts))
            self.counts[shard] += 1
            self.pending[shard].add(number)
            while self.frontier[shard] in self.pending[shard]:
                self.pending[shard].remove(self.frontier[shard])
                self.frontier[shard] += 1
        self.bounds.append((version, [count + self.width for count in self.counts]))
        while self.bounds and all(f >= b for f, b in zip(self.frontier, self.bounds[0][1])):
            self.safe, _ = self.bounds.popleft()


def trajectory_schema(prophecy):
    actions = public_action_schema()
    return hashlib.sha256(actions + bytes.fromhex(prophecy)).hexdigest() if prophecy else actions.hex()


def actor(a):
    bus = a.bus
    shared_out = bus / "train"
    meta = read(bus / "experiment.json")
    groups = read(a.curriculum)["set_groups"]
    if meta.get("recurrent_history") and not a.full_network:
        raise ValueError("The learner requires raw private histories from all actors")
    if (
        meta.get("self_play", False) != a.self_play
        or meta["curriculum"] != hashlib.sha256(a.curriculum.read_bytes()).hexdigest()
        or a.shards != meta["shards"]
        or a.until != meta.get("until")
    ):
        raise ValueError("Actor and learner use different deck pools or shard counts")
    if meta.get("cross_heavy", False) != a.cross_heavy or meta.get("elastic_shards", False) != a.elastic_shards:
        raise ValueError("Actor and learner use different sampling schedules")
    ranked = DeckRatings(read(a.ranked_roster), groups) if getattr(a, "ranked_roster", None) else None
    if meta.get("ranked_roster") != (hashlib.sha256(a.ranked_roster.read_bytes()).hexdigest() if ranked else None):
        raise ValueError("Ranked roster differs from learner")
    fixed_ratings = getattr(a, "fixed_matchmaking_elo", False)
    if fixed_ratings != meta.get("fixed_matchmaking_elo", False):
        raise ValueError("Actor and learner disagree on matchmaking Elo")
    rating_version = -1
    pair_for_seed = cross_heavy_pair if a.cross_heavy else training_pair
    shards = meta["shards"]
    width = meta["games"]
    prophecy = board_schema(read_checkpoint(a.parent)["contract"])
    ready = bus / ("ready-" + trajectory_schema(prophecy)[:16])
    if meta.get("public_prophecy_board") != prophecy:
        raise ValueError("Actor and learner use different public prophecy observations")
    ready.mkdir(exist_ok=True)
    os.environ.setdefault("KF_TURN_STATS", str(a.out.resolve() / "turn-anomalies"))
    pool = Games(
        bus / "parent.pt",
        a.out,
        a.workers,
        curriculum=a.curriculum,
        reference=a.self_play,
        packed_observations=True,
    )
    fn = partial(play_direct_record, record_history=a.full_network) if a.self_play else partial(
        play_fixed_record, base_actor=bus / "initial.pt", turn_critic=None, directory=a.out
    )
    pending = {}
    serialization_seconds = 0.0
    active_since = time.monotonic()
    try:
        journal = committed_rows(shared_out)
        issued_limit = min((len(journal) + ISSUE_WINDOW) * width, width * meta["rounds"])
        committed = {slot for r in journal for slot in r["slots"]}
        if a.elastic_shards:
            committed_here = sum(i % shards == a.shard for r in journal for i in r["slots"])
            issued_limit = max(issued_limit, (committed_here + width) * shards)
        already_ready = {slot for slot in range(a.shard, issued_limit, shards) if slot not in committed
                         and (ready / f"{slot}.npz").is_file()}
        # Journal first, then remove consumed files: this read order survives a simultaneous commit.
        used = already_ready | committed | {i for r in committed_rows(shared_out) for i in r["slots"]}
        todo = iter(
            i
            for i in range(a.shard, meta["games"] * meta["rounds"], shards)
            if i not in used
        )
        slot = next(todo, None)
        while slot is not None or pending:
            if a.until is not None and time.time() >= a.until:
                break
            published = read(bus / "published.json")
            version = published["round"]
            if ranked and not fixed_ratings and version != rating_version:
                ranked.load_actor_ratings(published["deck_elo"])
                rating_version = version
            limit = ((published["shard_commits"][a.shard] + width) * shards
                     if a.elastic_shards else (version + ISSUE_WINDOW) * width)
            while (
                slot is not None
                and len(pending) < a.workers + 1
                and slot < limit
            ):
                path = shared_out / f"{version}.pt" if version else bus / "initial.pt"
                seed = meta["seed"] + slot
                if ranked:
                    pair, opener = ranked.deal(seed)
                else:
                    pair, opener = pair_for_seed(groups, seed), (seed // 2) % 2
                spec = job_spec(pool.plan, pair, seed, opener, pool.args)
                pending[pool.pool.submit(fn, (slot, spec, path))] = (slot, version)
                slot = next(todo, None)
            if not pending:
                if time.monotonic() - active_since > 420:
                    raise TimeoutError("No learner progress")
                time.sleep(0.25)
                continue
            done, _ = wait(pending, timeout=8, return_when=FIRST_COMPLETED)
            for f in done:
                ix, version = pending.pop(f)
                row, eps = f.result()
                if row.game != ix:
                    raise ValueError("Unexpected game identity")
                serialize_start = time.monotonic()
                store_game(ready / f"{ix}.npz", row, eps, version, a.shard,
                           self_play=a.self_play, legacy_hash="schedule_hash_encoding" not in meta, ranked=ranked is not None)
                serialization_seconds += time.monotonic() - serialize_start
                active_since = time.monotonic()
            if time.monotonic() - active_since > 420:
                raise TimeoutError("No completed actor games")
        save(
            bus / f"actor-{a.shard}-done.json",
            {
                "shard": a.shard,
                "finished": time.time(),
                "serialization_seconds": serialization_seconds,
            },
        )
    finally:
        pool.close()


def available_games(entries, used):
    """A changing shared directory can return a filename more than once per scan."""
    candidates = {}
    for path in entries:
        slot = int(path.stem)
        if slot in candidates or slot in used:
            continue
        try:
            stamp = path.stat().st_mtime_ns
        except FileNotFoundError:
            continue
        candidates[slot] = (stamp, path)
    return [path for _, path in sorted(candidates.values())]


@torch.no_grad()
def scalar_behavior_error(parent, model, ep):
    """Replay the original per-decision actor shapes when packed FP32 replay disagrees."""
    from kf_learning.data import Candidates, Frame
    from policy import LEGACY_MENU_DIM, SEMANTIC_DIM, Policy

    actor = Policy(parent)
    actor.bind_adapter(model)
    actor.greedy_evaluation = True
    previous_threads = torch.get_num_threads()
    torch.set_num_threads(1)
    try:
        token_ends = np.cumsum(ep["frame_sizes"], dtype=np.int64)
        memory = actor.encoder.initial_memory()
        frame_index = action_index = 0
        maximum = 0.0
        for i, last_frame in enumerate(ep["decision_frames"]):
            frames = []
            while frame_index <= last_frame:
                start = token_ends[frame_index - 1] if frame_index else 0
                tokens = ep["frame_tokens"][ep["frame_indices"][start:token_ends[frame_index]]]
                frames.append(Frame(ep["frame_globals"][frame_index], tokens[:, 0].astype(np.int64),
                                    tokens[:, 1].astype(np.int64), np.ascontiguousarray(tokens[:, 2:])))
                frame_index += 1
            _, memory = actor.encoder.encode_frames(frames, memory)
            count = int(ep["sizes"][i])
            raw = ep["actions"][action_index:action_index + count]
            ids = raw[:, -SEMANTIC_DIM - 2:-SEMANTIC_DIM].astype(np.int64)
            menu = Candidates(np.concatenate((raw[:, :LEGACY_MENU_DIM], raw[:, -SEMANTIC_DIM:]), axis=1),
                              ids[:, 0], ids[:, 1])
            state, actions, base, _ = actor.features(frames[-1], memory, menu)
            logits, values = model(torch.from_numpy(state[None]), torch.from_numpy(actions),
                                   torch.from_numpy(base), torch.zeros(count, dtype=torch.long))
            logp = float(logits.log_softmax(0)[int(ep["choices"][i])])
            delta = max(abs(logp - float(ep["old"][i])), abs(float(values[0]) - float(ep["values"][i])))
            if not np.isfinite([logp, float(values[0]), delta]).all():
                raise ValueError("Non-finite scalar behavior replay")
            maximum = max(maximum, delta)
            action_index += count
        return maximum
    finally:
        torch.set_num_threads(previous_threads)


@torch.no_grad()
def behavior_replay_error(parent, train, initial, examples, full_network):
    by_version = {}
    for (version, _seat), ep in examples.items():
        by_version.setdefault(version, []).append(ep)

    maximum = 0.0
    for version, seats in by_version.items():
        source = train / f"{version}.pt" if version else initial
        policy = Adapter.restored(parent["house_head"]["coefficients"], read_checkpoint(source)["adapter"]).eval()
        if full_network:
            from recurrent_ppo import attach_trunk, replay
            if not hasattr(policy, "trunk"):
                from policy import Policy
                attach_trunk(policy, Policy(parent).trunk)
        for ep in seats:
            if full_network:
                logs, values, _ = replay(policy, ep)
                error = float(torch.maximum((logs - torch.as_tensor(ep["old"])).abs().max(),
                                            (values - torch.as_tensor(ep["values"])).abs().max()))
                # Large disagreement always fails. For a near miss, validate the complete
                # episode with the same per-decision shapes and single thread as the actor.
                if 2e-4 < error <= 5e-4:
                    packed_error = error
                    error = scalar_behavior_error(parent, policy, ep)
                    print(f"behavior replay check version={version} packed={packed_error:.9g} scalar={error:.9g}",
                          flush=True)
            else:
                game = Dataset([ep], False, "cpu", credit_clock="outcome")
                dist, _ = game.distribution(policy, np.arange(game.n))
                error = float((dist.log_prob(game.chosen) - game.logp).abs().max())
            if not np.isfinite(error):
                raise ValueError("Non-finite actor/learner behavior mismatch")
            maximum = max(maximum, error)
    return maximum


def learner(a):
    torch.set_num_threads(a.learner_threads)
    torch.manual_seed(90271)
    torch.use_deterministic_algorithms(True)
    bus = a.bus
    bus.mkdir(parents=True, exist_ok=True)
    train = bus / "train"
    train.mkdir(exist_ok=True)
    parent = read_checkpoint(a.parent)
    prophecy = board_schema(parent["contract"])
    ready = bus / ("ready-" + trajectory_schema(prophecy)[:16])
    ready.mkdir(exist_ok=True)

    def digest(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    for name, source in [("parent.pt", a.parent), ("initial.pt", a.actor)]:
        dest = bus / name
        if not dest.exists():
            temp = dest.with_suffix(".tmp")
            shutil.copyfile(source, temp)
            temp.replace(dest)
        if digest(dest) != digest(source):
            raise ValueError("Shared seed mismatch")
    spec = dict(
        shards=a.shards,
        rounds=a.rounds,
        games=a.games,
        seed=a.seed,
        lr=a.lr,
        cap=a.key_credit_cap,
        init=digest(a.actor),
        parent=digest(a.parent),
        curriculum=digest(a.curriculum),
    )
    target_kl = getattr(a, "target_kl", None)
    schedule = None
    if target_kl is not None:
        if not a.full_network or not math.isfinite(target_kl) or not 0 < target_kl < .025:
            raise ValueError("Adaptive KL requires recurrent PPO and a target below its 0.025 early stop")
        schedule = dict(target=target_kl, factor=1.5, min_lr=a.lr / 3, max_lr=a.lr * 3)
        spec["kl_lr_schedule"] = schedule
    if prophecy:
        spec["public_prophecy_board"] = prophecy
        spec["ready_directory"] = ready.name
    ranked = None
    if getattr(a, "fit_round_offset", 0):
        spec["fit_round_offset"] = a.fit_round_offset
    if getattr(a, "fixed_matchmaking_elo", False):
        if not a.ranked_roster:
            raise ValueError("Fixed matchmaking Elo requires a ranked roster")
        spec["fixed_matchmaking_elo"] = True
    if getattr(a, "ranked_roster", None):
        if not a.self_play:
            raise ValueError("Deck Elo requires two self-play seats")
        ranked = DeckRatings(read(a.ranked_roster), read(a.curriculum)["set_groups"])
        spec["ranked_roster"] = digest(a.ranked_roster)
    if a.cross_heavy:
        spec["cross_heavy"] = True
    if a.elastic_shards:
        spec["elastic_shards"] = True
    if a.self_play:
        spec["self_play"] = True
    if a.continue_optimizer:
        spec["continue_optimizer"] = True
    if a.full_network and not a.self_play:
        raise ValueError("End-to-end PPO requires private histories from self-play")
    if a.until is not None:
        spec["until"] = a.until
    experiment = bus / "experiment.json"
    if a.full_network and (not experiment.exists() or "recurrent_history" in read(experiment)):
        spec["recurrent_history"] = 1
    if not experiment.exists() or "schedule_hash_encoding" in read(experiment):
        spec["schedule_hash_encoding"] = "deal-protobuf-v1"
    if experiment.exists() and read(experiment) != spec:
        raise ValueError("Incompatible APPO resume")
    save(bus / "experiment.json", spec)
    finish_progress(train)
    rows = committed_rows(train)
    previous = len(rows)
    if [r["round"] for r in rows] != list(range(1, previous + 1)):
        raise ValueError("Non-contiguous journal")
    last = read_checkpoint(train / f"{previous}.pt" if previous else a.actor)
    model = Adapter.restored(parent["house_head"]["coefficients"], last["adapter"])
    device = getattr(a, "learner_device", "cpu")
    if device == "cuda":
        if not a.full_network:
            raise ValueError("GPU recurrent updates require --full-network")
        os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        model.to(device)
    opt = torch.optim.Adam(model.parameters(), lr=a.lr)
    resume = bool(previous or a.continue_optimizer)
    if resume:
        if last["parent"] != parent["policy_sha256"] or last["stage"] != "ppo":
            raise ValueError("PPO checkpoint parent or stage mismatch")
        if last.get("key_credit", {}).get("cap") != a.key_credit_cap:
            raise ValueError("PPO checkpoint has different key credit calibration")
        opt.load_state_dict(last["optimizer"])
    configure_kl_rate(opt, a.lr, schedule, continuing_run=bool(previous))
    upgrade_public_actions(model, opt)
    if a.full_network and not hasattr(model, "trunk"):
        from policy import Policy
        from recurrent_ppo import attach_trunk
        attach_trunk(model, Policy(parent).trunk.to(device))
        opt.param_groups[0]["params"].extend(model.trunk.parameters())
    if hasattr(model, "trunk") and not a.full_network:
        raise ValueError("An end-to-end checkpoint must continue with --full-network")
    credit = dict(
        cap=a.key_credit_cap,
        weight=last["key_credit"]["next_weight"] if resume else a.key_credit_cap,
    )
    used = {i for r in rows for i in r["slots"]}
    if len(used) != previous * a.games or any(len(r["slots"]) != a.games for r in rows):
        raise ValueError("Committed APPO journal contains missing or duplicate games")
    starting_round = read_checkpoint(a.actor)["round"] if a.continue_optimizer else 0
    starting_round += getattr(a, "fit_round_offset", 0)
    if not (bus / "started.json").exists():
        save(bus / "started.json", {"unix": time.time()})
    if ranked:
        # Publication is off-host. An unavailable observer cannot stall a training update.
        from mica_observation_source import announce
        try:
            announce(a, bus, starting_round, spec)
        except (OSError, ValueError, KeyError) as exc:
            print(f"Mica observation registration failed: {exc}", file=sys.stderr, flush=True)
    for path in ready.glob("*.npz"):
        if int(path.stem) in used:
            path.unlink(missing_ok=True)
    window = ShardWindow(a.shards, a.games) if a.elastic_shards else None
    if window:
        for row in rows:
            window.advance(row["round"], row["slots"])

    if ranked:
        for row in rows:
            ranked.update(row["deck_results"])

    def publish(version):
        info = {"round": version}
        if ranked:
            info["deck_elo"] = ranked.ratings_for_actor()
        if window:
            info["shard_commits"] = window.counts
        save(bus / "published.json", info)

    publish(previous)
    retention = CheckpointRetention(
        train, previous, getattr(a, "keep_checkpoint", ()),
        archive_before_prune=getattr(a, "archive_before_prune", False),
    )
    first_uncommitted = 0
    from concurrent.futures import ThreadPoolExecutor
    reader = ThreadPoolExecutor(max_workers=1) if a.full_network and a.learner_device == "cuda" else None
    preloaded = {}

    def load_game(path):
        with np.load(path, allow_pickle=False) as batch:
            header = read_header(batch)
            return header, list(read_episodes(batch, header, a.self_play))

    check_rounds = getattr(a, "behavior_check_rounds", None)
    last_round = previous
    for k in range(previous + 1, a.rounds + 1):
        if a.until is not None and time.time() >= a.until:
            break
        final_slots = sorted(set(range(a.games * a.rounds)) - used) if k == a.rounds else ()
        since = time.monotonic()
        while True:
            # Some shared mounts lag on readdir after rename. The final slots are known exactly.
            entries = (ready / f"{i}.npz" for i in final_slots) if final_slots else ready.glob("*.npz")
            paths = available_games(entries, used)
            if len(paths) >= a.games or (
                a.until is not None and time.time() >= a.until
            ):
                break
            if time.monotonic() - since > 420:
                raise TimeoutError("Timed out waiting for actor shards")
            time.sleep(0.15)
        if len(paths) < a.games:
            break
        ready_count = len(paths)
        paths = paths[: a.games]
        wire_bytes = sum(p.stat().st_size for p in paths)
        episodes = []
        headers = []
        lags = []
        behavior_examples = {} if check_rounds and check_rounds[0] <= k <= check_rounds[1] else None
        fits = time.monotonic()
        batch_slots = set()
        for path in paths:
            staged = preloaded.pop(path, None)
            h, seats = staged.result() if staged is not None else load_game(path)
            headers.append(h)
            if (
                h.game != int(path.stem)
                or h.game in used
                or h.game in batch_slots
                or h.shard != h.game % a.shards
                or not 0 <= h.version <= k - 1
            ):
                raise ValueError("Duplicate or future game")
            batch_slots.add(h.game)
            lags.append(k - 1 - h.version)
            for seat, ep in enumerate(seats):
                if a.full_network and "frame_sizes" not in ep:
                    raise ValueError("A full-network update needs raw frames for both seats")
                episodes.append(ep)
                if behavior_examples is not None:
                    behavior_examples.setdefault((h.version, seat), ep)
        completed = sum(h.winner in (0, 1) for h in headers)
        seats_per_game = 2 if a.self_play else 1
        if completed < a.games * 0.8 or len(episodes) != seats_per_game * completed:
            raise ValueError("Too few resolved games or missing learner trajectories")
        read_seconds = time.monotonic() - fits
        # Decode immutable trajectories in the background. Batch selection and validation
        # still use the original queue order, journal, and per-game identity checks.
        if reader is not None:
            upcoming = available_games(ready.glob("*.npz"), used | batch_slots)[:a.games]
            keep = set(upcoming)
            for stale in preloaded.keys() - keep:
                preloaded.pop(stale).cancel()
            for candidate in upcoming:
                if candidate not in preloaded:
                    preloaded[candidate] = reader.submit(load_game, candidate)
        maximum_error = None
        check_seconds = 0.0
        if behavior_examples is not None:
            check_started = time.monotonic()
            maximum_error = behavior_replay_error(parent, train, bus / "initial.pt", behavior_examples, a.full_network)
            if maximum_error > 2e-4:
                raise ValueError(f"Actor/learner behavior mismatch {maximum_error}")
            check_seconds = time.monotonic() - check_started
        update_started = time.monotonic()
        if a.full_network:
            from recurrent_ppo import fit_recurrent
            update = fit_recurrent(model, opt, episodes, credit, starting_round + k, traced_targets,
                                   replay_seats=getattr(a, "replay_seats", 4))
        else:
            update = fit_batch(model, opt, episodes, credit, starting_round + k)
        if schedule is not None:
            update["learning_rate"] = opt.param_groups[0]["lr"]
            adapt_kl_rate(opt, update["reference_kl"], schedule)
            update["next_learning_rate"] = opt.param_groups[0]["lr"]
        update_seconds = time.monotonic() - update_started
        slots = [h.game for h in headers]
        row = dict(
            round=k,
            learner_threads=torch.get_num_threads(),
            games=len(headers),
            completed=completed,
            episodes=len(episodes),
            **({"opponent": "current-policy-self-play", "seat_decisions": [
                sum(h.sampled[seat] for h in headers if h.winner in (0, 1)) for seat in (0, 1)
            ]} if a.self_play else {}),
            decisions=sum(len(e["choices"]) for e in episodes),
            trained_house_decisions=sum(
                h.houses for h in headers if h.winner in (0, 1)
            ),
            planned=0,
            followed=0,
            decision_mode="actor",
            wins=sum(h.winner == 0 for h in headers),
            slots=slots,
            schedule_hashes=[h.spec_hash for h in headers],
            max_behavior_error=maximum_error,
            behavior_check_seconds=check_seconds,
            ppo_update_seconds=update_seconds,
            teacher_calls=sum(h.teacher_calls for h in headers),
            shard_counts={
                str(s): sum(h.shard == s for h in headers) for s in range(a.shards)
            },
            wire_bytes=wire_bytes,
            public_action_schema=public_action_schema().hex(),
            **({"public_prophecy_board": prophecy} if prophecy else {}),
            ready_at_start=ready_count,
            read_seconds=read_seconds,
            lag_max=max(lags),
            lagged_games=sum(v > 0 for v in lags),
            mean_lag=float(np.mean(lags)),
            fit_seconds=time.monotonic() - fits,
            rollout_seconds=fits - since,
            **update,
        )
        if ranked:
            matches = []
            for h in headers:
                deal = h.ranked_deal
                if (len(deal.deck_indices) != 2 or
                        hashlib.sha256(deal.SerializeToString(deterministic=True)).hexdigest() != h.spec_hash):
                    raise ValueError("Ranked deal does not match collected trajectory")
                matches.append([*deal.deck_indices, deal.first_player, h.winner])
            row["deck_results"] = matches
            row["ended_at"] = time.time()
        save(train / "pending-progress.json", row)
        checkpoint(
            train / f"{k}.pt",
            model,
            opt,
            parent["policy_sha256"],
            k,
            "ppo",
            key_credit=update["key_credit"],
        )
        finish_progress(train)
        if window:
            window.advance(k, slots)
        if ranked:
            ranked.update(matches)
        publish(k)
        last_round = k
        used.update(slots)
        while first_uncommitted in used:
            first_uncommitted += 1
        # Actors using version v can only issue slots below (v + ISSUE_WINDOW) * games.
        # Even a very late game can still need its original weights for behavior replay.
        retention.committed(k, safe_through=window.safe if window else first_uncommitted // a.games - ISSUE_WINDOW)
        for path in paths:
            path.unlink()
        credit["weight"] = update["key_credit"]["next_weight"]
        print(
            json.dumps(
                {i: v for i, v in row.items() if i not in ("slots", "schedule_hashes", "deck_results")}
            ),
            flush=True,
        )
    if last_round == a.rounds and used != set(range(a.games * a.rounds)):
        raise ValueError("APPO did not consume the registered deal set")
    a.out.mkdir(parents=True, exist_ok=True)
    if len(used) != last_round * a.games:
        raise ValueError("APPO journal game count mismatch")
    if last_round:
        for file in [train / f"{last_round}.pt", train / "progress.jsonl"]:
            shutil.copyfile(file, a.out / file.name)
    save(
        a.out / "timing.json",
        dict(
            start=read(bus / "started.json")["unix"], end=time.time(), round=last_round
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("parent", "actor", "curriculum", "out"):
        p.add_argument(name, type=Path)
    p.add_argument(
        "--bus",
        type=Path,
        required=True,
        help="Private POSIX directory mounted by all actors and the learner",
    )
    p.add_argument("--continue-optimizer", action="store_true", help="Resume Adam and key credit from the starting PPO checkpoint")
    p.add_argument("--full-network", action="store_true", help="Collect both private frame sequences and train the active trunk and adapter jointly")
    p.add_argument("--self-play", action="store_true", help="Train both seats of the same versioned actor")
    p.add_argument("--learner-device", choices=("cpu", "cuda"), default="cpu",
                   help="Recurrent PPO update device. Actors and independent behavior checks run on CPU.")
    p.add_argument("--replay-seats", type=int, default=4,
                   help="Independent seat histories per GPU replay. Adam steps retain the original decision groups.")
    p.add_argument("--behavior-check-rounds", nargs=2, type=int, metavar=("FIRST", "LAST"),
                   help="Replay the collecting policy only during these inclusive local learner rounds. Default: off.")
    p.add_argument("--learner-threads", type=int, default=2, help="CPU threads for the learner update")
    p.add_argument("--shards", type=int, default=2)
    p.add_argument("--shard", type=int)
    p.add_argument("--elastic-shards", action="store_true", help="Give actors independent outstanding-game windows")
    p.add_argument("--fit-round-offset", type=int, default=0)
    p.add_argument("--fixed-matchmaking-elo", action="store_true",
                   help="Pair decks using the initial Elo snapshot while tracking live results for each branch")
    p.add_argument("--ranked-roster", type=Path, help="SAS metadata for online self-play deck Elo")
    p.add_argument("--cross-heavy", action="store_true", help="Schedule three cross-set games for every same-set game")
    p.add_argument("--workers", type=int, default=13)
    p.add_argument("--games", type=int, default=112)
    p.add_argument("--rounds", type=int, default=64)
    p.add_argument(
        "--until",
        type=int,
        help="Unix time to finish at the last complete learner batch",
    )
    p.add_argument("--seed", type=int, default=4301250000)
    p.add_argument("--lr", type=float, default=0.00008)
    p.add_argument("--target-kl", type=float, help="Adapt Adam once per recurrent PPO round to this learner reference KL")
    p.add_argument("--key-credit-cap", type=float, default=0.1)
    add_checkpoint_option(p)
    a = p.parse_args()
    if (
        min(a.shards, a.workers, a.games, a.rounds, a.learner_threads) <= 0
        or (a.until is not None and a.until <= 0)
        or a.lr <= 0
        or not 0 <= a.key_credit_cap <= 1
    ):
        p.error("Positive budgets and a key credit cap in [0,1] are required")
    if a.behavior_check_rounds:
        first, last = a.behavior_check_rounds
        if not 1 <= first <= last <= a.rounds:
            p.error("Behavior check rounds must satisfy 1 <= FIRST <= LAST <= --rounds")
    if a.shard is not None and a.shard not in range(a.shards):
        p.error("Invalid shard")
    a.bus.mkdir(parents=True, exist_ok=True)
    role = "learner" if a.shard is None else f"actor-{a.shard}"
    with (a.bus / (role + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if a.shard is None:
            learner(a)
        else:
            a.out.mkdir(parents=True, exist_ok=True)
            actor(a)
