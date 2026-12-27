"""Measure local synthetic handoffs. Never launches Codex or uses a real profile.

The stopped-process gate is a test double confined to generated temporary
profiles. Timings exclude cloud transport. Progress spans can overlap and are
not a partition of elapsed time. Byte counts describe fixture and changed
files, not operating-system I/O counters.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import tempfile
import time
import tracemalloc
from unittest.mock import patch
import uuid

from codexsync.app import run_handoff
from codexsync.safety_gate import ProcessState, SafetyDecision


class SyntheticStoppedGate:
    def check(self, operation, *, final=False):
        return SafetyDecision(operation, ProcessState.STOPPED, True, "synthetic fixture")

    def require(self, operation, *, final=False):
        return self.check(operation, final=final)


def make_profile(root: Path, machine: str) -> Path:
    local = root / machine / "codex"
    local.mkdir(parents=True)
    (local / ".codex-global-state.json").write_text('{"local-projects":{}}', encoding="utf-8")
    workspace = root / "workspace"
    workspace.mkdir(exist_ok=True)
    config = root / machine / "config.toml"
    config.write_text(f"""
[identity]
machine_id = "{machine}"
[sync]
mode = "cold"
close_codex = false
session_mode = "all"
[paths]
workspace_root_dir = "{workspace.as_posix()}"
local_state_dir = "{local.as_posix()}"
cloud_root_dir = "{(workspace / 'sync').as_posix()}"
backup_dir = "{(workspace / 'backups').as_posix()}"
temp_dir = "{(workspace / 'tmp').as_posix()}"
[guardian]
root_dir = "{(workspace / 'guardian').as_posix()}"
[semantic]
root_dir = "{(workspace / 'semantic').as_posix()}"
[targets]
include_roots = ["skills"]
[state]
manifest_file = "{(workspace / 'manifest.json').as_posix()}"
[handoff]
root_dir = "{(workspace / 'handoff').as_posix()}"
""", encoding="utf-8")
    return config


def generate(root: Path, count: int, turns: int) -> None:
    folder = root / "sessions" / "2026" / "01" / "01"
    folder.mkdir(parents=True)
    for i in range(count):
        sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"synthetic-handoff/{i}"))
        rows = [{"type": "session_meta", "payload": {"id": sid, "cwd": "C:/synthetic"}}]
        rows.extend({"type": "event", "n": n} for n in range(turns))
        (folder / f"rollout-2026-01-01T00-00-00-{sid}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def measure(config: Path) -> dict:
    spans = {}

    def progress(phase, done, total):
        now = time.perf_counter()
        first, _ = spans.get(phase, (now, now))
        spans[phase] = (first, now)

    tracemalloc.start()
    start = time.perf_counter()
    try:
        result = run_handoff(config, close_codex=False, wait_seconds=0, progress=progress)
        if result.steps_not_done or result.deferred:
            raise RuntimeError(f"Incomplete synthetic handoff: {result.steps_not_done}, {result.deferred}")
        elapsed = time.perf_counter() - start
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {"seconds": round(elapsed, 3), "parent_python_peak_bytes": peak,
            "progress_spans_seconds": {k: round(b - a, 3) for k, (a, b) in spans.items()},
            "files_written": result.sync_actions, "chats_written": result.session_actions}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--turns", type=int, default=10)
    parser.add_argument("--scratch", type=Path, default=Path(".local-research"))
    args = parser.parse_args()
    if args.count < 1 or args.turns < 1:
        parser.error("count and turns must be positive")
    args.scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="handoff-bench-", dir=args.scratch) as temporary:
        root = Path(temporary).resolve()
        a = make_profile(root, "a")
        b = make_profile(root, "b")
        source = root / "a" / "codex"
        generate(source, args.count, args.turns)
        baseline = root / "copy-baseline"
        start = time.perf_counter()
        shutil.copytree(source, baseline)
        copy_seconds = time.perf_counter() - start
        files = [p for p in source.rglob("*") if p.is_file()]
        fixture_bytes = sum(p.stat().st_size for p in files)
        with patch("codexsync.app._make_safety_gate", return_value=SyntheticStoppedGate()), \
             patch("codexsync.app.cache_dir", return_value=root / "cache"), \
             patch("codexsync.app._project_hash_cache_root", return_value=root / "hash-cache"):
            first = measure(a)
            received = measure(b)
            sample = next(source.rglob("*.jsonl"))
            with sample.open("a", encoding="utf-8") as handle:
                handle.write('{"type":"event","n":"delta"}\n')
            delta = measure(a)
        print(json.dumps({"files": len(files), "fixture_bytes": fixture_bytes,
                          "plain_copy_seconds": round(copy_seconds, 3), "publish": first,
                          "receive": received, "delta_publish": delta,
                          "limitations": "synthetic gate; warm filesystem; no Codex or network"}, indent=2))


if __name__ == "__main__":
    main()
