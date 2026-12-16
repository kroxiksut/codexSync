"""Read-only Codex desktop registry; never turn a remote id into a local SQLite id.

Local downstream modification, 2026-12-14. Only a portable projection goes to
the separate board. No Codex databases, sidebar settings or history are written.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .exceptions import FailSafeError
from .path_mapping import path_flavor
from .project_sync import (
    Board,
    MergeKind,
    ProjectMergeItem,
    ProjectMergePlan,
    Publication,
    RootMappingAmbiguous,
    RootNotPlaced,
    now_utc,
    publication_path,
    read_board,
    root_key,
    _parse,
    _digest as document_digest,
)
from .fs_links import is_link
from .guardian_models import normalize_machine_id
from .sqlite_audit import _has_pending_frames, _read_only_connect

LOG = logging.getLogger(__name__)
DIRECTORY = "projects-sqlite-v2"
GLOBAL = ".codex-global-state.sqlite"
HOST_MAP = "app-server-project-id-by-legacy-project-id-by-host"
FORMAT = "sqlite-registry-v1"


def active(root: Path) -> bool:
    # Never silently fall back to the legacy writer on a damaged registry.
    marker = root / GLOBAL
    try:
        marker.lstat()
        return True
    except FileNotFoundError:
        return any((root / (GLOBAL + suffix)).exists() for suffix in ("-wal", "-shm", "-journal"))
    except OSError as exc:
        raise FailSafeError("Cannot identify the Codex registry") from exc


def guard(root: Path):
    if active(root):
        raise FailSafeError("SQLite project registry: legacy metadata writes disabled. Edit in Codex.")


def require(ok, why):
    if not ok:
        raise FailSafeError("SQLite project registry: " + why)


def stamp(root):
    paths = [root / name for name in (GLOBAL, "state_5.sqlite")]
    out = []
    for path in paths:
        require(path.is_file() and not path.is_symlink(), "missing/linked " + path.name)
        for suffix in ("", "-wal", "-journal", "-shm"):
            item = path.with_name(path.name + suffix)
            try:
                st = item.lstat()
            except FileNotFoundError:
                out.append(None)
            else:
                require(not is_link(item, st) and item.is_file() and (suffix != "-journal" or not st.st_size), "unsafe sidecar")
                out.append((st.st_ino, st.st_size, st.st_mtime_ns))
    return out


@contextmanager
def reader(path):
    # SQLite can rewrite a stale shared index even with mode=ro. For a
    # nonempty WAL, let it do that only inside a private temporary directory.
    # read() checks the original pair and all sidecars before and after.
    with ExitStack() as stack:
        if _has_pending_frames(path):
            folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="codexsync-wal-")))
            for suffix in ("", "-wal", "-shm"):
                source = path.with_name(path.name + suffix)
                require(not is_link(source, source.lstat()) and source.is_file(), "unsafe WAL input")
                shutil.copyfile(source, folder / source.name, follow_symlinks=False)
            path = folder / path.name
        db = _read_only_connect(path.resolve(), 1.0)
        require(db is not None, "WAL not safe to read; close Codex and retry")
        stack.callback(db.close)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        yield db


def _pairs(pairs):
    out = dict(pairs)
    require(len(out) == len(pairs), "duplicate settings key")
    return out


def _text(x):
    return isinstance(x, str) and bool(x.strip()) and "\x00" not in x


def validate_desktop(settings, projects, ids, mapping):
    """Check the observed local desktop contract without editing either database."""
    entries = settings.get("local-projects", {})
    order = settings.get("project-order", [])
    require(isinstance(entries, dict) and set(entries) == set(projects),
            "desktop local-projects differs from the native catalogue")
    require(isinstance(order, list) and all(_text(x) for x in order)
            and len(order) == len(projects) and set(order) == set(projects),
            "desktop project-order incomplete or duplicated")
    require(mapping == {key: pid for pid, key in ids.items()},
            "desktop host map missing or inconsistent")
    for key, project in projects.items():
        local = entries[key]
        require(isinstance(local, dict) and local.get("id") == key
                and local.get("name") == project["name"], "desktop project identity differs")
        paths = local.get("rootPaths")
        require(isinstance(paths, list) and paths and all(_text(p) for p in paths)
                and [root_key(p) for p in paths] == [root_key(p) for p in project["rootPaths"]],
                "desktop project roots differ")
    return order


def _pending_desktop_assignments(settings, host_path):
    """Recognize explicitly pending assignments for this local host."""
    prefix = "electron-owner-value:app-server-projects-migration-by-host:"
    records = []
    for value, in settings.execute(
        "SELECT value FROM settings WHERE scope='global' AND key GLOB ?", (prefix + "*",)
    ):
        hosts = json.loads(value, object_pairs_hook=_pairs)
        require(isinstance(hosts, dict), "invalid project migration settings")
        records.extend(record for host, record in hosts.items()
                       if host.startswith("local:") and root_key(host[6:]) == host_path)
    if len(records) != 1 or not isinstance(records[0], dict):
        return set()
    record = records[0]
    pending = record.get("pendingThreadAssignmentIds")
    if (type(record.get("version")) is int and record["version"] == 1
            and record.get("projectsMigrated") is True
            and record.get("threadAssignmentsMigrated") is False
            and isinstance(pending, list) and all(_text(tid) for tid in pending)):
        return set(pending)
    return set()


def read(root, *, strict=False, host_root=None, publishing=False):
    try:
        require(
            list(root.glob("state_[0-9]*.sqlite")) == [root / "state_5.sqlite"],
            "expected one state_5.sqlite; unknown or multiple catalogues",
        )
        before = stamp(root)
        with reader(root / GLOBAL) as settings, reader(root / "state_5.sqlite") as db:
            raw_desktop = {}
            for key, value in settings.execute(
                "SELECT key,value FROM settings WHERE scope='global' AND key IN (?,?,?,?)",
                (HOST_MAP, "local-projects", "project-order", "thread-project-assignments"),
            ):
                require(key not in raw_desktop, "duplicate desktop setting")
                raw_desktop[key] = value
            desktop = {key: json.loads(value, object_pairs_hook=_pairs)
                       for key, value in raw_desktop.items() if strict or key == HOST_MAP}
            hosts = desktop.get(HOST_MAP, {})
            require(isinstance(hosts, dict), "invalid host map")
            host_path = root_key(str((host_root or root).absolute()))
            local = [
                mapping
                for host, mapping in hosts.items()
                if host.startswith("local:") and root_key(host[6:]) == host_path
            ]
            require(len(local) <= 1 and all(isinstance(m, dict) for m in local), "ambiguous host")
            mapping = local[0] if local else {}
            require(all(_text(k) and _text(v) for k, v in mapping.items()), "invalid host identifiers")
            reverse = {v: k for k, v in mapping.items()}
            require(len(reverse) == len(mapping), "ambiguous project identity")
            keys = {}
            for key, pid in db.execute("SELECT key,project_id FROM project_idempotency_keys"):
                require(_text(key) and _text(pid), "invalid idempotency key")
                keys.setdefault(pid, set()).add(key)
            roots = {}
            for pid, path, pos in db.execute(
                "SELECT project_id,path,position FROM project_roots ORDER BY position"
            ):
                slots = roots.setdefault(pid, {})
                require(
                    _text(path) and path_flavor(path) and isinstance(pos, int) and pos not in slots,
                    "invalid root or duplicate position",
                )
                slots[pos] = path
            ids, projects = {}, {}
            for pid, name in db.execute("SELECT id,name FROM projects ORDER BY position,id"):
                require(_text(pid) and _text(name) and pid not in ids, "invalid project")
                # The desktop's host map outranks arbitrary import request keys.
                candidates = keys.get(pid, set())
                key = reverse.get(pid)
                if key is None:
                    require(len(candidates) <= 1, "multiple idempotency keys without a host map")
                    key = next(iter(candidates), "native:" + hashlib.sha256(pid.encode()).hexdigest())
                require(key not in projects and mapping.get(key, pid) == pid, "duplicate portable id")
                ids[pid] = key
                projects[key] = {"id": key, "name": name, "rootPaths": list(roots.get(pid, {}).values())}
            orphan_ids = keys.keys() - ids.keys()
            if orphan_ids:
                # Desktop retains both the idempotency key and host mapping
                # after deleting a project. Require the exact pair and verify
                # the remaining desktop catalogue before ignoring it.
                require(all(pid in reverse and keys[pid] == {reverse[pid]} for pid in orphan_ids),
                        "orphan import key")
                if not strict:
                    desktop = {key: json.loads(value, object_pairs_hook=_pairs)
                               for key, value in raw_desktop.items()}
                mapping = {key: pid for key, pid in mapping.items() if pid not in orphan_ids}
            require(all(mapping.get(k, pid) == pid for pid, ks in keys.items() for k in ks),
                    "import key conflicts with host map")
            if publishing and projects:
                require(bool(mapping), "missing local desktop mapping, publication refused")
            if strict or orphan_ids:
                order = validate_desktop(desktop, projects, ids, mapping)
                projects = {key:projects[key] for key in order}
            require(roots.keys() <= ids.keys(), "orphan project root")
            bindings, seen = {}, set()
            for tid, pid in db.execute("SELECT id,project_id FROM threads ORDER BY id"):
                require(_text(tid) and tid not in seen, "invalid or duplicate chat")
                seen.add(tid)
                if pid is not None:
                    require(pid in ids, "orphan chat binding")
                    bindings[tid] = ids[pid]
            desktop_only = set()
            pending_unindexed = set()
            if strict or orphan_ids:
                pending = _pending_desktop_assignments(settings, host_path)
                assignments = desktop.get("thread-project-assignments", {})
                require(isinstance(assignments, dict), "invalid desktop assignments")
                for tid, assignment in assignments.items():
                    if assignment is None:
                        continue
                    require(isinstance(assignment, dict), "unrecognised desktop assignment")
                    kind = assignment.get("projectKind")
                    key = assignment.get("projectId")
                    require(kind in ("local", "app-server", "remote") and _text(key),
                            "unknown desktop assignment kind or identifier")
                    if kind == "remote":
                        continue
                    expected = ids.get(key) if kind == "app-server" else key
                    if kind == "local" and tid in pending and tid not in bindings and key in projects:
                        if tid not in seen:
                            pending_unindexed.add(tid)
                            continue
                        bindings[tid] = key
                        desktop_only.add(tid)
                    require(expected in projects and bindings.get(tid) == expected,
                            "desktop binding disagrees with threads.project_id for " + tid)
        require(before == stamp(root), "database changed during read")
        return View(projects, bindings, seen, ids, desktop_only, pending_unindexed,
                    {reverse[pid] for pid in orphan_ids})
    except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError) as exc:
        raise FailSafeError("Cannot read SQLite project registry: " + str(exc)) from exc


@dataclass
class View:
    projects: dict
    bindings: dict
    seen: set
    ids: dict
    desktop_only: set[str] = field(default_factory=set)
    pending_unindexed: set[str] = field(default_factory=set)
    removed_import_keys: set[str] = field(default_factory=set)

    def state(self):
        return {
            "local-projects": self.projects,
            "project-order": list(self.projects),
            "thread-project-assignments": {
                tid: {"projectId": key, "projectKind": "local"} for tid, key in self.bindings.items()
            },
        }

    def publication(self, machine):
        return Publication(
            machine,
            FORMAT,
            self.projects,
            tuple(self.projects),
            (),
            self.bindings,
            published_at_utc=now_utc(),
        )


def state_for(source, *, strict=False):
    if active(source.parent):
        return read(source.parent, strict=strict).state()
    return json.loads(source.read_bytes().decode("utf-8-sig"))


def preview(view, board, machine, mapper):
    require(not board.unreadable, "incomplete shared project file; wait for OneDrive")
    require(not any(m != machine and m.casefold() == machine.casefold() for m in board.publications),
            "machine name differs only by case")
    pub = view.publication(machine)
    peers = board.others(machine)
    items, notes = [], []
    for peer in peers:
        require(peer.schema_id == FORMAT, "unknown shared project format")
        for key, entry in sorted(peer.projects.items()):
            mine = view.projects.get(key)
            require(_text(entry.get("name")) and entry.get("id") == key, "malformed remote project")
            roots = entry.get("rootPaths")
            require(
                isinstance(roots, list) and all(_text(r) and path_flavor(r) for r in roots),
                "invalid remote roots",
            )
            codes = []
            if not mine:
                codes.append("NOT_REGISTERED_LOCALLY")
            else:
                try:
                    there = [root_key(mapper(peer.machine, r)) for r in roots]
                except (RootMappingAmbiguous, RootNotPlaced):
                    codes.append("AMBIGUOUS_MAPPING")
                else:
                    if there != [root_key(r) for r in mine["rootPaths"]]:
                        codes.append("LOCAL_ROOTS_DIFFER")
            items.append(
                ProjectMergeItem(
                    peer.machine,
                    key,
                    MergeKind.AMBIGUOUS if codes else MergeKind.MATCHED,
                    key if mine else None,
                    str(entry.get("name", "")),
                    tuple(roots),
                    tuple(codes),
                )
            )
        for tid, key in sorted(peer.bindings.items()):
            require(key in peer.projects, "unresolved remote binding")
            if view.bindings.get(tid) == key:
                continue
            status = (
                "NOT_REGISTERED_LOCALLY"
                if key not in view.projects
                else "NOT_INDEXED_HERE"
                if tid not in view.seen
                else "LOCAL_BINDING_KEPT"
                if tid in view.bindings
                else "ASSIGN_IN_CODEX"
            )
            notes.append((peer.machine, tid, peer.projects[key]["name"], status))
    state = [
        machine,
        pub.content,
        heads_of(board),
        view.ids,
        sorted(view.seen),
        [(p.machine, p.content) for p in peers],
        [i.codes for i in items],
        notes,
    ]
    digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    return ProjectMergePlan(machine, tuple(items), {}, False, False, 0, digest, plan_id=digest[:32]), tuple(
        notes
    )


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def board_at(root: Path) -> Board:
    """Immutable first publication plus a chain of revisions per machine.

    Each revision is named by the digest of its predecessor. Two writers
    racing for the same slot cannot replace one another. A missing ancestor,
    renamed conflict copy or fork makes the whole reading indeterminate.
    """
    if root.name != DIRECTORY:
        return read_board(root)
    try:
        try:
            require(not is_link(root, root.lstat()), "linked registry folder")
        except FileNotFoundError:
            return Board({})
        heads, revisions, names = {}, {}, set()
        receipts = {}
        for path in sorted(root.iterdir()):
            if path.name.startswith(".") and path.name.endswith(".codexsync.tmp"):
                continue
            require(not is_link(path, path.lstat()) and path.is_file(), "unsafe publication")
            require(path.suffix in (".json", ".revision"), "unexpected registry entry")
            data = path.read_bytes()
            raw = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs)
            owner = raw.get("machine") if isinstance(raw, dict) else None
            require(_text(owner) and normalize_machine_id(owner) == owner, "invalid owner")
            entry = _parse(raw, expected_machine=owner)
            receipts[path.name] = (len(data), _digest(data))
            require(entry.schema_id == FORMAT and not entry.removed, "unknown publication format")
            if path.suffix == ".json":
                require(path.stem == owner and owner.casefold() not in names, "machine name collision")
                names.add(owner.casefold())
                heads[owner] = (entry, _digest(data))
            else:
                require(len(path.stem) == 64 and path.stem not in revisions
                        and raw.get("previous") == path.stem, "invalid or renamed revision")
                revisions[path.stem] = (entry, _digest(data))
        for machine, (_, digest) in heads.items():
            while digest in revisions:
                entry, digest = revisions.pop(digest)
                require(entry.machine == machine, "revision belongs to another machine")
                heads[machine] = (entry, digest)
        require(not revisions, "incomplete revision history; wait for cloud delivery")
        return NativeBoard(
            {m: p for m, (p, _) in heads.items()}, {},
            {m: h for m, (_, h) in heads.items()}, receipts,
        )
    except (OSError, ValueError, UnicodeError, RecursionError, TypeError) as exc:
        raise FailSafeError(f"Cannot read shared project registry: {exc}") from exc


@dataclass(frozen=True, slots=True)
class NativeBoard(Board):
    heads: dict[str, str] = field(default_factory=dict)
    receipts: dict[str, tuple[int, str]] = field(default_factory=dict)


def heads_of(board):
    return board.heads if isinstance(board, NativeBoard) else {}


def _install(staged, destination):
    # Windows rename fails on an existing destination. POSIX rename replaces
    # it, so there use an exclusive hard link and unlink only our staging file.
    if os.name == "nt":
        os.rename(staged, destination)
    else:
        os.link(staged, destination)


def publish(root, machine, view, board, before_commit):
    pub = view.publication(machine)
    old = board.own(machine)
    if old and old.content == pub.content:
        return False
    expected = heads_of(board)
    previous = expected.get(machine)
    target = root / (previous + ".revision") if previous else publication_path(root, machine)
    body = pub.to_json()
    if previous:
        body.pop("entry_digest")
        body["previous"] = previous
        body["entry_digest"] = document_digest(body)
    payload = (json.dumps(body, sort_keys=True, ensure_ascii=False) + "\n").encode()
    staging = root / f".{uuid.uuid4().hex}.codexsync.tmp"
    root.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with staging.open("xb") as out:
            created = True
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        require(staging.read_bytes() == payload, "staging verification failed")
        require(heads_of(board_at(root)) == expected, "shared registry changed")
        before_commit()
        _install(staging, target)
        current = board_at(root)
        require(heads_of(current).get(machine) == _digest(payload), "publication verification failed")
        require(all(heads_of(current).get(m) == h for m, h in expected.items() if m != machine),
                "peer changed during publication")
        LOG.info("Published immutable project revision %s", target.name)
        return True
    except OSError as exc:
        raise FailSafeError(f"Cannot publish SQLite project list: {exc}") from exc
    finally:
        if created:
            staging.unlink(missing_ok=True)
