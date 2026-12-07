"""Fit the decision adapter with optional one-time demonstrations, then on-policy PPO."""

import argparse
import json
from pathlib import Path
import time
from games import Games, read_checkpoint
from policy import GLOBAL_DIM, Adapter, model_tensor_hash, np, torch
from kf_learning.optim import terminal_gae


def turn_gae(episode, lam=0.97):
    """Decay the credit trace when the public turn changes between learner decisions."""
    value = episode["values"]
    turn = np.rint(60 * episode["states"][:, -GLOBAL_DIM + 7]).astype(np.int64)
    reward = episode["reward"]
    if not len(value) or len(value) != len(turn) or reward not in (-1.0, 1.0):
        raise ValueError("A decisive chronological episode is required")
    advantage = np.empty(len(value), np.float32)
    future = 0.0
    for i in reversed(range(len(value))):
        last = i == len(value) - 1
        delta = (reward if last else float(value[i + 1])) - float(value[i])
        crosses_turn = not last and turn[i] != turn[i + 1]
        future = delta + (lam if crosses_turn else 1.0) * future
        advantage[i] = future
    return advantage, advantage + value


KEY_TRACE_LAMBDA = 0.95


def key_gap(states):
    globals_ = states[:, -GLOBAL_DIM:]
    return np.rint(3 * globals_[:, 26]) - np.rint(3 * globals_[:, 36])


def normalize_advantages(values):
    return (values - values.mean()) / max(values.std(), 1e-6)


def key_credit_batch(episodes, *, cap, weight, lam=KEY_TRACE_LAMBDA):
    """Use public keys to correct the GAE bootstrap; critic labels stay on the win scale."""
    if not 0 <= cap <= 1 or not -cap <= weight <= cap or not 0 <= lam <= 1:
        raise ValueError("Invalid key credit configuration")
    returns, uncorrected = [], []
    cross = square = 0.0
    for ep in episodes:
        # Public globals follow the behavior policy's recurrent features. Read its
        # current keys, including removals; several commands may separate decisions.
        states = ep["states"]
        gap = key_gap(states)
        values, outcome = ep["values"], ep["reward"]
        if not len(values) or len(values) != len(gap):
            raise ValueError("Expected a nonempty decision trajectory")
        advantage, _ = terminal_gae((values + weight * gap).tolist(), outcome, lam=lam)
        base, _ = terminal_gae(values.tolist(), outcome, lam=lam)
        returns.append((advantage, np.full_like(values, outcome)))
        uncorrected.append(base)
        # Equal trajectory weight avoids giving longer games more say. Use
        # behavior-time predictions and only apply the fitted slope to later games.
        cross += float(np.mean(gap * (outcome - values), dtype=np.float64))
        square += float(np.mean(gap * gap, dtype=np.float64))
    slope = float(np.clip(cross / square, -cap, cap)) if square else weight
    next_weight = 0.75 * weight + 0.25 * slope
    used = normalize_advantages(np.concatenate([a for a, _ in returns]))
    base = normalize_advantages(np.concatenate(uncorrected))
    return returns, dict(
        cap=cap,
        weight=weight,
        next_weight=next_weight,
        normalized_advantage_rms_change=float(np.sqrt(np.mean((used - base) ** 2))),
    )


class Dataset:
    def __init__(
        self, episodes, supervised, device="cpu", credit_clock="decision", key_credit=None
    ):
        def joined(key):
            return np.concatenate([game[key] for game in episodes])

        self.states = joined("states")
        self.actions = joined("actions")
        self.base = joined("base")
        self.rank_target = (
            joined("rank_target") if "rank_target" in episodes[0] else None
        )
        self.sizes = joined("sizes")
        self.starts = self.sizes.cumsum() - self.sizes
        self.chosen = joined("choices")
        self.logp = joined("old")
        self.labels = joined("teacher") if supervised else None
        # In deployment-mode PPO a seat can delegate entire turns to search.
        # Its actual terminal result supplies an undiscounted target on each
        # sampled action, without pretending skipped search actions were sampled.
        self.key_credit = None
        if key_credit is not None:
            if supervised or credit_clock != "outcome":
                raise ValueError("Key credit requires unpaired on-policy outcome training")
            returns, self.key_credit = key_credit_batch(episodes, **key_credit)
        elif credit_clock in ("outcome", "paired-outcome"):
            returns = []
            for ep in episodes:
                target = np.full_like(ep["values"], ep["reward"])
                baseline = ep["values"]
                if credit_clock == "paired-outcome" and "sibling_reward" in ep:
                    baseline = 0.5 * (baseline + ep["sibling_reward"])
                returns.append((target - baseline, target))
        else:
            returns = [
                (
                    turn_gae(g)
                    if credit_clock == "turn"
                    else terminal_gae(g["values"].tolist(), g["reward"], lam=0.97)
                )
                for g in episodes
            ]
        adv = np.concatenate([a for a, _ in returns])
        self.advantage = normalize_advantages(adv)
        self.returns = np.concatenate([v for _, v in returns])
        self.n = len(adv)
        self.device = torch.device(device)
        for key in (
            "states",
            "actions",
            "base",
            "chosen",
            "labels",
            "rank_target",
            "logp",
            "returns",
            "advantage",
        ):
            array = getattr(self, key)
            if array is not None:
                setattr(self, key, torch.from_numpy(array).to(self.device))

    def distribution(self, model, indices, temperature=1.0, with_targets=False):
        count = self.sizes[indices]
        slots = np.arange(count.max())[None, :]
        valid = slots < count[:, None]
        positions = (self.starts[indices, None] + slots)[valid]
        owners = np.repeat(np.arange(len(indices)), count)
        logits, values = model(
            self.states[indices],
            self.actions[positions],
            self.base[positions],
            torch.from_numpy(owners).to(self.device),
        )
        ends = count.cumsum()
        offset = (ends - count)[:, None] + slots
        padded = torch.cat((logits, logits.new_full((1,), -torch.inf)))
        grouped = padded[torch.from_numpy(np.where(valid, offset, len(logits)))]
        dist = torch.distributions.Categorical(
            logits=grouped / temperature, validate_args=False
        )
        if with_targets:
            targets = self.rank_target[positions]
            padded_targets = torch.cat((targets, targets.new_zeros(1)))
            return (
                dist,
                values,
                padded_targets[torch.from_numpy(np.where(valid, offset, len(targets)))],
            )
        return dist, values


