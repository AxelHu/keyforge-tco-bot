"""Stream fixed-opponent rollouts, retaining only the learner's decision inputs."""

from concurrent.futures import ProcessPoolExecutor
from functools import partial
from hashlib import sha256
import json
import multiprocessing as mp
from multiprocessing.util import Finalize
import os
from pathlib import Path
import random
import time
import tempfile
from types import SimpleNamespace
from policy import public_action_schema, SEMANTIC_DIM, Adapter, PREPARED, Policy, model_tensor_hash, np, torch
from game_records import GameRecord, set_contexts, store_house_change, write_records
from kf_learning.protocol import RefereeClient
from kf_learning.rollout import candidates_from_response, frame_from_event
from train import configure_torch, file_hash, job_spec, read_plan
from v3.cloud_pilot import validation_jobs
from v3.cloud.calibrate import host_limits


observation_decoders = frame_from_event, candidates_from_response


class CardExposure:
    """Record hand and play coverage from each acting player's own observation."""

    def __init__(self, track_contexts):
        self.track_contexts = track_contexts
        self.in_hand, self.played, self.delegated_plays = set(), set(), set()
        self.contexts = {}

    def observe(self, frame, menu, choice, learn):
        # The frozen observation encoder uses zone 1 for the learner's
        # hand and action feature 13 for play. Zone 22+ deck lists
        # and historical revelations must not count as actual exposure.
        self.in_hand.update(frame.card_ids[frame.zones == 1].tolist())
        if self.track_contexts:
            offers = set(menu.source_ids[menu.values[:, 13] == 1].tolist()) - {0}
            if offers:
                own_keys = round(float(frame.globals[26]) * 3)
                enemy_keys = round(float(frame.globals[36]) * 3)
                friendly = int(np.count_nonzero(frame.zones == 3))
                enemy = int(np.count_nonzero(frame.zones == 8))
                board = 1 + (friendly > enemy) - (friendly < enemy)
                bit = 1 << (9 * board + 3 * own_keys + enemy_keys)
                for card_id in offers:
                    masks = self.contexts.setdefault(card_id, [0, 0, 0])
                    masks[0] |= bit
                    masks[1] |= bit
                chosen = int(menu.source_ids[choice])
                if menu.values[choice, 13] == 1 and chosen in offers:
                    self.contexts[chosen][2] |= bit
        if menu.values[choice, 13] == 1 and menu.source_ids[choice] > 0:
            card = int(menu.source_ids[choice])
            self.played.add(card)
            if learn:
                self.delegated_plays.add(card)

    def write_record(self, row):
        cards = row.learner_cards
        cards.SetInParent()
        cards.hand.extend(sorted(self.in_hand))
        cards.play.extend(sorted(self.played))
        cards.delegated_play.extend(sorted(self.delegated_plays))
        if self.track_contexts:
            set_contexts(row, self.contexts)

    def write(self, row):
        row["learner_cards"] = dict(
            hand=sorted(self.in_hand), play=sorted(self.played),
            delegated_play=sorted(self.delegated_plays),
        )
        if self.track_contexts:
            row["play_contexts"] = self.contexts


def rollout_workers(limits=None):
    if limits is None:
        limits = host_limits()
    memory_slots = int((limits["available_gib"] - 3) / 1.9)
    return max(1, min(24, round(0.85 * limits["cores"]), memory_slots))


def read_checkpoint(path):
    return torch.load(path, map_location="cpu", weights_only=True)


