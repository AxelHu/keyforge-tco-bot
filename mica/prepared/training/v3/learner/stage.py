"""Commit complete v3 batches using the scaled collector and checkpoint rotation."""

from copy import deepcopy
import json

from kf_learning.optim import update_bc
from scaled.learner.checkpoint import save
from scaled.learner.driver import gather_batch, write_report
from scaled.learner.statistics import sample_bc_fit

from .rewards import update_with_reward


def run_stage(client, model, optimizer, generator, args, plan, decks, report, stats, accounting, started, output):
    def commit(snapshot):
        checkpoint = save(output, model, optimizer, generator, client.metadata, args, report["plan_sha256"],
                          report["training_sources_sha256"], report["arm"], report["origin"], snapshot)
        report.update(checkpoint=checkpoint, statistics=snapshot, progress=snapshot["progress"],
                      previous_update_decisions=snapshot["previous_update_decisions"])
        write_report(output, report, client, accounting, started)

    if stats["progress"]["decisions"] >= args.decisions:
        raise ValueError("Cumulative decision target must exceed checkpoint progress")
    commit(stats)
    while stats["progress"]["decisions"] < args.decisions:
        batch = deepcopy(stats)
        stop, trajectories, decisions, size = gather_batch(
            client, model, generator, args, plan, decks, batch, accounting, started,
        )
        if stop:
            report.update(status=stop, uncommitted_batch={
                "completed_games": batch["progress"]["games"] - stats["progress"]["games"],
                "effective_decisions": decisions,
            })
            return False
        if args.stage == "bc":
            metrics = update_bc(model, optimizer, trajectories, epochs=args.epochs)
        else:
            metrics = update_with_reward(model, optimizer, trajectories, args.epochs, args.objective)
        progress = batch["progress"]
        batch["previous_update_decisions"] = progress["decisions"]
        progress["decisions"] += decisions
        progress["updates"] += 1
        if args.stage == "bc" and (progress["updates"] - 1) % args.diagnostic_every == 0:
            sample_bc_fit(batch, model, trajectories)
        batch["last_update"] = {"metrics": metrics, "decisions": decisions, "batch_tensor_bytes": size,
                                "games": progress["games"] - stats["progress"]["games"]}
        del trajectories
        commit(batch)
        stats = batch
        print(json.dumps({"event": "update", "stage": args.stage, **progress}), flush=True)
    report.update(status="decision_budget_reached", completed_decision_budget=True,
                  decision_overshoot=stats["progress"]["decisions"] - args.decisions)
    return True
