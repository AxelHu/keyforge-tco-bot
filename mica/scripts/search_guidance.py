"""Finite expert iteration on the learner's own public turn-search decisions."""

import argparse
from collections import Counter
from concurrent.futures import as_completed
from functools import partial
from game_records import GameRecord, write_round
import hashlib
import json
from pathlib import Path
import time

from collect_broad_value import leaf
from guided_campaign import finish_progress
from fit import checkpoint, optimize
from games import Games, job_spec, read_checkpoint
from neural_plan import planned
from policy import Adapter, model_tensor_hash, np, torch
from set_schedule import training_pair

SEED = 3931000000


def apply_advice(adapter, ep, advice):
    sizes = ep["sizes"]
    if len(advice) != len(sizes):
        raise ValueError("Search decisions did not match the actual trajectory")
    logits, _ = adapter(
        *(torch.from_numpy(ep[k]) for k in ("states", "actions", "base")),
        torch.repeat_interleave(torch.arange(len(sizes)), torch.from_numpy(sizes)),
    )
    probs = []
    weights = []
    audit = Counter()
    for i, (scores, (kind, changed)) in enumerate(
        zip(logits.split(sizes.tolist()), advice, strict=True)
    ):
        logp = scores.log_softmax(0)
        chosen = ep["choices"][i]
        if not changed and abs(float(logp[chosen]) - float(ep["old"][i])) > 5e-4:
            raise ValueError("Base probability disagrees with actual direct choice")
        # This is a supervised trajectory. Log the base actor probability of the
        # action that search actually executed for the optimizer's replay check.
        ep["old"][i] = float(logp[chosen])
        p = logp.exp().numpy()
        if kind == "fallback":
            alpha, weight = 0.0, 0.15
        elif kind == "house":
            alpha, weight = 0.75, 2.0
        else:
            alpha, weight = 0.65, 1.0
        if changed:
            audit[kind + "_changes"] += 1
            g = ep["states"][i, 128:]
            final_key = (g[26] > 0.6 and g[34] >= g[27] - 0.1) or (
                g[36] > 0.6 and g[44] >= g[37] - 0.1
            )
            if final_key:
                weight *= 1.5
                audit["near_key_changes"] += 1
        target = p * (1 - alpha)
        target[chosen] += alpha
        probs.append(target)
        weights.append(weight)
        audit[kind] += 1
    ep["rank_target"] = np.concatenate(probs)
    ep["rank_weight"] = np.asarray(weights, dtype=np.float32)
    ep["teacher"] = ep["choices"].copy()
    return dict(audit)


def play_guided(job, critic, path):
    for attempt in (1, 2):
        try:
            return planned(
                job,
                critic=critic,
                path=path,
                line_search=True,
                focus_prompts=True,
                collect_guidance=True,
                record_summary=True,
                collect_turn_values=leaf,
            )
        except ValueError as e:
            if not str(e).endswith(
                "AI loop guard halted: repeated-public-state/no-legal-exit"
            ):
                raise
            if attempt == 2:
                return GameRecord(
                    game=job[0],
                    spec=job[1],
                    winner=None,
                    stop_reason="opponent-loop-no-exit",
                    attempts=2,
                ), None


