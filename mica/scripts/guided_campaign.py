"""A finite counterfactual guidance stage from checkpoint 112 followed by unguided PPO."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import time

from campaign_storage import finish_progress
from games import Games, read_checkpoint, rollout_workers
from fit import checkpoint, optimize
from policy import TacticalAdapter, model_tensor_hash, np, torch


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("parent", type=Path)
    p.add_argument("initial", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument(
        "--workers", type=int, help="Default to the effective CPU and memory budget"
    )
    p.add_argument("--guide-rounds", type=int, default=12)
    p.add_argument("--guide-games", type=int, default=256)
    p.add_argument("--ppo-rounds", type=int, default=64)
    p.add_argument("--ppo-games", type=int, default=128)
    p.add_argument("--stop-after-guide", action="store_true")
    p.add_argument("--device", choices=("cpu", "cuda"), default="cuda")
    a = p.parse_args()
    if a.workers is None:
        a.workers = rollout_workers()
    if (
        min(a.workers, a.guide_rounds, a.guide_games, a.ppo_games) < 1
        or a.ppo_rounds < 0
    ):
        p.error("Invalid campaign budget")
    a.out.mkdir(exist_ok=True, parents=True)
    with (a.out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        train(a)


def train(a):
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    torch.manual_seed(81193)
    torch.set_num_threads(2)
    torch.use_deterministic_algorithms(True)
    torch.backends.cuda.matmul.allow_tf32 = False
    parent, initial = read_checkpoint(a.parent), read_checkpoint(a.initial)
    if (
        initial["parent"] != parent["policy_sha256"]
        or model_tensor_hash(initial["adapter"]) != initial["adapter_sha256"]
    ):
        raise ValueError("Starting policy identity mismatch")
    model = TacticalAdapter(
        parent["house_head"]["coefficients"], initial["adapter"]["card_facts"]
    )
    missing, unexpected = model.load_state_dict(initial["adapter"], strict=False)
    if unexpected or any(
        not k.startswith(
            (
                "source_tactics.",
                "target_tactics.",
                "tactics.",
                "tactics_context.",
                "tactics_score.",
            )
        )
        for k in missing
    ):
        raise ValueError("Incomplete policy migration")
    model = model.to(a.device)
    plan = dict(
        parent=initial["parent"],
        initial=initial["adapter_sha256"],
        guide_rounds=a.guide_rounds,
        guide_games=a.guide_games,
        ppo_games=a.ppo_games,
        guide_seed=3820000000,
        ppo_seed=3830000000,
    )
    planfile = a.out / "plan.json"
    if planfile.exists():
        if json.loads(planfile.read_text()) != plan:
            raise ValueError("Different resume schedule")
    else:
        if any(a.out.glob("*.pt")):
            raise ValueError("Cannot resume without a plan")
        tmp = planfile.with_suffix(".pending")
        tmp.write_text(json.dumps(plan, indent=2))
        tmp.replace(planfile)
    if not (a.out / "0.pt").exists():
        checkpoint(a.out / "0.pt", model, None, plan["parent"], 0, "expanded-112")
    finish_progress(a.out)
    index = max(int(x.stem) for x in a.out.glob("*.pt") if x.stem.isdigit())
    saved = read_checkpoint(a.out / f"{index}.pt")
    if (
        saved["round"] != index
        or saved["parent"] != plan["parent"]
        or model_tensor_hash(saved["adapter"]) != saved["adapter_sha256"]
    ):
        raise ValueError("Invalid resume checkpoint")
    model.load_state_dict(saved["adapter"])
    for guided in (True, False):
        if not guided and a.stop_after_guide:
            break
        start, end = (
            (1, a.guide_rounds)
            if guided
            else (a.guide_rounds + 1, a.guide_rounds + a.ppo_rounds)
        )
        if index >= end:
            continue
        optimizer = torch.optim.Adam(
            model.parameters(), lr=0.0016 if guided else 0.00024
        )
        if index >= start:
            optimizer.load_state_dict(saved["optimizer"])
        pool = Games(a.parent, a.out, a.workers, turn_guidance=guided)
        try:
            for r in range(max(start, index + 1), end + 1):
                n = a.guide_games if guided else a.ppo_games
                seed = (plan["guide_seed"] if guided else plan["ppo_seed"]) + (
                    r - start
                ) * n
                stage = "targeted" if guided else "ppo"
                data, row = pool.run(
                    f"{stage}-{r - start + 1}",
                    a.out / f"{r - 1}.pt",
                    "demonstrate" if guided else "ppo",
                    seed,
                    n,
                    omit_ppo_timeouts=not guided,
                    collect_turn_values=not guided,
                )
                if not guided:
                    leaves = [episode.pop("turn_features") for episode in data]
                    sizes = np.asarray([len(f) for f in leaves], np.int64)
                    outcomes = np.asarray(
                        [episode["reward"] > 0 for episode in data], np.uint8
                    )
                    np.savez_compressed(
                        a.out / f"leaves-{r}.npz",
                        states=np.concatenate(leaves),
                        sizes=sizes,
                        outcomes=outcomes,
                    )
                t = time.monotonic()
                row.update(
                    optimize(
                        model,
                        optimizer,
                        data,
                        stage,
                        r,
                        temperature=3.0,
                        epochs=7 if guided else 2,
                        batch_size=384 if guided else 512,
                    )
                )
                row.update(
                    fit_seconds=time.monotonic() - t,
                    round=r,
                    stage=stage,
                    learner_labels=guided,
                    device=str(next(model.parameters()).device),
                )
                tmp = a.out / "pending-progress.tmp"
                tmp.write_text(json.dumps(row))
                tmp.replace(a.out / "pending-progress.json")
                checkpoint(
                    a.out / f"{r}.pt", model, optimizer, plan["parent"], r, stage
                )
                finish_progress(a.out)
                print(json.dumps(row), flush=True)
                del data
        finally:
            pool.close()


if __name__ == "__main__":
    main()
