"""Compare codexSync's read-only catalogue diagnostics on synthetic profiles.

Run python -m scripts.experiments.catalogue_evidence from the repository root.
Every fixture lives under a new temporary directory. No Codex process is used.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import platform
import sqlite3
import tempfile
import time
import tomllib
import uuid

from codexsync import __version__
from codexsync.preflight import session_visibility
from codexsync.session_catalog import scan_sessions
from codexsync.sqlite_audit import PlacementStatus, read_thread_names
from codexsync.sqlite_observation import observe_sqlite


def _id(index: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"codexsync-catalogue/{index}"))


def _rollout(root: Path, index: int, *, page: bool = False) -> Path:
    day = "02" if page else "01"
    folder = "archived_sessions" if index == 2 else f"sessions/2026/01/{day}"
    suffix = f"_{_id(-1)}" if page else ""
    return root / folder / f"rollout-2026-01-{day}T00-00-00-{_id(index)}{suffix}.jsonl"


def _write_rollout(root: Path, index: int, *, page: bool = False, base_size: int = 0) -> int:
    path = _rollout(root, index, page=page)
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"id": _id(index), "cwd": "C:/sample/team/project", "history_mode": "paginated"}
    if index == 1:
        meta["parent_thread_id"] = _id(0)
    if page:
        meta["session_id"] = _id(index)
        meta["history_base"] = {"thread_id": _id(index), "end_ordinal_exclusive": 2,
                                "end_byte_offset": base_size}
    ordinal = 2 if page else 0
    message = "continuation" if page else "x" * (32, 512, 8192)[index % 3]
    rows = ({"type": "session_meta", "ordinal": ordinal, "payload": meta},
            {"type": "event_msg", "ordinal": ordinal + 1,
             "payload": {"type": "user_message", "message": message}})
    data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    with path.open("xb") as stream:
        return stream.write(data)


def _catalogue(root: Path, count: int, case: str) -> None:
    """Make a fresh fixture. The WAL variants are detached before observation."""
    if case == "absent":
        return
    wal = case in ("wal", "wal_without_shm")
    database = root / "state_5.sqlite"
    source = root.parent / "writer.sqlite"
    with closing(sqlite3.connect(source if wal else ":memory:")) as db:
        if case == "unknown_schema":
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, future_path TEXT)")
            database.write_bytes(db.serialize())
            return
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, archived INTEGER, "
                   "name TEXT, title TEXT)")
        db.execute("CREATE TABLE backfill_state (id INTEGER PRIMARY KEY, status TEXT)")
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO backfill_state VALUES (1, 'complete')")
        indexes = [3] if case == "target_only" else range(0 if case == "empty" else count)
        for index in indexes:
            path = _rollout(root, index, page=index == 0 and case in ("latest", "orphan"))
            if index == 0 and case == "wrong_path":
                path = _rollout(root, 1)
            if index == 0 and case == "foreign_path":
                path = root.parent / "other" / path.name
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, 'fallback')",
                       (_id(index), str(path), index == 2, f"sample {index}"))
        db.commit()
        if not wal:
            database.write_bytes(db.serialize())
        else:
            # Keep all rows in the WAL. Close the writer before the diagnostic
            # opens the detached set, so its locks belong to a different file.
            for suffix in ("", "-wal", "-shm") if case == "wal" else ("", "-wal"):
                database.with_name(database.name + suffix).write_bytes(
                    source.with_name(source.name + suffix).read_bytes())
    if case not in ("empty", "target_only"):
        with closing(sqlite3.connect(":memory:")) as history:
            history.execute("CREATE TABLE thread_history_projection_state (thread_id TEXT)")
            history.execute("INSERT INTO thread_history_projection_state VALUES (?)", (_id(0),))
            history.commit()
            (root / "thread_history_2.sqlite").write_bytes(history.serialize())


def _fingerprint(root: Path) -> dict:
    return {path.relative_to(root): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).digest())
            for path in root.rglob("*") if path.is_file()}


def _measure(root: Path, count: int, case: str) -> dict:
    before = _fingerprint(root)
    start = time.perf_counter()
    catalog = scan_sessions(root)
    scanned = time.perf_counter()
    observation = observe_sqlite(root)
    placements = observation.placements
    result = session_visibility(catalog, placements)
    checked = time.perf_counter()
    known = result.status is PlacementStatus.AVAILABLE
    # read_thread_names opens SQLite directly. Keep the WAL cases strictly
    # on the in-memory observer so even shared-index timestamps stay intact.
    names = None
    if known and not (root / "state_5.sqlite-wal").exists():
        names = read_thread_names(root)
    if _fingerprint(root) != before:
        raise RuntimeError(f"fixture changed during {case}")
    expected = {_id(i): (f"sample {i}", "fallback") for i in range(count)}
    if {item.session_id for item in catalog.descriptors} != expected.keys():
        raise RuntimeError(f"unexpected rollout identities during {case}")
    if case == "empty":
        expected = {}
    elif case == "target_only":
        expected = {_id(3): expected[_id(3)]}
    if known and (placements.by_session.keys() != expected.keys()
                  or placements.projected != {_id(0)} & expected.keys()
                  or placements.archived != {_id(2)} & expected.keys()):
        raise RuntimeError(f"unexpected catalogue identities during {case}")
    if names is not None and (names.status is not PlacementStatus.AVAILABLE or names.rows != expected):
        raise RuntimeError(f"unexpected chat names during {case}")
    return {
        "case": case, "files": len(catalog.descriptors),
        "bytes": sum(item.byte_count for item in catalog.descriptors),
        "children": sum(item.parent_id is not None for item in catalog.valid),
        "status": result.status.value, "codes": placements.codes,
        "backfill": observation.backfill.backfill,
        "rows": len(placements.by_session) if known else None,
        "archived": len(placements.archived) if known else None,
        "names": len(names.rows) if names is not None else None,
        "history": placements.history.value if known else None,
        "projected": len(placements.projected) if placements.history is PlacementStatus.AVAILABLE else None,
        **{key: getattr(result, key) if known else None for key in
           ("chats", "unlisted", "elsewhere", "older_pages", "unknown_paths", "unresolved_files")},
        "latest_turn_opened": None,
        "scan_ms": round((scanned - start) * 1000, 2),
        "catalogue_ms": round((checked - scanned) * 1000, 2),
    }


def _profile(count: int, case: str) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="cs579-", dir=Path.cwd()) as temp:
        root = Path(temp) / "profile"
        root.mkdir()
        for index in range(count):
            if index or case != "orphan":
                _write_rollout(root, index)
        if case in ("latest", "orphan"):
            size = _rollout(root, 0).stat().st_size if case == "latest" else 1
            _write_rollout(root, 0, page=True, base_size=size)
        if case == "duplicate":
            # Two different histories claim the same initial branch.
            path = _rollout(root, 0)
            path.with_name("copy-" + path.name).write_bytes(
                path.read_bytes() + b'{"type":"event_msg","ordinal":2,"payload":{}}\n')
        _catalogue(root, count, case)
        rows = [_measure(root, count, case)]
        if case == "populated":
            rows.append(_measure(root, count, "repeat"))
            _write_rollout(root, 0, page=True, base_size=_rollout(root, 0).stat().st_size)
            rows.extend((_measure(root, count, "delta"), _measure(root, count, "retry")))
    if Path(temp).exists():
        raise RuntimeError("temporary profile survived cleanup")
    return rows


def series(count: int) -> list[dict]:
    if count < 4:
        raise ValueError("at least four chats are required")
    return _profile(count, "empty") + _profile(count, "populated")


def controls() -> list[dict]:
    cases = ("absent", "target_only", "latest", "wrong_path", "foreign_path", "duplicate", "orphan",
             "unknown_schema", "wal", "wal_without_shm")
    return [_profile(4, case)[0] for case in cases]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--counts", type=int, nargs="+", default=[50, 719, 720, 721, 3709])
    args = parser.parse_args()
    if min(args.counts) < 4:
        parser.error("each count must be at least four")
    project = Path(__file__).resolve().parents[2] / "pyproject.toml"
    version = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
    print(json.dumps({"experiment": "synthetic catalogue diagnostics",
                      "checkout_version": version, "installed_metadata": __version__,
                      "os": platform.platform(), "python": platform.python_version(),
                      "sqlite": sqlite3.sqlite_version, "cache": "warm", "codex": None,
                      "startup_ms": None, "indexing_ms": None, "open_chat_ms": None}), flush=True)
    for row in controls():
        print(json.dumps(row), flush=True)
    for count in args.counts:
        for row in series(count):
            print(json.dumps({"initial_files": count, **row}), flush=True)


if __name__ == "__main__":
    main()