def run(a):
    torch.manual_seed(2547)
    torch.use_deterministic_algorithms(True)
    torch.set_num_threads(2)
    torch.backends.cuda.matmul.allow_tf32 = False
    m = json.loads(a.curriculum.read_text())
    groups = m["set_groups"]
    decks = json.loads(a.curriculum.with_name("pool.json").read_text())["decks"]
    parent, start = read_checkpoint(a.parent), read_checkpoint(a.initial)
    if (
        start["stage"] != "ppo"
        or start["parent"] != parent["policy_sha256"]
        or model_tensor_hash(start["adapter"]) != start["adapter_sha256"]
    ):
        raise ValueError("Incorrect search-guidance starting checkpoint")

    def sha(path):
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()

    config = dict(
        schema="kf-public-search-distillation-v1",
        parent=start["parent"],
        initial=start["adapter_sha256"],
        seed=SEED,
        rounds=a.rounds,
        games=a.games,
        pool=m["pool_hash"],
        runtime=m["runtime_id"],
        native_critic=sha(a.native),
        registered_critic=sha(a.broad),
        learner_code_teacher=False,
        anchors={"fallback_weight": 0.15, "house_mass": 0.75, "line_mass": 0.65},
        lr=0.00035,
    )
    out = a.out
    out.mkdir(exist_ok=True, parents=True)
    plan = out / "plan.json"
    if plan.exists() and json.loads(plan.read_text()) != config:
        raise ValueError("Changed search guidance plan")
    if not plan.exists():
        if any(out.glob("*.pt")):
            raise ValueError("Missing plan for existing weights")
        temp = out / "plan.tmp"
        temp.write_text(json.dumps(config, indent=2))
        temp.replace(plan)
    finish_progress(out)
    last = max((int(x.stem) for x in out.glob("*.pt") if x.stem.isdigit()), default=0)
    if last == a.rounds:
        return
    oldpath = out / f"{last}.pt" if last else a.initial
    saved = read_checkpoint(oldpath)
    if saved["parent"] != start["parent"] or saved[
        "adapter_sha256"
    ] != model_tensor_hash(saved["adapter"]):
        raise ValueError("Invalid resume")
    net = Adapter.restored(parent["house_head"]["coefficients"], saved["adapter"]).to(
        a.device
    )
    optimizer = torch.optim.Adam(net.parameters(), lr=config["lr"])
    if last:
        optimizer.load_state_dict(saved["optimizer"])
    native = max(1, round(a.workers * 0.14))
    pools = {}
    try:
        for mode, workers in [("native", native), ("registered", a.workers - native)]:
            pools[mode] = Games(
                a.parent,
                out,
                workers,
                public_preview=True if mode == "native" else "registered",
                curriculum=a.curriculum,
                qualified_opponent=True,
            )
        for r in range(last + 1, a.rounds + 1):
            t = time.monotonic()
            pending = {}
            for i in range(a.games):
                n = SEED + (r - 1) * a.games + i
                pair = training_pair(groups, n)
                conventional = all(
                    (decks[j].get("expansion") or 341) in (341, 435)
                    and not decks[j].get("legacyPrintings")
                    and not decks[j].get("anomalyPrintings")
                    for j in pair
                )
                mode = "native" if conventional else "registered"
                pool = pools[mode]
                spec = job_spec(pool.plan, pair, n, (n // 2) % 2, pool.args)
                fn = partial(
                    play_guided, critic=a.native if conventional else a.broad, path=out
                )
                f = pool.pool.submit(fn, (i, spec, oldpath, "ppo"))
                pending[f] = mode
            batch = []
            for f in as_completed(pending):
                row, episode = f.result()
                row.guide_mode = pending[f]
                batch.append((row, episode))
            batch.sort(key=lambda x: x[0].game)
            rows = [v[0] for v in batch]
            episodes = [e for _, e in batch if e is not None]
            samples = []
            indices = []
            winners = []
            for row, episode in batch:
                if episode is None:
                    continue
                features = episode.pop("turn_features")
                if len(features):
                    samples.append(features)
                    indices.append(row.game)
                    winners.append(int(row.winner == 0))
            if samples:
                dest = out / f"turns-{r}.npz"
                temp = dest.with_suffix(".partial.npz")
                np.savez_compressed(
                    temp,
                    states=np.concatenate(samples),
                    sizes=[len(x) for x in samples],
                    games=indices,
                    winners=winners,
                )
                temp.replace(dest)
            audit = sum((Counter(v.supervision) for v in rows), Counter())
            if not episodes or not audit["house"] or not audit["line"]:
                raise ValueError("No actionable public plans")
            write_round(out, r, rows)
            sample = time.monotonic() - t
            t = time.monotonic()
            fit = optimize(
                net,
                optimizer,
                episodes,
                "ranked",
                r,
                epochs=3,
                batch_size=384,
                credit_clock="turn",
            )
            info = dict(
                round=r,
                games=len(rows),
                completed=len(episodes),
                decisions=sum(len(e["choices"]) for e in episodes),
                sampling_seconds=sample,
                fit_seconds=time.monotonic() - t,
                audit=dict(audit),
                **fit,
            )
            p = out / "pending-progress.tmp"
            p.write_text(json.dumps(info))
            p.replace(out / "pending-progress.json")
            oldpath = out / f"{r}.pt"
            checkpoint(oldpath, net, optimizer, start["parent"], r, "targeted")
            finish_progress(out)
            print(json.dumps(info), flush=True)
    finally:
        for pool in pools.values():
            pool.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("parent", "initial", "native", "broad", "curriculum", "out"):
        p.add_argument(n, type=Path)
    p.add_argument("--workers", type=int, required=True)
    p.add_argument("--rounds", type=int, default=12)
    p.add_argument("--games", type=int, default=88)
    p.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    a = p.parse_args()
    if a.workers < 2 or min(a.rounds, a.games) < 1:
        p.error("Need at least two workers and a positive schedule")
    run(a)
