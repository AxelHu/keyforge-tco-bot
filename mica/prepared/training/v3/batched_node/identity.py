"""Expected shared-observation worker identity from a separately qualified v3 referee."""

import hashlib
import json
from pathlib import Path


def expected_metadata(base, worker):
    def digest_parts(parts):
        encoded = json.dumps(parts, separators=(",", ":")).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()

    adapter = hashlib.sha256(Path(worker).read_bytes()).hexdigest()
    source = digest_parts(["kf-v3-shared-observation-source-v1", base["source_id"], adapter])
    runtime = digest_parts(["kf-v3-shared-observation-runtime-v1", base["runtime_id"], source])
    return {**base, "source_id": source, "runtime_id": runtime}
