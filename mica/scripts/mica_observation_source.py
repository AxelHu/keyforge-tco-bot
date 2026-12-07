"""Advertise the private, read-only inputs of a packaged Mica learner to the off-host observer."""
import json
import os
from pathlib import Path


def announce(args, bus, base, experiment):
    manifest = args.parent.resolve().parent.parent / "input-schema.json"
    if not manifest.is_file():
        return
    release = json.loads(manifest.read_bytes())
    if release.get("observatory") != "KF-RP Mica":
        return
    if not (args.full_network and args.ranked_roster and args.self_play):
        return
    if release["parent_sha256"] != experiment["parent"] or base < release["checkpoint"]:
        raise ValueError("Observation manifest and training lineage differ")
    if base == release["checkpoint"] and release["actor_sha256"] != experiment["init"]:
        raise ValueError("Observation manifest and training lineage differ")
    record = dict(schema=1, base=base, started=json.loads((bus / "started.json").read_bytes())["unix"],
                  experiment=str((bus / "experiment.json").resolve()), journal=str((bus / "train/progress.jsonl").resolve()),
                  roster=str(args.ranked_roster.resolve()), curriculum=str(args.curriculum.resolve()),
                  timing=str((args.out / "timing.json").resolve()))
    # The observer needs no write access to the learner and the learner holds no website key.
    target = Path.home() / ".local/state/kf-mica/observatory.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(record))
    temp.replace(target)