def initialization(
    parent,
    output,
    reference,
    compare_adapter,
    turn_guidance=False,
    public_preview=False,
    curriculum=None,
    qualified_bindings=False,
    qualified_opponent=False,
    packed_observations=False,
):
    global policy, client, revision, two_seats, comparison, observation_decoders
    two_seats = reference
    ck = read_checkpoint(parent)
    configure_torch(42813, 1, "cpu")
    torch.set_num_interop_threads(1)
    policy = Policy(ck)
    revision = None
    comparison = None
    if compare_adapter is not None:
        other = read_checkpoint(compare_adapter)
        if (
            other["parent"] != policy.parent_hash
            or model_tensor_hash(other["adapter"]) != other["adapter_sha256"]
        ):
            raise ValueError("Comparison policy identity mismatch")
        comparison = Adapter.restored(policy.coefficients, other["adapter"]).eval()
    worker = (
        PREPARED / "training/v3/batched_node/encoding_worker.mjs"
        if reference
        else Path(__file__).with_name("teacher_worker.mjs")
    )
    os.environ.pop("KF_RANK_LABEL_FILE", None)
    if turn_guidance and os.getenv("KF_RANKED_GUIDANCE") == "1":
        os.environ["KF_RANK_LABEL_FILE"] = str(
            output.resolve() / f"rank-{os.getpid()}.tmp.json"
        )
    os.environ.pop("KF_TURN_GUIDE_LOG", None)
    if turn_guidance:
        os.environ["KF_TURN_GUIDE_LOG"] = str(
            output.resolve() / f"guide-{os.getpid()}.jsonl"
        )
    os.environ.pop("KF_PUBLIC_PREVIEW", None)
    preview_dir = None
    os.environ.pop("KF_PUBLIC_REGISTRATION", None)
    if public_preview:
        shm = Path("/dev/shm")
        preview_dir = tempfile.TemporaryDirectory(
            prefix="kf-plan-", dir=shm if shm.is_dir() else None
        )
        os.environ["KF_PUBLIC_PREVIEW"] = str(
            Path(preview_dir.name) / "observation.json"
        )
        if public_preview == "registered":
            os.environ["KF_PUBLIC_REGISTRATION"] = str(
                Path(preview_dir.name) / "registration.json"
            )
    referee_config = PREPARED / "config.json"
    expected = dict(policy.contract["environment"])
    if curriculum is not None:
        manifest = json.loads(curriculum.read_text())
        # The public referee omits the unused HTTP server. Accept its exact
        # inventory for this checkpoint family; all retained files are verified.
        if expected["source_id"] == "1e36610554be5826d708de0f7526dde2c10aefb868196fca5a8c1773eb9f0820" and manifest["source_id"] == "7faf44fb0fe0d081aa2030bd42a7c72fe83780a4fb836f4e7ecf434fcb529682":
            expected["source_id"] = manifest["source_id"]
        original_config = json.loads(referee_config.read_text())
        referee_config = curriculum.with_name("config.json")
        expanded_config = json.loads(referee_config.read_text())
        if (
            manifest["schema"]
            not in ("kf-cota-curriculum-v1", "kf-all-sets-curriculum-v1")
            or manifest["base_pool_hash"] != expected["pool_hash"]
            or manifest["source_id"] != expected["source_id"]
            or expanded_config
            != dict(original_config, pool_path=expanded_config["pool_path"])
            or file_hash(Path(expanded_config["pool_path"])) != manifest["pool_hash"]
        ):
            raise ValueError(
                "Expanded referee does not match the frozen engine and deck manifest"
            )
        expected.update(
            pool_hash=manifest["pool_hash"], runtime_id=manifest["runtime_id"]
        )
    if qualified_bindings and not turn_guidance:
        raise ValueError("The physical-binding correction is for guidance only")
    os.environ.pop("KF_OPPONENT_BINDINGS", None)
    if qualified_opponent:
        if reference or turn_guidance or qualified_bindings:
            raise ValueError(
                "The corrected opponent runs only in unlabeled fixed-opponent training"
            )
        os.environ["KF_OPPONENT_BINDINGS"] = "1"
    entry = (
        worker.with_name("turn_guide.mjs")
        if qualified_bindings or qualified_opponent
        else worker
    )
    if reference and public_preview:
        entry = Path(__file__).with_name("self_play_preview.mjs")
    if packed_observations and (turn_guidance or public_preview or qualified_bindings or qualified_opponent):
        raise ValueError("Packed observations require direct neural play")
    client_type = RefereeClient
    observation_decoders = frame_from_event, candidates_from_response
    if packed_observations:
        from v3.batched_protocol import PackedRefereeClient, packed_candidates, packed_frame

        client_type = PackedRefereeClient
        observation_decoders = packed_frame, packed_candidates
    os.environ["KF_BASE_REFEREE"] = str(entry.resolve())
    entry = Path(__file__).with_name("semantic-worker.mjs")
    expected["action_dim"] += SEMANTIC_DIM
    expected["encoder_version"] += "/public-action-v1"
    expected["encoder_hash"] = sha256(
        (expected["encoder_hash"] + "/" + public_action_schema().hex()).encode()
    ).hexdigest()
    os.environ.pop("KF_PROPHECY_BOARD_SCHEMA", None)
    if policy.prophecy_schema:
        os.environ["KF_PROPHECY_BOARD_SCHEMA"] = policy.prophecy_schema
        expected["encoder_hash"] = sha256((expected["encoder_hash"] + "/" + policy.prophecy_schema).encode()).hexdigest()
        expected["encoder_version"] += "/public-prophecy-v1"
    os.environ.pop("KF_DECISION_CONTEXT_SCHEMA", None)
    context = policy.contract.get("decision_context")
    if context:
        from decision_context import CARD_EXTENSION
        os.environ["KF_DECISION_CONTEXT_SCHEMA"] = context
        expected["card_dim"] += CARD_EXTENSION
        expected["encoder_version"] += "/decision-context-v1"
        expected["encoder_hash"] = sha256((expected["encoder_hash"] + "/" + context).encode()).hexdigest()
    client = client_type(
        str(PREPARED / "bin/node"),
        entry,
        referee_config,
        output / f"referee-{os.getpid()}.log",
        timeout=240 if turn_guidance else 90,
    )
    if preview_dir is not None:
        client.preview_directory = preview_dir
        Finalize(client, preview_dir.cleanup, exitpriority=3)
    code = sha256(
        worker.read_bytes()
        + (
            worker.with_name("turn_guide.mjs").read_bytes()
            if turn_guidance or qualified_opponent
            else b""
        )
        + (b"opponent-bindings" if qualified_opponent else b"")
        + (
            b"ranked-labels"
            if os.getenv("KF_RANK_LABEL_FILE")
            else b"direct-labels"
            if turn_guidance and os.getenv("KF_OUTCOME_LABELS") == "1"
            else b""
        )
    ).hexdigest()
    for key in () if reference else ("source_id", "runtime_id"):
        value = json.dumps(
            ["kf-v3-teacher-seat0-v1", expected[key], code], separators=(",", ":")
        ).encode()
        expected[key] = sha256(value).hexdigest()
    if client.metadata != expected:
        raise ValueError(
            "Referee identity does not match the frozen parent plus the seat-zero worker"
        )
    Finalize(client, client.close, exitpriority=10)