def optimize(
    adapter,
    optimizer,
    episodes,
    stage,
    round_id,
    *,
    temperature=1.0,
    epochs=None,
    batch_size=256,
    credit_clock="decision",
    action_priorities=None,
    key_credit=None,
):
    supervised = stage in ("demo", "targeted", "ranked")
    if credit_clock not in ("decision", "turn", "outcome", "paired-outcome"):
        raise ValueError("Unknown objective credit clock")
    dataset = Dataset(
        episodes, supervised, next(adapter.parameters()).device, credit_clock, key_credit
    )
    weights = None
    if stage == "targeted":
        label_index = dataset.starts + dataset.labels.cpu().numpy()
        kind = dataset.actions[label_index, :22].argmax(1)
        priorities = torch.ones(22, device=kind.device)
        priorities[[6, 7, 8]] = 4.0
        priorities[[12, 19, 21]] = 2.0
        priorities[[15, 18]] = 1.5
        if action_priorities is not None:
            for index, multiplier in action_priorities.items():
                if not 0 <= index < len(priorities) or not 1 <= multiplier <= 2:
                    raise ValueError("Invalid guided action weight")
                priorities[index] *= multiplier
        weights = priorities[kind]
        if any("outcome_weights" in ep for ep in episodes):
            extra = np.concatenate([ep["outcome_weights"] for ep in episodes])
            if extra.shape != (dataset.n,) or not np.isin(extra, [1, 6]).all():
                raise ValueError("Invalid verified-decision weights")
            weights *= torch.from_numpy(extra).to(weights.device)
    if stage == "ranked":
        weights = torch.from_numpy(
            np.concatenate([ep["rank_weight"] for ep in episodes])
        ).to(dataset.device)
        if dataset.rank_target is None or not weights.any():
            raise ValueError("No informative teacher rankings")
    order = np.arange(dataset.n)
    max_error = 0.0
    with torch.no_grad():
        for indices in np.array_split(order, max(1, dataset.n // 256)):
            dist, _ = dataset.distribution(adapter, indices)
            logp = dist.log_prob(dataset.chosen[indices])
            max_error = max(
                max_error, float((logp - dataset.logp[indices]).abs().max())
            )
    if max_error > 2e-4:
        raise ValueError(f"Behavior log probability mismatch {max_error}")
    rng = np.random.default_rng(781312 + round_id)
    history = []
    for epoch in range(epochs if epochs is not None else (9 if supervised else 3)):
        rng.shuffle(order)
        loss_sum = kl_sum = 0.0
        for i in range(0, dataset.n, batch_size):
            ids = order[i : i + batch_size]
            if stage == "ranked":
                dist, values, targets = dataset.distribution(
                    adapter, ids, temperature, with_targets=True
                )
                logps = dist.logits.masked_fill(targets == 0, 0)
                likelihood = -(targets * logps).sum(1)
                policy_loss = (likelihood * weights[ids]).sum() / weights[
                    ids
                ].sum().clamp_min(1)
                kl = 0.0
            else:
                dist, values = dataset.distribution(
                    adapter, ids, temperature if supervised else 1.0
                )
            if supervised and stage != "ranked":
                likelihood = -dist.log_prob(dataset.labels[ids])
                policy_loss = (
                    likelihood.mean()
                    if weights is None
                    else (likelihood * weights[ids]).sum() / weights[ids].sum()
                )
                kl = 0.0
            elif not supervised:
                chosen = dataset.chosen[ids]
                diff = dist.log_prob(chosen) - dataset.logp[ids]
                ratio = diff.exp()
                adv = dataset.advantage[ids]
                policy_loss = (
                    -torch.minimum(ratio * adv, ratio.clamp(0.84, 1.16) * adv).mean()
                    - 0.003 * dist.entropy().mean()
                )
                kl = float(((ratio - 1) - diff).detach().mean())
            value_loss = 0.5 * (values - dataset.returns[ids]).square().mean()
            loss = policy_loss + 0.5 * value_loss
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(
                adapter.parameters(), 1.0, error_if_nonfinite=True
            )
            optimizer.step()
            loss_sum += len(ids) * float(loss.detach())
            kl_sum += len(ids) * kl
        history.append(dict(loss=loss_sum / dataset.n, kl=kl_sum / dataset.n))
        if not supervised and history[-1]["kl"] > 0.025:
            break
    metrics = dict(max_behavior_error=max_error, epochs=history)
    if dataset.key_credit is not None:
        metrics["key_credit"] = dataset.key_credit
    return metrics


def checkpoint(path, adapter, optimizer, parent, progress, stage, *, key_credit=None):
    state = {
        name: tensor.detach().cpu() for name, tensor in adapter.state_dict().items()
    }
    payload = dict(
        schema="kf-v3-contextual-ppo-1",
        adapter=state,
        adapter_sha256=model_tensor_hash(state),
        parent=parent,
        stage=stage,
        round=progress,
        optimizer=optimizer.state_dict() if optimizer else None,
    )
    if key_credit is not None:
        payload["key_credit"] = key_credit
    tmp = path.with_suffix(".pending")
    torch.save(payload, tmp)
    loaded = read_checkpoint(tmp)
    if model_tensor_hash(loaded["adapter"]) != payload["adapter_sha256"]:
        raise ValueError("Checkpoint verification failed")
    tmp.replace(path)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("parent", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--workers", type=int, default=10)
    p.add_argument("--rounds", type=int, default=24)
    p.add_argument("--games-per-round", type=int, default=64)
    p.add_argument("--demo-games", type=int, default=384)
    args = p.parse_args()
    if min(args.workers, args.rounds, args.games_per_round, args.demo_games) <= 0:
        p.error("All budgets must be positive")
    args.out.mkdir(exist_ok=True, parents=True)
    parent = read_checkpoint(args.parent)
    torch.manual_seed(42813)
    torch.set_num_threads(2)
    torch.use_deterministic_algorithms(True)
    adapter = Adapter(parent["house_head"]["coefficients"])
    identity = parent["policy_sha256"]
    plan = dict(
        parent=identity,
        demo_games=args.demo_games,
        games_per_round=args.games_per_round,
        demonstration_seed=3510000000,
        ppo_seed=3520000000,
    )
    plan_path = args.out / "plan.json"
    if plan_path.exists():
        if json.loads(plan_path.read_text()) != plan:
            raise ValueError("Continuation schedule differs from the checkpoint")
    elif (args.out / "0.pt").exists():
        raise ValueError("Missing schedule for an existing run")
    else:
        plan_path.write_text(json.dumps(plan, indent=2) + "\n")

    def save(index, optimizer, stage):
        path = args.out / f"{index}.pt"
        checkpoint(path, adapter, optimizer, identity, index, stage)
        return path

    def record(info):
        with (args.out / "progress.jsonl").open("a") as f:
            f.write(json.dumps(info) + "\n")
        print(
            json.dumps(
                {
                    k: info[k]
                    for k in (
                        "name",
                        "games",
                        "wins",
                        "decisions",
                        "seconds",
                        "fit_seconds",
                        "max_behavior_error",
                    )
                }
            ),
            flush=True,
        )

    pool = Games(args.parent, args.out, args.workers)
    try:
        if not (args.out / "0.pt").exists():
            snapshot = save(-1, None, "initial")
            data, info = pool.run(
                "demonstrations", snapshot, "demonstrate", 3510000000, args.demo_games
            )
            before = time.monotonic()
            bc = torch.optim.Adam(adapter.parameters(), lr=0.002)
            info.update(optimize(adapter, bc, data, "demo", 0))
            info["fit_seconds"] = time.monotonic() - before
            save(0, None, "after-demonstrations")
            record(info)
            del data
        candidates = [p for p in args.out.glob("*.pt") if p.stem.lstrip("-").isdigit()]
        current = max(int(p.stem) for p in candidates)
        previous = read_checkpoint(args.out / f"{current}.pt")
        if (
            previous["parent"] != identity
            or model_tensor_hash(previous["adapter"]) != previous["adapter_sha256"]
        ):
            raise ValueError("Wrong continuation point")
        adapter.load_state_dict(previous["adapter"])
        optimizer = torch.optim.Adam(adapter.parameters(), lr=0.00065)
        if current > 0:
            optimizer.load_state_dict(previous["optimizer"])
        for r in range(current + 1, args.rounds + 1):
            data, info = pool.run(
                f"ppo-{r}",
                args.out / f"{r - 1}.pt",
                "ppo",
                3520000000 + (r - 1) * args.games_per_round,
                args.games_per_round,
            )
            start = time.monotonic()
            info.update(optimize(adapter, optimizer, data, "ppo", r))
            info["fit_seconds"] = time.monotonic() - start
            save(r, optimizer, "ppo")
            record(info)
            del data
    finally:
        pool.close()


if __name__ == "__main__":
    main()
