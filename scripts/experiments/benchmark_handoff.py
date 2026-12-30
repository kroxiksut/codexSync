"""Measure local synthetic handoffs. Never launches Codex or uses a real profile.

The stopped-process gate is a test double confined to generated temporary
profiles. Timings exclude cloud transport. Progress spans can overlap and are
not a partition of elapsed time. Optional detailed timings include I/O and
exclude work done in child processes. Fixture bytes and process I/O are
reported separately.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from functools import wraps
import json
import os
from pathlib import Path
import shutil
import tempfile
from threading import Lock
import time
import tracemalloc
from unittest.mock import patch
import uuid

from codexsync import app, semantic_store, session_catalog, sync_engine
from codexsync.app import run_handoff
from codexsync.jsonl_codec import JsonlCodec, codec_of, open_jsonl
from codexsync.safety_gate import ProcessState, SafetyDecision


class SyntheticStoppedGate:
    def check(self, operation, *, final=False):
        return SafetyDecision(operation, ProcessState.STOPPED, True, "synthetic fixture")

    def require(self, operation, *, final=False):
        return self.check(operation, final=final)


def process_io() -> tuple[int, int] | None:
    """Logical process I/O bytes, when the OS exposes them. Excludes children."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_ulonglong) for name in (
                    "read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes",
                )]

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            kernel.GetProcessIoCounters.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters))
            kernel.GetProcessIoCounters.restype = wintypes.BOOL
            counters = Counters()
            if not kernel.GetProcessIoCounters(kernel.GetCurrentProcess(), ctypes.byref(counters)):
                return None
            return counters.read_bytes, counters.write_bytes
        if os.name == "posix":
            values = dict(line.split(":", 1) for line in Path("/proc/self/io").read_text().splitlines())
            return int(values["rchar"]), int(values["wchar"])
    except (OSError, KeyError, ValueError, AttributeError):
        pass
    return None


def io_difference(before: tuple[int, int] | None, after: tuple[int, int] | None) -> dict | None:
    if before is None or after is None or any(end < start for start, end in zip(before, after)):
        return None
    return {"read_bytes": after[0] - before[0], "written_bytes": after[1] - before[1]}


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


def detailed_timings(stack: ExitStack) -> dict:
    """Accumulate caller-observed time for diagnostic points, including nesting."""
    measurements = {}
    lock = Lock()

    def instrument(module, name, label):
        original = getattr(module, name)

        @wraps(original)
        def timed(*args, **kwargs):
            point = label(args) if callable(label) else label
            start = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                elapsed = time.perf_counter() - start
                with lock:
                    values = measurements.setdefault(point, [0, 0.0])
                    values[0] += 1
                    values[1] += elapsed

        stack.enter_context(patch.object(module, name, timed))

    instrument(app, "_record_semantic_manifest", "semantic_manifest")
    instrument(app, "_rebuild_transfer_plan", "rebuild_chat_plan")
    instrument(app, "_full_sync_chat_plan", "initial_chat_plan")
    instrument(app, "_verify_transferred_branches", "verify_written_chats")
    instrument(semantic_store, "_write_json", "semantic_json_write_and_flush")
    instrument(session_catalog, "_scan_catalogs", "catalog_scan")
    instrument(session_catalog, "_find_sessions", "enumerate_sessions")
    instrument(session_catalog, "_read_catalog_jobs", "read_catalog_jobs")
    instrument(session_catalog, "matches_session_scan", "check_scan_observation")
    instrument(
        session_catalog, "_scan_jsonl",
        lambda args: "parse_plain_chat" if codec_of(args[0]) is JsonlCodec.NONE else "decode_and_parse_chat",
    )
    instrument(sync_engine, "_sha256_stream", "hash_file_stream")
    return measurements