def load_adapter(path):
    global revision
    if path == revision:
        return
    ck = read_checkpoint(path)
    if (
        model_tensor_hash(ck["adapter"]) != ck["adapter_sha256"]
        or ck["parent"] != policy.parent_hash
    ):
        raise ValueError("Adapter or parent hash mismatch")
    policy.bind_adapter(Adapter.restored(policy.coefficients, ck["adapter"]))
    revision = path


def decision_digest(state, actions, base):
    fingerprint = sha256()
    for tensor in (state, actions, base):
        fingerprint.update(tensor.tobytes())
    return fingerprint.hexdigest()


@torch.inference_mode()
def play(
    job,
    *,
    omit_ppo_timeouts=False,
    collect_turn_values=False,
    allow_eval_caps=False,
    allow_demo_caps=False,
    intervention=None,
    allow_effect_budget=False,
    record_summary=False,
):
    index, spec, adapter, mode = job
    policy.greedy_evaluation = (
        mode == "evaluate" and os.getenv("KF_GREEDY_EVALUATION") == "1"
    )
    original = adapter is None
    if not original:
        load_adapter(adapter)
    labels = mode in ("demonstrate", "replay")
    if (intervention is not None) != (mode == "replay"):
        raise ValueError("Single-action interventions require replay mode")
    applied = False
    decode_frame, decode_menu = observation_decoders
    training = mode in ("ppo", "demonstrate")
    generator = torch.Generator().manual_seed(spec["policy_seed"])
    hidden = policy.trunk.initial_memory()
    other_hidden = policy.trunk.initial_memory() if two_seats else None
    requests_start = client.requests
    received_start = client.received_bytes
    start = time.monotonic()
    response = client.reset(
        spec,
        teacher_labels=True,
        fast_forward=True,
        teacher_seats=(0, 1) if labels else (1,),
    )
    states = []
    actions = []
    old_scores = []
    sizes = []
    choices = []
    logps = []
    values = []
    teacher = []
    decisions = houses = 0
    house_parent_flips = house_comparison_flips = 0
    comparison_shift = 0.0
    largest_house_change = None
    correction_sq = 0.0
    last_command = -1
    previous_turn = None
    previous_active = False
    turn_features = []
    if collect_turn_values:
        from turn_value import public_leaf

        leaf_features = (
            collect_turn_values if callable(collect_turn_values) else public_leaf
        )
    while not response.terminated and not response.truncated and not response.error:
        assert len(response.candidates) > 1
        frames = []
        other_frames = []
        for event in response.events:
            if two_seats and event.seat == 1:
                other_frames.append(decode_frame(event, client.metadata))
                continue
            if event.seat != 0 or event.command != last_command + 1:
                raise ValueError("Invalid learner frame chronology")
            last_command = event.command
            frames.append(decode_frame(event, client.metadata))
        if not frames:
            raise ValueError("Missing current learner frame")
        if collect_turn_values:
            for frame in frames:
                turn = round(float(frame.globals[7]) * 60)
                active = bool(frame.globals[8])
                if previous_active and not active and previous_turn != turn:
                    turn_features.append(leaf_features(frame))
                previous_turn, previous_active = turn, active
        _, hidden = policy.encoder.encode_frames(frames, hidden)
        if other_frames:
            _, other_hidden = policy.encoder.encode_frames(other_frames, other_hidden)
        menu = decode_menu(response, client.metadata)
        if response.active_seat == 1:
            assert two_seats and 0 <= response.teacher_index < len(menu)
            response = client.step(response.teacher_index)
            continue
        if not labels and response.teacher_index != -1:
            raise ValueError("Learner received a teacher label during an unguided game")
        chosen, logp, value, state, features, base, is_house = policy.decision(
            frames[-1], hidden, menu, generator, original
        )
        if intervention is not None and decisions == intervention["step"]:
            digest = decision_digest(state, features, base)
            if (digest, chosen, response.teacher_index) != (
                intervention["digest"],
                intervention["chosen"],
                intervention["teacher"],
            ):
                raise ValueError(
                    "Replay diverged before the single-action intervention"
                )
            chosen = intervention["teacher"]
            applied = True
        decisions += 1
        if is_house:
            houses += 1
            if not original:
                parent = features[:, policy.adapter.house_counts] @ policy.coefficients
                parent_logp = parent[chosen] - np.logaddexp.reduce(parent)
                correction_sq += (logp - parent_logp) ** 2
        if comparison is not None and is_house:
            args = (
                torch.from_numpy(state[None]),
                torch.from_numpy(features),
                torch.from_numpy(base),
                torch.zeros(len(menu), dtype=torch.long),
            )
            final_probs = policy.adapter(*args)[0].softmax(0)
            other_features = policy.features(frames[-1], hidden, menu, comparison)[1]
            other_probs = comparison(
                args[0], torch.from_numpy(other_features), *args[2:]
            )[0].softmax(0)
            house_parent_flips += int(
                int(final_probs.argmax())
                != int((features[:, policy.adapter.house_counts] @ policy.coefficients).argmax())
            )
            house_comparison_flips += int(
                int(other_probs.argmax()) != int(final_probs.argmax())
            )
            distance = float((final_probs - other_probs).abs().sum() / 2)
            comparison_shift += distance
            if int(other_probs.argmax()) != int(final_probs.argmax()) and (
                largest_house_change is None
                or distance > largest_house_change["distance"]
            ):
                globals_ = frames[-1].globals
                largest_house_change = dict(
                    command=last_command,
                    turn=round(float(globals_[7]) * 60),
                    own_keys=round(float(globals_[26]) * 3),
                    enemy_keys=round(float(globals_[36]) * 3),
                    houses=menu.values[:, 22:37].argmax(1).tolist(),
                    resources=features[:, policy.adapter.house_counts].astype(int).tolist(),
                    before=other_probs.tolist(),
                    after=final_probs.tolist(),
                    chosen=chosen,
                    distance=distance,
                )

        if training:
            states.append(state)
            actions.append(features)
            old_scores.append(base)
            sizes.append(len(menu))
            choices.append(chosen)
            logps.append(logp)
            values.append(value)
            if labels:
                if not 0 <= response.teacher_index < len(menu):
                    raise ValueError("Missing demonstration label")
                teacher.append(response.teacher_index)
        response = client.step(chosen)
    # Capped rollouts have no terminal win/loss target. Keep their evidence
    # while allowing other naturally completed PPO games in the batch to train.
    capped = (
        (
            (omit_ppo_timeouts and mode == "ppo")
            or (allow_eval_caps and mode == "evaluate")
            or (allow_demo_caps and labels)
        )
        and not response.error
        and response.truncated
        and not response.terminated
        and response.winner == -1
        and response.stop_reason in ("command-limit", "turn-limit")
    )
    refused = allow_effect_budget and "Effect budget exceeded" in response.error
    if (
        not capped
        and not refused
        and (
            response.error
            or response.truncated
            or not response.terminated
            or response.winner not in (0, 1)
        )
    ):
        raise ValueError(
            f"Unusable game {index}, seed {spec['seed']}: {response.stop_reason}, {response.error}"
        )
    result = (GameRecord if record_summary else dict)(
        game=index,
        spec=spec,
        winner=None if capped or refused else int(response.winner),
        fingerprint=response.fingerprint,
        decisions=[decisions] if record_summary else decisions,
        commands=response.metrics.commands,
        houses=houses,
        received_bytes=client.received_bytes - received_start,
        requests=client.requests - requests_start,
        teacher_calls=int(response.metrics.teacher_calls),
        house_logp_change_sq=correction_sq,
        worker_seconds=time.monotonic() - start,
    )
    if intervention is not None and not applied:
        raise ValueError("Replay failed to reach intervention")
    if refused:
        if record_summary:
            result.stop_reason, result.error = "referee-unresolved", response.error
        else:
            result.update(stop_reason="referee-unresolved", error=response.error)
        return result, None
    if capped:
        if record_summary:
            result.stop_reason = response.stop_reason
        else:
            result["stop_reason"] = response.stop_reason
        return result, None
    if comparison is not None:
        if record_summary:
            result.house_parent_flips = house_parent_flips
            result.house_comparison_flips = house_comparison_flips
            result.house_comparison_total_variation = comparison_shift
            if largest_house_change is not None:
                store_house_change(result, largest_house_change)
        else:
            result.update(
                house_parent_flips=house_parent_flips,
                house_comparison_flips=house_comparison_flips,
                house_comparison_total_variation=comparison_shift,
                largest_house_change=largest_house_change,
            )
    batch = None
    if training:
        batch = dict(
            states=np.stack(states),
            actions=np.concatenate(actions),
            base=np.concatenate(old_scores),
            sizes=np.array(sizes),
            choices=np.array(choices),
            old=np.array(logps, np.float32),
            values=np.array(values, np.float32),
            reward=1.0 if response.winner == 0 else -1.0,
        )
        if labels:
            batch["teacher"] = np.array(teacher)
    if collect_turn_values:
        if batch is None:
            batch = {}
        width = len(turn_features[0]) if turn_features else 154
        batch["turn_features"] = np.asarray(turn_features, np.float32).reshape(
            -1, width
        )
    return result, batch


