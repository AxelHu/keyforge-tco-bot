"""Learn a turn scorer against the frozen opponent, using only the training roster."""

import argparse
from concurrent.futures import as_completed
from collections import Counter
from game_records import GameRecord, write_round
import hashlib
import json
from pathlib import Path
import random
import time
import games
from broad_turn_value import BroadTurnValue, broad_leaf
from games import Games, job_spec, play, read_checkpoint
from policy import np, torch
from ranked_guidance import ranked_deal


def leaf(frame):
    return broad_leaf(frame, games.policy.adapter.card_facts.numpy())


def collect(job):
    for attempt in (1, 2):
        try:
            row, batch = play(
                job,
                collect_turn_values=leaf,
                record_summary=True,
                allow_eval_caps=True,
                allow_effect_budget=True,
            )
            return row, batch["turn_features"] if batch else None
        except ValueError as error:
            reason = "AI loop guard halted: repeated-public-state/no-legal-exit"
            if not str(error).endswith(reason):
                raise
            if attempt == 2:
                # The fixed opponent cannot exit its loop on this exact training deal.
                # A repeated, unresolved training game supplies no turn-value targets.
                return GameRecord(
                    game=job[0],
                    spec=job[1],
                    winner=None,
                    stop_reason="opponent-loop-no-exit",
                    attempts=2,
                    error=str(error),
                ), None


def schedule(groups):
    fit, check = {}, {}
    for n, g in sorted(groups.items()):
        cards = list(g["train"])
        random.Random(322927 + int(n)).shuffle(cards)
        count = max(2, round(0.2 * len(cards))) if cards else 0
        check[n] = {"train": cards[:count]}
        fit[n] = {"train": cards[count:]}
    for split, group, count in (("fit", fit, 880), ("check", check, 220)):
        for i in range(count):
            _, decks, opener = ranked_deal(group, i)
            seed = (3921000000 if split == "fit" else 3922000000) + i
            yield split, i, decks, opener, seed


def measure(model, x, y, w):
    with torch.inference_mode():
        scores = model(x)
        p = scores.sigmoid()
        # A fixed offset fitted on the fit split removes base-rate advantage.
        return float(((p - y).square() * w).sum() / w.sum())


def digest_schedule(plan):
    return hashlib.sha256(json.dumps(plan, separators=(",", ":")).encode()).hexdigest()


