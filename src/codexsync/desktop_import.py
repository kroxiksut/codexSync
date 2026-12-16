"""Confirmed, additive import for the paired Windows desktop catalogues."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from . import native_registry as native
from .exceptions import FailSafeError
from .native_registry import require
from .project_import import SATISFIED, _inspect_root
from .project_sync import root_key

ORDER = "unified-sidebar-project-order-v1"
ASSIGNMENTS = "thread-project-assignments"
MEMBERS = "thread-project-membership-host-ids"


def _setting(db, key, default):
    row = db.execute("SELECT value FROM desktop.settings WHERE scope='global' AND key=?", (key,)).fetchone()
    value = json.loads(row[0], object_pairs_hook=native._pairs) if row else default
    require(isinstance(value, type(default)), f"Invalid {key}")
    return value


def _write(db, home, items):
    projects = _setting(db, "local-projects", {})
    order = _setting(db, "project-order", [])
    hosts = _setting(db, native.HOST_MAP, {})
    assignments = _setting(db, ASSIGNMENTS, {})
    members = _setting(db, MEMBERS, {})
    unbound = _setting(db, "projectless-thread-ids", [])
    host = next((name for name in hosts if name.startswith("local:") and
                 root_key(name[6:]) == root_key(str(home.absolute()))), "local:" + str(home.absolute()))
    mapping = hosts.setdefault(host, {})
    rows = db.execute("SELECT scope,value FROM desktop.settings WHERE key=?", (ORDER,)).fetchall()
    require(len(rows) == 1 and rows[0][0].startswith("electron-owner-atoms:"),
            "Cannot identify one desktop sidebar owner")
    scope, raw = rows[0]
    sidebar = json.loads(raw)
    require(isinstance(sidebar, list) and all(isinstance(entry, str) for entry in sidebar),
            "Invalid sidebar order")
    position = db.execute("SELECT coalesce(max(position),-1) FROM main.projects").fetchone()[0]
    now = time.time_ns() // 1_000_000
    for item in items:
        key = item.project_key
        paths = [root.destination for root in item.roots]
        if item.create_project:
            require(str(uuid.UUID(key)) == key and key not in mapping and key not in projects,
                    "Invalid or occupied portable project identifier")
            # UUIDv7 stores Unix milliseconds followed by version, variant and random bits.
            random_bits = uuid.uuid4().int & ((1 << 76) - 1)
            pid = str(uuid.UUID(int=(now << 80) | (7 << 76) | random_bits))
            position += 1
            db.execute("INSERT INTO main.projects(id,name,position,created_at_ms,updated_at_ms) VALUES(?,?,?,?,?)",
                       (pid, item.name, position, now, now))
            db.executemany("INSERT INTO main.project_roots(project_id,position,path) VALUES(?,?,?)",
                           [(pid, index, path) for index, path in enumerate(paths)])
            db.execute("INSERT INTO main.project_idempotency_keys(key,project_id,created_at_ms) VALUES(?,?,?)",
                       (key, pid, now))
            mapping[key] = pid
            projects[key] = dict(id=key, name=item.name, rootPaths=paths, createdAt=now, updatedAt=now)
            order.append(key)
            token = "codex:project:" + key
            require(token not in sidebar, "Stale sidebar entry")
            sidebar.append(token)
        for chat in item.chats:
            if chat.status in SATISFIED:
                continue
            tid = chat.thread_id
            require(chat.status == "READY" and assignments.get(tid) is None
                    and members.get(tid, "local") == "local" and tid not in unbound,
                    "Chat has a protected desktop assignment")
            updated = db.execute("UPDATE main.threads SET project_id=? WHERE id=? AND project_id IS NULL",
                                 (mapping[key], tid))
            require(updated.rowcount == 1, "Chat assignment changed")
            assignments[tid] = {"projectKind": "local", "projectId": key}
            members[tid] = "local"
    for key, value in (("local-projects", projects), ("project-order", order), (native.HOST_MAP, hosts),
                       (ASSIGNMENTS, assignments), (MEMBERS, members)):
        db.execute("""INSERT INTO desktop.settings(scope,key,value) VALUES('global',?,?)
                      ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value""", (key, json.dumps(value)))
    db.execute("UPDATE desktop.settings SET value=? WHERE scope=? AND key=?", (json.dumps(sidebar), scope, ORDER))


@contextmanager
def _new_folders():
    created = {}
    try:
        yield created
    except BaseException:
        for folder, identity in reversed(created.items()):
            with suppress(OSError):
                if _inspect_root(folder, ()) == ("EXISTS", identity):
                    folder.rmdir()
        raise


def _prepare_folder(root, created):
    path = Path(root.destination)
    if root.status == "EXISTS":
        require(_inspect_root(path, ())[0] == "EXISTS", "Project folder changed")
        return
    for folder in (*reversed(path.parents), path):
        if folder == folder.parent:
            continue
        status, _ = _inspect_root(folder, ())
        if status == "EXISTS":
            require(folder != path or folder in created, "Project folder appeared during import")
            continue
        require(status == "CREATE_DIRECTORY", "Unsafe project folder")
        folder.mkdir()
        status, identity = _inspect_root(folder, ())
        require(status == "EXISTS", "Project folder changed during creation")
        created[folder] = identity


def commit(home, items, final_check, expected):
    # SQLite's multi-file super-journal requires rollback mode on both files.
    path = home / "state_5.sqlite"
    final_check()
    require(native.stamp(home) == expected, "Catalogue changed after backup")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("ATTACH DATABASE ? AS desktop", ((home / native.GLOBAL).as_uri() + "?mode=rw",))
            require(db.execute("PRAGMA desktop.journal_mode").fetchone()[0] == "delete",
                    "Unexpected desktop journal mode")
            original = db.execute("PRAGMA main.journal_mode").fetchone()[0]
            require(original in ("wal", "delete"), "Unsupported journal mode")
            try:
                require(db.execute("PRAGMA main.journal_mode=DELETE").fetchone()[0] == "delete",
                        "Could not enable atomic multi-file commit")
                for schema in ("main", "desktop"):
                    db.execute(f"PRAGMA {schema}.synchronous=FULL")
                with _new_folders() as created, db:
                    db.execute("BEGIN EXCLUSIVE")
                    _write(db, home, items)
                    for schema in ("main", "desktop"):
                        require(db.execute(f"PRAGMA {schema}.quick_check").fetchall() == [("ok",)],
                                "Database integrity check failed")
                    final_check()
                    for item in items:
                        for root in item.roots:
                            _prepare_folder(root, created)
                    final_check()
            finally:
                if original == "wal":
                    require(db.execute("PRAGMA main.journal_mode=WAL").fetchone()[0] == "wal",
                            "Check the database journal mode before continuing")
    except (sqlite3.Error, ValueError, OSError, KeyError, TypeError) as exc:
        raise FailSafeError(f"Check the project import and backup before retrying. {exc}") from exc