def decode_mirror(root: Path) -> dict:
    """Read compressed mirror files after the handoffs, without parsing or hashing."""
    paths = [
        path for path in (root / "sessions").rglob("*")
        if codec_of(path) not in (JsonlCodec.NONE, None) and path.is_file()
    ]
    decoded_bytes = 0
    before_io = process_io()
    start = time.perf_counter()
    for path in paths:
        with open_jsonl(path) as handle:
            while chunk := handle.read(64 * 1024):
                decoded_bytes += len(chunk)
    elapsed = time.perf_counter() - start
    return {
        "seconds": round(elapsed, 3), "compressed_files": len(paths), "decoded_bytes": decoded_bytes,
        "process_io": io_difference(before_io, process_io()),
    }


def measure(config: Path, *, trace_allocations: bool = True, detail: bool = False) -> dict:
    spans = {}

    def progress(phase, done, total):
        now = time.perf_counter()
        first, _ = spans.get(phase, (now, now))
        spans[phase] = (first, now)

    with ExitStack() as stack:
        timings = detailed_timings(stack) if detail else None
        if trace_allocations:
            tracemalloc.start()
            stack.callback(tracemalloc.stop)
        before_io = process_io()
        start = time.perf_counter()
        result = run_handoff(config, close_codex=False, wait_seconds=0, progress=progress)
        if result.steps_not_done or result.deferred:
            raise RuntimeError(f"Incomplete synthetic handoff: {result.steps_not_done}, {result.deferred}")
        elapsed = time.perf_counter() - start
        after_io = process_io()
        peak = tracemalloc.get_traced_memory()[1] if trace_allocations else None
    report = {
        "seconds": round(elapsed, 3), "parent_python_peak_bytes": peak,
        "process_io": io_difference(before_io, after_io),
        "progress_spans_seconds": {k: round(b - a, 3) for k, (a, b) in spans.items()},
        "time_to_first_progress_seconds": round(min(a for a, _ in spans.values()) - start, 3) if spans else None,
        "files_written": result.sync_actions, "chats_written": result.session_actions,
    }
    if timings is not None:
        report["diagnostic_calls"] = {
            name: {"calls": values[0], "seconds": round(values[1], 3)}
            for name, values in sorted(timings.items())
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--turns", type=int, default=10)
    parser.add_argument("--scratch", type=Path, default=Path(".local-research"))
    parser.add_argument("--no-tracemalloc", action="store_true", help="Measure time without Python allocation tracing.")
    parser.add_argument("--detail", action="store_true", help="Report nested scan/check timings and a separate mirror decode.")
    parser.add_argument("--repeat-unchanged", action="store_true", help="Repeat the handoff after the delta without edits.")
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
        before_copy_io = process_io()
        start = time.perf_counter()
        shutil.copytree(source, baseline)
        copy_seconds = time.perf_counter() - start
        copy_io = io_difference(before_copy_io, process_io())
        files = [p for p in source.rglob("*") if p.is_file()]
        fixture_bytes = sum(p.stat().st_size for p in files)
        with patch("codexsync.app._make_safety_gate", return_value=SyntheticStoppedGate()), \
             patch("codexsync.app.cache_dir", return_value=root / "cache"), \
             patch("codexsync.app._project_hash_cache_root", return_value=root / "hash-cache"):
            options = {"trace_allocations": not args.no_tracemalloc, "detail": args.detail}
            first = measure(a, **options)
            received = measure(b, **options)
            sample = min(source.rglob("*.jsonl"))
            with sample.open("a", encoding="utf-8") as handle:
                handle.write('{"type":"event","n":"delta"}\n')
            delta = measure(a, **options)
            repeated = measure(a, **options) if args.repeat_unchanged else None
        report = {
            "files": len(files), "fixture_bytes": fixture_bytes,
            "plain_copy_seconds": round(copy_seconds, 3), "plain_copy_process_io": copy_io,
            "publish": first, "receive": received, "delta_publish": delta,
            "limitations": "synthetic gate; warm filesystem; process I/O excludes children; no Codex or network",
        }
        if repeated is not None:
            report["repeat_unchanged"] = repeated
        if args.detail:
            report["decode_mirror"] = decode_mirror(root / "workspace" / "sync")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
