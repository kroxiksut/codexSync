"""Measure codexSync's local session scanner on generated JSONL files.

This does not launch Codex or measure its SQLite indexing. Run from the repo
root with `python scripts/experiments/benchmark_session_catalog.py` after
installing the project. Temporary data is owned and removed by this process.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import time
import tracemalloc
import uuid

from codexsync.session_catalog import scan_sessions


def generate(root: Path, count: int, turns: int) -> int:
    folder = root / "sessions" / "2026" / "01" / "01"
    folder.mkdir(parents=True)
    total = 0
    for index in range(count):
        session_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"codexsync-benchmark/{index}"))
        rows = [{"type": "session_meta", "payload": {"id": session_id, "cwd": "C:/synthetic"}}]
        rows.extend({"type": "event_msg", "payload": {"type": "user_message", "message": f"turn {n}"}}
                    for n in range(turns))
        payload = b"".join(json.dumps(row).encode("utf-8") + b"\n" for row in rows)
        (folder / f"rollout-2026-01-01T00-00-00-{session_id}.jsonl").write_bytes(payload)
        total += len(payload)
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--counts", type=int, nargs="+", default=[50, 720, 3709])
    parser.add_argument("--turns", type=int, default=10)
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--scratch", type=Path, default=Path(".local-research"))
    args = parser.parse_args()
    if min(*args.counts, args.turns, args.runs) < 1:
        parser.error("counts, turns and runs must be positive")
    args.scratch.mkdir(parents=True, exist_ok=True)
    for count in args.counts:
        with tempfile.TemporaryDirectory(prefix="catalog-bench-", dir=args.scratch) as temporary:
            root = Path(temporary)
            size = generate(root, count, args.turns)
            for run in range(1, args.runs + 1):
                tracemalloc.start()
                start = time.perf_counter()
                catalog = scan_sessions(root)
                elapsed = time.perf_counter() - start
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                print(json.dumps({"files": count, "bytes": size, "run": run,
                                  "descriptors": len(catalog.descriptors), "seconds": round(elapsed, 3),
                                  "parent_python_peak_bytes": peak}), flush=True)
                if len(catalog.descriptors) != count or len(catalog.valid) != count:
                    raise RuntimeError("generated sessions did not scan as valid")


if __name__ == "__main__":
    main()