def run(a):
    torch.manual_seed(19277)
    torch.set_num_threads(1)
    grouped = json.loads(a.curriculum.read_text())["set_groups"]
    plan = list(schedule(grouped))
    out = a.output
    out.mkdir(exist_ok=True, parents=True)

    def digest(path):
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()

    plan_file = out / "plan.json"
    contract = dict(
        schema="kf-broad-turn-value-v1",
        actor=digest(a.actor),
        parent=digest(a.parent),
        critic=digest(a.critic),
        curriculum=digest(a.curriculum),
        schedule=digest_schedule(plan),
    )
    if plan_file.exists() and json.loads(plan_file.read_text()) != contract:
        raise ValueError("Turn-value inputs differ from the saved collection")
    if not plan_file.exists():
        if any(out.glob("leaves-*.npz")):
            raise ValueError("Existing turn samples have no collection contract")
        temporary = plan_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(contract, indent=2))
        temporary.replace(plan_file)
    pool = Games(
        a.parent, out, a.workers, curriculum=a.curriculum, qualified_opponent=True
    )
    try:
        for start in range(0, len(plan), 44):
            jobs = plan[start : start + 44]
            dest = out / f"leaves-{start}.npz"
            if dest.is_file() and any((out / f"games-{start}.{ext}.gz").is_file() for ext in ("pb", "json")):
                continue
            t = time.monotonic()
            pending = {}
            for split, i, pair, opener, seed in jobs:
                spec = job_spec(pool.plan, pair, seed, opener, pool.args)
                f = pool.pool.submit(collect, (i, spec, a.actor, "evaluate"))
                pending[f] = i
            done = {pending[f]: f.result() for f in as_completed(pending)}
            states = []
            sizes = []
            winners = []
            rows = []
            for _, i, _, _, _ in jobs:
                row, features = done[i]
                rows.append(row)
                if row.winner in (0, 1) and features is not None and len(features):
                    states.append(features)
                    sizes.append(len(features))
                    winners.append(int(row.winner == 0))
            tmp = dest.with_suffix(".partial.npz")
            np.savez_compressed(
                tmp, states=np.concatenate(states), sizes=sizes, winners=winners
            )
            tmp.replace(dest)
            write_round(out, start, rows)
            print(
                json.dumps(
                    dict(
                        start=start,
                        split=jobs[0][0],
                        games=len(jobs),
                        completed=len(winners),
                        turns=sum(sizes),
                        seconds=time.monotonic() - t,
                    )
                ),
                flush=True,
            )
    finally:
        pool.close()
    data = {}
    for key in ("fit", "check"):
        X = []
        Y = []
        W = []
        for i in range(0, len(plan), 44):
            if plan[i][0] != key:
                continue
            with np.load(out / f"leaves-{i}.npz") as d:
                X.append(d["states"])
                Y.append(np.repeat(d["winners"], d["sizes"]))
                W.append(np.repeat(1 / d["sizes"], d["sizes"]))
        data[key] = [
            torch.tensor(np.concatenate(arr), dtype=torch.float32) for arr in (X, Y, W)
        ]
    net = BroadTurnValue(read_checkpoint(a.actor)["adapter"]["card_facts"])
    old = read_checkpoint(a.critic)["state"]
    net.net.load_state_dict({k.removeprefix("net."): v for k, v in old.items()})
    before = measure(net, *data["check"])
    X, Y, W = data["fit"]
    optimizer = torch.optim.AdamW(
        net.residual.parameters(), lr=0.001, weight_decay=0.003
    )
    for epoch in range(8):
        for block in torch.randperm(len(Y)).split(256):
            loss = (
                torch.nn.functional.binary_cross_entropy_with_logits(
                    net(X[block]), Y[block], weight=W[block], reduction="sum"
                )
                / W[block].sum()
            )
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
    after = measure(net, *data["check"])
    # Compare against the original network after fitting a single calibration offset.
    with torch.inference_mode():
        orig_fit = net.net(X[:, :154]).flatten()
        offsets = torch.linspace(-2.5, 2.5, 251)
        losses = [
            ((torch.sigmoid(orig_fit + b) - Y).square() * W).sum() for b in offsets
        ]
        shift = offsets[torch.stack(losses).argmin()]
        xx, yy, ww = data["check"]
        calibrated = float(
            (
                (torch.sigmoid(net.net(xx[:, :154]).flatten() + shift) - yy).square()
                * ww
            ).sum()
            / ww.sum()
        )
    decks = {
        k: sorted({deck for sp, _, pair, _, _ in plan if sp == k for deck in pair})
        for k in ("fit", "check")
    }
    assert not set(decks["fit"]) & set(decks["check"])
    metrics = dict(
        before_brier=before,
        calibrated_before_brier=calibrated,
        after_brier=after,
        fit_turns=len(Y),
        check_turns=len(yy),
        games=dict(Counter(p[0] for p in plan)),
        decks=decks,
        offset=float(shift),
    )
    torch.save(dict(state=net.state_dict(), metrics=metrics), out / "critic.pt")
    (out / "quality.json").write_text(json.dumps(metrics, indent=2))
    print(json.dumps({k: v for k, v in metrics.items() if k != "decks"}))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for k in ("parent", "actor", "critic", "curriculum", "output"):
        p.add_argument(k, type=Path)
    p.add_argument("--workers", type=int, required=True)
    run(p.parse_args())