def evaluation_specs(plan, decks, args, seed, count, balance_openers=False):
    if count % 2:
        raise ValueError("Evaluation requires paired games")
    cycle = len(decks) * (len(decks) - 1) // 2
    if not cycle:
        raise ValueError("At least two evaluation decks are required")
    args.validation_pairs = count // 2
    schedule = validation_jobs(args, plan, decks, job_spec)
    specs = []
    for i, original in schedule:
        # The historical schedule repeats after six matchups, so a particular
        # deck always opens a given matchup. Alternate its opener on each pass.
        swap = (i // 2 // cycle) % 2 if balance_openers and cycle % 2 == 0 else 0
        specs.append(
            job_spec(
                plan,
                original["deck_indices"],
                seed + i // 2,
                original["first_player"] ^ swap,
                args,
            )
        )
    return specs


class Games:
    def __init__(
        self,
        parent,
        output,
        workers,
        reference=False,
        compare_adapter=None,
        turn_guidance=False,
        public_preview=False,
        curriculum=None,
        qualified_bindings=False,
        qualified_opponent=False,
        packed_observations=False,
    ):
        ck = read_checkpoint(parent)
        config = ck["contract"]
        plan_file = PREPARED / "training/v3/pilot-manifest.json"
        if file_hash(plan_file) != config["plan_sha256"]:
            raise ValueError("Deck split mismatch")
        self.plan, self.splits = read_plan(plan_file)
        self.args = SimpleNamespace(
            **{k: config[k] for k in ("seed", "max_commands", "max_turns")}
        )
        context = mp.get_context("forkserver")
        context.set_forkserver_preload(["numpy", "torch"])
        self.pool = ProcessPoolExecutor(
            workers,
            mp_context=context,
            initializer=initialization,
            initargs=(
                parent,
                output,
                reference,
                compare_adapter,
                turn_guidance,
                public_preview,
                curriculum,
                qualified_bindings,
                qualified_opponent,
                packed_observations,
            ),
        )
        self.output = output

    def close(self):
        self.pool.shutdown()

    def run(
        self,
        name,
        adapter,
        mode,
        seed,
        count,
        *,
        omit_ppo_timeouts=False,
        collect_turn_values=False,
        evaluation_split="validation",
        balance_openers=False,
    ):
        if mode in ("ppo", "demonstrate", "calibrate"):
            specs = [
                job_spec(
                    self.plan,
                    random.Random(seed + i).sample(self.splits["train"], 2),
                    seed + i,
                    i % 2,
                    self.args,
                )
                for i in range(count)
            ]
        else:
            if evaluation_split not in ("validation", "test"):
                raise ValueError("Invalid evaluation split")
            specs = evaluation_specs(
                self.plan,
                self.splits[evaluation_split],
                self.args,
                seed,
                count,
                balance_openers,
            )
        start = time.monotonic()
        tasks = [(i, s, adapter, mode) for i, s in enumerate(specs)]
        result = list(
            self.pool.map(
                partial(
                    play,
                    omit_ppo_timeouts=omit_ppo_timeouts,
                    collect_turn_values=collect_turn_values,
                    record_summary=True,
                ),
                tasks,
            )
        )
        duration = time.monotonic() - start
        rows, batches = zip(*result)
        write_records(self.output, name, rows)
        info = dict(
            name=name,
            games=len(rows),
            wins=sum(r.winner == 0 for r in rows),
            decisions=sum(r.decisions[0] for r in rows),
            seconds=duration,
            seed=seed,
            houses=sum(r.houses for r in rows),
        )
        if omit_ppo_timeouts and mode == "ppo":
            batches = tuple(batch for batch in batches if batch is not None)
            info["completed_games"] = len(batches)
            info["capped_decisions"] = sum(
                r.decisions[0] for r in rows if r.winner == -1
            )
            if not batches:
                raise ValueError(
                    "No terminal rewards in PPO batch; see the saved game records"
                )
        return batches, info
