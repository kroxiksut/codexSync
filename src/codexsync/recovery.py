"""Ways out of an interrupted mutation.

``JournalStore.begin`` refuses to start a mutation while an earlier one is
still non-terminal, which is what protects a half-applied state from being
mutated further.  Without a way to close that journal the protection becomes a
dead end: every later ``sync``/``restore``/``repair-projects apply`` fails and
the only remedy is deleting the journal by hand.  This module provides the two
supported exits.

Both rely on the same ordering guarantee. ``SyncEngine.execute`` (and
``app.commit_global_state``) moves the journal to ``COMMITTING`` before the
first destination is replaced, so a journal still ``PREPARED`` or
``BACKED_UP`` proves nothing was. Once the commit started, a missing
manifest may have been lost after the first replace.

A snapshot the journal names but that is *gone* proves nothing (CS-294): the
backup directory may be shared with another machine whose retention removed
it, so a rollback refuses instead of reporting that nothing was overwritten.

Rollback is planned and proven before anything is written (CS-292), and the
journal it undoes stays open until the rollback's own journal is
``COMMITTED`` (CS-491). Only the machine that ran an operation rolls it back:
the journals folder is shared, and another machine's backup holds that
machine's files (CS-486). Rollback follows the journal's family: files of a
sync or restore go back through the restore envelope, each into the side its
manifest entry records (CS-293); the global state goes back through
``app.commit_global_state``; a session transfer is not rolled back at all
(see ``_rollback_refusal``).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import shutil
import stat
from typing import Mapping
import zipfile

from .config import load_config
from .cancellation import OperationRolledBack
from .exceptions import ConfigError, FailSafeError
from .guardian_models import ValidationStatus, holds_no_projects
from .guardian_restore import carries_project_state
from .guardian_schema import validate_global_state_references
from .models import AppConfig, DeleteAction, DestinationPrecondition, SyncPlan
from .mutation_journal import (
    BEFORE_COMMIT,
    GLOBAL_STATE_FAMILIES,
    TERMINAL,
    JournalState,
    JournalStore,
    MutationJournal,
    _plain_name,
    global_state_guard,
    owned_by,
    rollback_roots_id,
    snapshot_belongs_to,
)
from .operation_lock import OperationLock
from .restore import (
    _backup_manifest_path,
    _build_restore_plan_from_snapshot,
    _is_supported_snapshot,
    _verify_backup_snapshot,
    execute_restore_plan,
    read_backup_manifest_sides,
)
from .runtime import _hash_file, _is_plain_copy_candidate, _make_safety_gate, _require_mutation_compatible_config
from .sync_engine import _destination_parent, _identity, _sha256_reader
from .safety_gate import OperationKind
from .state_locator import locate_local_state_dir

LOG = logging.getLogger(__name__)


class RecoveryAction(str, Enum):
    #: The journal was closed; the interrupted command can be run again.
    RETRY_ALLOWED = "RETRY_ALLOWED"
    #: No destination was replaced, so there is nothing to undo.
    NOTHING_TO_ROLL_BACK = "NOTHING_TO_ROLL_BACK"
    #: The operation's own backup snapshot was restored.
    ROLLED_BACK = "ROLLED_BACK"
    #: Dry run: nothing was changed.
    WOULD_RECOVER = "WOULD_RECOVER"


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    operation_id: str
    family: str
    state: str
    action: RecoveryAction
    snapshot: str | None
    restored_files: int
    detail: str
    #: For ``WOULD_RECOVER``: what the same call without ``dry_run`` would do --
    #: ``RETRY_ALLOWED`` (resume), ``NOTHING_TO_ROLL_BACK`` (a rollback with
    #: nothing replaced: no snapshot was read) or ``ROLLED_BACK`` (the
    #: snapshot was verified against its manifest). A screen words its result
    #: from this, never from which button was pressed (CS-549).
    would: RecoveryAction | None = None
    #: Whether the recorded snapshot is in the backup folder. A closed journal
    #: says "the backup is kept" only when it is.
    snapshot_kept: bool = False


@dataclass(frozen=True, slots=True)
class JournalInfo:
    """One mutation journal as a recovery screen needs to show it."""

    operation_id: str
    family: str | None
    #: ``JournalState`` value; ``None`` when the journal cannot be read.
    state: str | None
    created_at_utc: str | None
    action_count: int | None
    backup_snapshot: str | None
    terminal: bool
    #: ``False`` means ``recover`` would refuse this journal while ``begin`` is
    #: still blocked by it. The descriptive fields then hold whatever could be
    #: salvaged from the file, as evidence only.
    readable: bool
    #: What ``recover`` allows for this journal, so a GUI offers only legal exits.
    can_resume: bool
    can_rollback: bool
    #: Whether the recorded snapshot exists in ``paths.backup_dir``; ``None``
    #: when none is recorded. Absent is harmless only while the journal never
    #: reached ``COMMITTING``; after that rollback refuses (CS-294).
    backup_snapshot_present: bool | None
    # Descriptive only, from builds that record them (`MutationJournal`).
    counts: Mapping[str, int] | None = None
    origin: str | None = None
    finished_at_utc: str | None = None
    failure: str | None = None
    #: Why ``recover rollback`` would refuse this journal; ``None`` when it
    #: would not (or when the journal cannot be read at all).
    rollback_refusal: str | None = None
    #: The machine the journal records; ``None`` for journals of older builds.
    machine_id: str | None = None
    #: Whether this machine ran it (``mutation_journal.owned_by``).
    own: bool = False
    #: Whether the next mutation here closes it by itself: this machine's, and
    #: stopped before the commit phase, so nothing was replaced. Anything else
    #: still open waits for ``recover resume`` or ``recover rollback``.
    closes_itself: bool = False
    #: Whether a rollback would need the recorded snapshot: open and past the
    #: commit phase. Before it, a snapshot not on disk loses nothing (CS-549).
    backup_needed: bool = False
    #: For a file that claims another operation's identity (a cloud client's
    #: duplicate, CS-512): the operation it copies. A copy whose original is
    #: readable is not listed at all; this one has none and still blocks.
    copy_of: str | None = None
    failure_code: str | None = None
    failure_params: Mapping[str, object] | None = None
    failure_message: str | None = None


def list_journals(config_path: Path) -> list[JournalInfo]:
    """List every mutation journal without creating, repairing or closing one.

    Non-terminal journals come first because they are the ones blocking every
    later mutation; within each group the newest is first. Unlike
    ``JournalStore.non_terminal``, which raises on the first unreadable file
    (correctly, for a gate), this lists a damaged journal as
    ``readable=False``: a recovery screen that fails to open on exactly the
    evidence it exists to show leaves the user nothing but deleting files by
    hand. An unreadable journal still blocks ``begin``, so it sorts with the
    non-terminal ones.
    """
    cfg = load_config(config_path)
    store = JournalStore(cfg.paths.temp_dir)
    if not store.root.is_dir():
        return []
    machine = cfg.identity.machine_id or platform.node()
    result = [
        info
        for path in store.root.glob("*.json")
        if path.is_file()
        for info in [_describe_journal(store, path, cfg.paths.backup_dir, machine)]
        if info is not None
    ]
    # Two stable sorts: newest first, then non-terminal before terminal.
    result.sort(key=lambda item: (item.created_at_utc or "", item.operation_id), reverse=True)
    result.sort(key=lambda item: item.terminal)
    return result


def list_history(
    config_path: Path, *, family: str | None = None, limit: int | None = None
) -> list[JournalInfo]:
    """Past runs, newest first, optionally of one family.

    The same journals `list_journals` reads -- a history needs no store of its
    own -- but ordered by time alone: here an unfinished run is one more row,
    not the thing to put first. A dry run writes no journal and so is never in
    it. Like the recovery listing it creates, repairs and closes nothing.
    """
    items = [
        item for item in list_journals(config_path)
        if family is None or item.family == family
    ]
    items.sort(key=lambda item: (item.created_at_utc or "", item.operation_id), reverse=True)
    return items if limit is None else items[:max(limit, 0)]


def _describe_journal(store: JournalStore, path: Path, backup_root: Path, machine: str) -> JournalInfo | None:
    operation_id = path.stem
    try:
        journal: MutationJournal | None = store.load(operation_id)
    except FailSafeError:
        journal = None
    if journal is not None and journal.operation_id != operation_id and store.is_stale_copy(path, journal):
        # A duplicate of a journal that is readable under its own name: it
        # says nothing that file does not, and blocks nothing (CS-512).
        return None
    if journal is not None and journal.operation_id == operation_id:
        terminal = journal.state in TERMINAL
        own = owned_by(journal, machine)
        refusal = None if terminal else _rollback_refusal(journal, backup_root, store, own=own)
        return JournalInfo(
            operation_id=operation_id,
            family=journal.family,
            state=journal.state.value,
            created_at_utc=journal.created_at_utc,
            action_count=journal.action_count,
            backup_snapshot=journal.backup_snapshot,
            terminal=terminal,
            readable=True,
            can_resume=not terminal,
            can_rollback=not terminal and refusal is None,
            backup_snapshot_present=_snapshot_presence(backup_root, journal.backup_snapshot),
            counts=journal.counts,
            origin=journal.origin,
            finished_at_utc=journal.finished_at_utc,
            failure=journal.failure,
            failure_code=journal.failure_code,
            failure_params=journal.failure_params,
            failure_message=journal.failure_message,
            rollback_refusal=refusal,
            machine_id=journal.machine_id,
            own=own,
            closes_itself=own and journal.state in BEFORE_COMMIT,
            backup_needed=not terminal and journal.state not in BEFORE_COMMIT,
        )
    # Unreadable, or it claims another operation's identity, which
    # ``_load_recoverable`` refuses. Salvage correctly typed fields for display.
    raw = _salvage_journal_fields(path)
    family = raw.get("family")
    created = raw.get("created_at_utc")
    action_count = raw.get("action_count")
    snapshot = raw.get("backup_snapshot")
    snapshot = snapshot if isinstance(snapshot, str) and snapshot else None
    return JournalInfo(
        operation_id=operation_id,
        family=family if isinstance(family, str) else None,
        state=None,
        created_at_utc=created if isinstance(created, str) else None,
        action_count=action_count if isinstance(action_count, int) and not isinstance(action_count, bool) else None,
        backup_snapshot=snapshot,
        terminal=False,
        readable=False,
        can_resume=False,
        can_rollback=False,
        backup_snapshot_present=_snapshot_presence(backup_root, snapshot),
        copy_of=journal.operation_id if journal is not None else None,
    )


def _salvage_journal_fields(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _snapshot_presence(backup_root: Path, snapshot_name: str | None) -> bool | None:
    if snapshot_name is None:
        return None
    return _locate_snapshot(backup_root, snapshot_name) is not None


def resume_operation(config_path: Path, operation_id: str, *, dry_run: bool) -> RecoveryOutcome:
    """Close an interrupted journal so its command can be run again.

    This does not replay the interrupted plan: the journal is payload-free by
    design, so the plan no longer exists.  It does not need to.  Every
    destination is replaced with ``os.replace``, so after a crash each file is
    either fully old or fully new, never torn; re-running the original command
    re-plans against what is actually on disk and converges.  What ``resume``
    adds is the verification that re-running is safe, and the journal
    transition that unblocks it.
    """
    cfg, journal, gate = _load_recoverable(config_path, operation_id)
    gate.require(OperationKind.RECOVER_RESUME)

    snapshot = _locate_snapshot(cfg.paths.backup_dir, journal.backup_snapshot)
    if snapshot is not None and _backup_manifest_path(snapshot).is_file():
        # Keep the rollback option honest: if the snapshot no longer matches its
        # manifest, refuse rather than discard the only record of the old state.
        _verify_backup_snapshot(snapshot, allow_legacy_snapshot=False)

    kept = snapshot is not None
    detail = f"Re-run the interrupted `{journal.family}` command; it re-plans from the current state."
    if kept:
        detail += " The backup snapshot from the interrupted attempt is kept."
    elif journal.backup_snapshot is not None:
        detail += f" Its backup snapshot {journal.backup_snapshot} is not in the backup folder."
    machine = cfg.identity.machine_id or platform.node()
    if not owned_by(journal, machine):
        # Allowed on purpose: a run of a machine that is gone would otherwise
        # block this one for good. Only that machine can tell it is over.
        detail += (
            f" This run belongs to machine {journal.machine_id or 'not recorded'}; close it here only "
            "when that run is certainly over."
        )
    if dry_run:
        return RecoveryOutcome(
            journal.operation_id, journal.family, journal.state.value,
            RecoveryAction.WOULD_RECOVER, journal.backup_snapshot, 0,
            "Dry-run: the journal would be closed. " + detail,
            would=RecoveryAction.RETRY_ALLOWED, snapshot_kept=kept,
        )

    _close_unchanged(cfg, journal, gate, OperationKind.RECOVER_RESUME)
    return RecoveryOutcome(
        journal.operation_id, journal.family, journal.state.value,
        RecoveryAction.RETRY_ALLOWED, journal.backup_snapshot, 0, detail,
        snapshot_kept=kept,
    )


def _close_unchanged(cfg: AppConfig, journal: MutationJournal, gate, operation: OperationKind) -> None:
    """Even a journal-only recovery can race the run that still owns it."""
    store = JournalStore(cfg.paths.temp_dir)
    with OperationLock(
        cfg.paths.temp_dir, state_root=locate_local_state_dir(cfg),
        machine_id=cfg.identity.machine_id or platform.node(),
        family="recover", reentrant=True,
    ):
        gate.require(operation, final=True)
        if store.load(journal.operation_id) != journal:
            raise FailSafeError(f"Operation {journal.operation_id} changed during recovery", code="STATE_CHANGED_RETRY")
        _close(store, journal)


def rollback_operation(
    config_path: Path,
    operation_id: str,
    *,
    target: str | None = None,
    dry_run: bool,
) -> RecoveryOutcome:
    """Put back what the interrupted operation replaced, then close its journal.

    Every file goes back to the side its backup manifest entry records
    (CS-293), because one sync backs up both sides into one snapshot under
    their relative paths. ``target`` is optional: given, it must name the one
    side the snapshot holds -- a rollback never writes a file into a root it
    was not taken from. It is required only for a snapshot written before
    sides were recorded, and only where a single side is provable (a
    ``restore``); an older ``sync`` snapshot is refused rather than guessed.

    Everything that can refuse -- the snapshot's integrity, its sides, whether
    this family can be rolled back at all, the candidate global state's
    validity -- is checked before anything is written (CS-292). The restore
    then runs under the state root's lock with a journal of its own that
    supersedes this one, and this journal is closed only once that restore is
    ``COMMITTED``: a rollback that refuses half-way leaves it open (CS-491).

    Only the machine that ran the operation may roll it back (CS-486): its
    snapshot holds that machine's `.codex` files, and the local side here is
    another `.codex`.
    """
    if target not in (None, "local", "cloud"):
        raise ConfigError(f"Unsupported rollback target: {target}")
    cfg, journal, gate = _load_recoverable(config_path, operation_id)
    machine = cfg.identity.machine_id or platform.node()
    if not owned_by(journal, machine):
        owner = journal.machine_id or "not recorded"
        raise FailSafeError(
            f"Operation {journal.operation_id} was run on machine {owner}, not this one. Its backup holds "
            f"that machine's files; roll it back there. Close it here with `recover resume` only when "
            "that run is certainly over.",
            code="ROLLBACK_OTHER_MACHINE",
            params={"machine": owner},
        )
    if journal.backup_snapshot is None:
        raise FailSafeError(
            f"Operation {journal.operation_id} has no recorded backup snapshot, so a rollback target "
            "cannot be proven. Inspect the backup directory and use `restore --from <snapshot>` "
            "explicitly, or `recover resume` to retry the command."
        )
    store = JournalStore(cfg.paths.temp_dir)
    if journal.rollback_files is not None:
        if refusal := _prior_rollback_or_wrong_snapshot(journal, store):
            raise FailSafeError(refusal)
        return rollback_applied_files(cfg, journal, gate, target=target, dry_run=dry_run)
    gate.require(OperationKind.RECOVER_ROLLBACK)
    if journal.state in _BEFORE_COMMIT:
        # COMMITTING is recorded before the first replace, so a journal that
        # never reached it proves every destination is untouched.
        return _no_op_rollback(cfg, journal, gate, dry_run)
    if _rollback_receipt_missing(journal):
        raise FailSafeError(_MISSING_ROLLBACK_RECEIPT, code="ROLLBACK_RECEIPT_MISSING")
    refusal = _rollback_refusal(journal, cfg.paths.backup_dir, store, own=True)
    if refusal is not None:
        raise FailSafeError(f"Operation {journal.operation_id} cannot be rolled back: {refusal}")
    snapshot = _locate_snapshot(cfg.paths.backup_dir, journal.backup_snapshot)
    if snapshot is None:  # _rollback_refusal proved it is there; re-checked, never assumed
        raise FailSafeError(f"Backup snapshot {journal.backup_snapshot} is not in the backup directory", code="ROLLBACK_SNAPSHOT_MISSING", params={"snapshot": journal.backup_snapshot})
    entries = _verified_rollback_entries(snapshot)
    local_root = locate_local_state_dir(cfg)
    if journal.family in GLOBAL_STATE_FAMILIES or journal.global_state_guard is not None:
        if set(entries) != {_GLOBAL_STATE_FILE} or entries[_GLOBAL_STATE_FILE][2] not in (None, "local"):
            raise FailSafeError("The verified snapshot does not match the global state")
        global_state = _plan_global_state_rollback(snapshot, local_root, target, guard=journal.global_state_guard)
        if hashlib.sha256(global_state.candidate).hexdigest() != entries[_GLOBAL_STATE_FILE][0]:
            raise FailSafeError("The global state backup changed after verification", code="STATE_CHANGED_RETRY")
        rollback: _Rollback = global_state
    else:
        rollback = _plan_file_rollback(cfg, journal, snapshot, local_root, target, entries)
    try:
        if dry_run:
            return RecoveryOutcome(
                journal.operation_id, journal.family, journal.state.value,
                RecoveryAction.WOULD_RECOVER, snapshot.name, 0,
                f"Dry-run: snapshot {snapshot.name} verifies; {rollback.describe()} would be restored.",
                would=RecoveryAction.ROLLED_BACK, snapshot_kept=True,
            )
        with OperationLock(
            cfg.paths.temp_dir, state_root=local_root, machine_id=machine,
            family="recover", reentrant=True,
        ):
            # Re-read under the lock: another `recover` may have closed it.
            if store.load(journal.operation_id) != journal:
                raise FailSafeError(f"Operation {journal.operation_id} changed while the rollback was prepared", code="STATE_CHANGED_RETRY")
            rollback.recheck()
            # The restore's own journal supersedes this one; this one is
            # closed only after it is COMMITTED. Anything the restore refuses
            # -- Codex starting, a file that moved -- leaves it open.
            restored = rollback.execute(cfg, gate, superseding=journal.operation_id)
            try:
                _close(store, journal)
            except Exception as exc:
                raise FailSafeError(
                    f"Restored {restored} file(s) from {snapshot.name}, but journal {journal.operation_id} "
                    f"could not be closed ({type(exc).__name__}). Close it with `recover resume "
                    f"{journal.operation_id}`; the files are already back."
                ) from exc
    finally:
        rollback.discard()
    return RecoveryOutcome(
        journal.operation_id, journal.family, journal.state.value,
        RecoveryAction.ROLLED_BACK, snapshot.name, restored,
        f"Restored {restored} file(s) from {snapshot.name}: {rollback.describe()}.",
        snapshot_kept=True,
    )


#: Journal states that prove the commit phase was never entered.
_BEFORE_COMMIT = BEFORE_COMMIT
#: Families whose files are rolled back through the restore envelope.
_FILE_FAMILIES = frozenset({"sync", "restore"})
_GLOBAL_STATE_FILE = ".codex-global-state.json"


def _verified_rollback_entries(snapshot: Path) -> dict[str, tuple[str, int, str | None]]:
    """Keep the hashes and sides together from verification through staging."""
    entries = _verify_backup_snapshot(snapshot, allow_legacy_snapshot=False)
    if not entries:
        raise FailSafeError("An empty backup cannot prove what was replaced")
    return entries


def _rollback_destination(identity, digest: str | None) -> DestinationPrecondition:
    if identity is None:
        return DestinationPrecondition(False)
    device, inode, size, mtime_ns = identity
    return DestinationPrecondition(True, mtime_ns, size, device, inode, raw_sha256=digest)


def _require_receipt_parent(path: Path, parent: Path, actual: tuple[int, int], expected: tuple[int, int]) -> None:
    if parent != path.parent or actual != expected:
        raise FailSafeError(
            f"Destination directory for {path.name} moved after publication. "
            "Locate the published file before closing this operation.",
            code="ROLLBACK_DESTINATION_DIRECTORY_CHANGED",
        )


def _rollback_file_state(path: Path, installed_parent: tuple[int, int] | None):
    if installed_parent is None:
        identity = _identity(path)
        current_hash = _hash_file(path) if identity is not None else None
        if _identity(path) != identity:
            raise FailSafeError("A rollback destination changed during verification", code="STATE_CHANGED_RETRY")
        return identity, current_hash

    with _destination_parent(path.parent) as (parent_fd, parent, chain):
        _require_receipt_parent(path, parent, chain[-1], installed_parent)
        identity = _identity(path.name, dir_fd=parent_fd)
        current_hash = None
        if identity is not None:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=parent_fd), "rb") as reader:
                info = os.fstat(reader.fileno())
                opened = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                if not stat.S_ISREG(info.st_mode) or opened != identity:
                    raise FailSafeError("A rollback destination changed during verification", code="STATE_CHANGED_RETRY")
                current_hash = _sha256_reader(reader)
        if _identity(path.name, dir_fd=parent_fd) != identity:
            raise FailSafeError("A rollback destination changed during verification", code="STATE_CHANGED_RETRY")
        # A pinned directory might now be reachable by a different path.
        with _destination_parent(path.parent, chain):
            pass
        return identity, current_hash


def rollback_applied_files(cfg, journal, gate, *, target, dry_run) -> RecoveryOutcome:
    """Undo just the verified writes completed before an explicit stop.

    Persisted evidence makes a retry use the very same subset. A destination
    must still hold the installed file, or already hold its original content
    from a previous rollback attempt. An intervening edit stops the restore.
    """
    machine = cfg.identity.machine_id or platform.node()
    if journal.family != "sync" or not owned_by(journal, machine):
        raise FailSafeError("A rollback requires this machine's own sync journal")
    gate.require(OperationKind.RECOVER_ROLLBACK)
    local = locate_local_state_dir(cfg)
    store = JournalStore(cfg.paths.temp_dir)
    with OperationLock(cfg.paths.temp_dir, state_root=local, machine_id=machine, family="recover", reentrant=True):
        if store.load(journal.operation_id) != journal:
            raise FailSafeError("The journal changed before rollback", code="STATE_CHANGED_RETRY")
        files = journal.rollback_files
        assert files is not None
        if journal.rollback_roots != rollback_roots_id(local, cfg.paths.cloud_root_dir):
            raise FailSafeError("The state folders changed since this sync; use its original folders for rollback")
        if target is not None and any(f.side != target for f in files):
            raise ConfigError("The selected side does not match the files this sync changed")
        snapshot = _locate_snapshot(cfg.paths.backup_dir, journal.backup_snapshot)
        entries = _verified_rollback_entries(snapshot) if snapshot is not None else {}
        roots = {"local": local, "cloud": cfg.paths.cloud_root_dir}
        restore = {}
        deletions = []
        seen = set()
        receipt_parents: dict[Path, tuple[int, int]] = {}
        for file in files:
            rel, side = file.relative_path, file.side
            root = roots[side].resolve()
            path = root / rel
            if (not path.is_relative_to(root) or path.resolve() != path or path in seen
                    or not _is_plain_copy_candidate(rel)):
                raise FailSafeError("Unsafe or duplicate sync rollback destination")
            seen.add(path)
            if file.installed_parent is not None:
                receipt_parents[path] = file.installed_parent
            entry = entries.get(rel)
            if file.existed != (entry is not None) or (entry and entry[2] != side):
                raise FailSafeError("The verified backup does not cover the changed file")
            before_hash = entry[0] if entry else None
            identity, current_hash = _rollback_file_state(path, file.installed_parent)
            if current_hash == before_hash:
                continue  # a previous rollback attempt already restored it
            if current_hash != file.installed_sha256 or identity != file.installed_identity:
                raise FailSafeError("A destination changed since the sync wrote it; rollback stopped",
                                    code="STATE_CHANGED_RETRY")
            expected = _rollback_destination(identity, current_hash)
            if entry:
                restore[rel] = (side, root, before_hash, expected)
            else:
                if file.installed_parent is not None:
                    raise FailSafeError(_PUBLIC_FILE_ROLLBACK_UNSAFE, code="ROLLBACK_PUBLIC_FILE_DELETE_UNSAFE")
                deletions.append(DeleteAction(path, rel, side, expected))

        plan, staging = SyncPlan(), None
        if restore:
            plan, staging = _build_restore_plan_from_snapshot(
                snapshot, lambda rel: restore[rel][:2] if rel in restore else None,
                None, [], cfg.paths.temp_dir,
            )
        rollback = _FileRollback(plan, staging)

        def recheck_parents() -> None:
            for path, expected in receipt_parents.items():
                with _destination_parent(path.parent) as (_, parent, chain):
                    _require_receipt_parent(path, parent, chain[-1], expected)

        try:
            if plan.action_count != len(restore):
                raise FailSafeError("Verified backup files disappeared before rollback")
            for actions in (plan.to_cloud, plan.to_local):
                for index, action in enumerate(actions):
                    _, _, sha, expected = restore[action.relative_path]
                    actions[index] = replace(action, expected_sha256=sha, destination_precondition=expected)
            plan.deletions.extend(deletions)
            if dry_run:
                return RecoveryOutcome(journal.operation_id, journal.family, journal.state.value,
                    RecoveryAction.WOULD_RECOVER, journal.backup_snapshot, 0,
                    f"{plan.action_count} completed change(s) would be undone.",
                    would=RecoveryAction.ROLLED_BACK, snapshot_kept=snapshot is not None)
            # The original journal stays open. A failed earlier restore of
            # this very receipt can yield to the freshly verified remaining plan.
            for child in store.non_terminal():
                if child.superseding == journal.operation_id and child.family == "restore" and owned_by(child, machine):
                    _close(store, child)
            recheck_parents()
            restored = rollback.execute(cfg, gate, superseding=journal.operation_id)
            recheck_parents()
            store.transition(journal, JournalState.FAILED, failure=OperationRolledBack(),
                             failure_code=OperationRolledBack.code)
            return RecoveryOutcome(journal.operation_id, journal.family, journal.state.value,
                RecoveryAction.ROLLED_BACK, journal.backup_snapshot, restored,
                f"Undid {restored} completed change(s).", snapshot_kept=snapshot is not None)
        finally:
            rollback.discard()


_MISSING_ROLLBACK_RECEIPT = (
    "The sync was interrupted without a rollback receipt. Its backup cannot identify the files "
    "installed by the sync. Inspect the affected folders before using recover resume."
)
_MISSING_GLOBAL_STATE_GUARD = (
    "This older journal cannot prove which global state it installed. "
    "Compare .codex-global-state.json with the backup manually before using `recover resume`."
)
_PUBLIC_FILE_ROLLBACK_UNSAFE = (
    "Rolling back this private staged sync would delete a newly published file. "
    "A peer's replacement could arrive during deletion, so the rollback made no changes. "
    "Inspect the new files before resuming the sync."
)


def _rollback_receipt_missing(journal: MutationJournal) -> bool:
    expected = journal.requires_rollback_receipt or (journal.family == "sync" and journal.rollback_roots is not None)
    return expected and journal.rollback_files is None and journal.state not in _BEFORE_COMMIT


def _prior_rollback_or_wrong_snapshot(journal: MutationJournal, store: JournalStore) -> str | None:
    if journal.state in _BEFORE_COMMIT:
        return None
    if journal.machine_id and not snapshot_belongs_to(journal.backup_snapshot, journal.machine_id):
        return "the snapshot name does not match the machine recorded in this journal"
    if store.has_committed_rollback(journal.operation_id):
        return "the rollback already committed. Inspect the files and use `recover resume` to close the journal"
    return None


def _rollback_refusal(journal: MutationJournal, backup_root: Path, store: JournalStore, *, own: bool) -> str | None:
    """Why rollback would refuse this non-terminal journal, cheaply; ``None`` if it would not.

    Shared by the listing (``can_rollback``) and ``rollback_operation`` so a
    screen never offers an exit that then refuses. Reads the small manifest
    JSON at most, never the payload. ``own`` is ``owned_by`` this machine.
    """
    if not own:
        return (
            f"it was run on machine {journal.machine_id or 'not recorded'}, and its backup holds that "
            "machine's files; roll it back there"
        )
    if journal.backup_snapshot is None:
        return "no backup snapshot is recorded"
    if refusal := _prior_rollback_or_wrong_snapshot(journal, store):
        return refusal
    if journal.requires_rollback_receipt and journal.rollback_files and any(
        not file.existed for file in journal.rollback_files
    ):
        return "automatic rollback would delete a newly published file"
    if journal.rollback_files is not None and not any(f.existed for f in journal.rollback_files):
        return None
    if journal.state in _BEFORE_COMMIT:
        return None
    if journal.family in GLOBAL_STATE_FAMILIES and journal.global_state_guard is None:
        return _MISSING_GLOBAL_STATE_GUARD
    if _rollback_receipt_missing(journal):
        return _MISSING_ROLLBACK_RECEIPT
    if journal.family == "sessions":
        # A transfer only ever fast-forwards a branch, and a branch it
        # displaced by a resolution is kept in a conflict bundle, so re-running
        # the transfer after `recover resume` loses nothing. Writing old
        # session bytes back would bypass the catalogue and prefix checks that
        # decide every session write, so it is refused rather than done blind.
        return (
            "a session transfer is not rolled back; use `recover resume`, then `sessions scan` "
            "and `sessions apply` re-plan from what is on disk"
        )
    if journal.family not in GLOBAL_STATE_FAMILIES | _FILE_FAMILIES:
        return f"rollback of a {journal.family!r} operation is not supported; use `recover resume`"
    snapshot = _locate_snapshot(backup_root, journal.backup_snapshot)
    if snapshot is None:
        return (
            f"its backup snapshot {journal.backup_snapshot} is not in the backup directory. The commit "
            "phase was entered, so files may have been replaced; the snapshot was removed (retention, "
            "or another machine sharing the folder) or was never written because nothing existed to "
            "back up. What was replaced cannot be proven, so nothing is restored: use `recover "
            "resume` and check the result"
        )
    if not _backup_manifest_path(snapshot).is_file():
        return (
            "the backup manifest is missing. Files may already have been replaced. "
            "Locate the manifest or inspect the affected files before using `recover resume`"
        )
    try:
        sides = read_backup_manifest_sides(snapshot)
    except ConfigError as exc:
        return f"its backup snapshot cannot be read: {exc}"
    if not sides:
        return "an empty backup cannot prove what was replaced"
    if journal.family in GLOBAL_STATE_FAMILIES or journal.global_state_guard is not None:
        if set(sides) != {_GLOBAL_STATE_FILE} or sides[_GLOBAL_STATE_FILE] not in (None, "local"):
            return "its backup snapshot holds something other than the global state it replaced"
        return None
    if journal.family == "sync" and any(side is None for side in sides.values()):
        return (
            "its backup snapshot does not record which side each file came from (written before "
            "codexSync recorded it), and a sync backs up both sides; restore it by hand with "
            "`restore --from <snapshot> --target <side>` after checking its files"
        )
    return None


class _Rollback:
    """A rollback proven possible and not yet run."""

    def describe(self) -> str:
        raise NotImplementedError

    def recheck(self) -> None:
        """Re-prove, under the lock, what planning read from the live state."""

    def execute(self, cfg: AppConfig, gate, *, superseding: str) -> int:
        raise NotImplementedError

    def discard(self) -> None:
        """Drop whatever planning staged."""


@dataclass
class _FileRollback(_Rollback):
    plan: SyncPlan
    staging_dir: Path | None

    def describe(self) -> str:
        parts = []
        if self.plan.to_local:
            parts.append(f"{len(self.plan.to_local)} file(s) to local")
        if self.plan.to_cloud:
            parts.append(f"{len(self.plan.to_cloud)} file(s) to cloud")
        return ", ".join(parts) or "no file"

    def execute(self, cfg: AppConfig, gate, *, superseding: str) -> int:
        staging, self.staging_dir = self.staging_dir, None
        execute_restore_plan(cfg, gate, self.plan, staging, dry_run=False, superseding=superseding)
        return self.plan.action_count

    def discard(self) -> None:
        if self.staging_dir is not None:
            shutil.rmtree(self.staging_dir, ignore_errors=True)
            self.staging_dir = None


def _plan_file_rollback(
    cfg: AppConfig,
    journal: MutationJournal,
    snapshot: Path,
    local_root: Path,
    target: str | None,
    entries: dict[str, tuple[str, int, str | None]],
) -> _FileRollback:
    sides = {rel: side for rel, (_, _, side) in entries.items()}
    recorded = {side for side in sides.values() if side is not None}
    if any(side is None for side in sides.values()):
        if journal.family != "restore":
            raise FailSafeError("The verified backup does not identify the side of every file")
        # A restore snapshot holds a single side, which the caller names.
        if target is None:
            raise ConfigError(
                f"Snapshot {snapshot.name} does not record which side its files came from; "
                "name it with --target (the side the interrupted restore wrote into)."
            )
        if recorded - {target}:
            raise ConfigError(f"Snapshot {snapshot.name} mixes recorded and unrecorded sides")
    elif target is not None and recorded - {target}:
        raise ConfigError(
            f"Snapshot {snapshot.name} holds files of the {' and '.join(sorted(recorded))} side(s); "
            f"--target {target} would put some of them into the wrong root. Omit --target: each file "
            "goes back to the side it was backed up from."
        )
    roots = {"local": local_root, "cloud": cfg.paths.cloud_root_dir}

    def destination(rel: str) -> tuple[str, Path]:
        if rel not in sides or not _is_plain_copy_candidate(rel):
            raise FailSafeError("The verified backup does not cover a restorable file")
        side = sides[rel] or target
        if side not in roots:
            raise ConfigError(f"Snapshot entry has no restorable side: {rel}")
        return side, roots[side]

    # Every entry, whatever today's include_roots/exclude_globs say: they may
    # have narrowed since, and a filtered rollback skipped files silently,
    # then closed the journal as if all were back (CS-492).
    plan, staging = _build_restore_plan_from_snapshot(
        snapshot=snapshot,
        destination=destination,
        include_roots=None,
        exclude_globs=[],
        temp_root=cfg.paths.temp_dir,
    )
    rollback = _FileRollback(plan, staging)
    try:
        if plan.action_count != len(sides):
            raise FailSafeError(
                f"Snapshot {snapshot.name} records {len(sides)} file(s) but {plan.action_count} would be "
                "restored; nothing was changed"
            )
        for actions in (plan.to_cloud, plan.to_local):
            for index, action in enumerate(actions):
                identity, digest = _rollback_file_state(action.dst, None)
                actions[index] = replace(
                    action, expected_sha256=entries[action.relative_path][0],
                    destination_precondition=_rollback_destination(identity, digest),
                )
        return rollback
    except BaseException:
        rollback.discard()
        raise


@dataclass
class _GlobalStateRollback(_Rollback):
    source: Path
    live: bytes
    candidate: bytes
    guard: str | None = None

    def describe(self) -> str:
        return f"{_GLOBAL_STATE_FILE} to local"

    def recheck(self) -> None:
        try:
            current = self.source.read_bytes()
        except OSError as exc:
            raise FailSafeError(f"{_GLOBAL_STATE_FILE} cannot be read: {exc}") from exc
        if current != self.live:
            raise FailSafeError(f"{_GLOBAL_STATE_FILE} changed while the rollback was prepared; run it again", code="STATE_CHANGED_RETRY")
        self.check_guard()

    def check_guard(self) -> None:
        if self.guard is None:
            raise FailSafeError(_MISSING_GLOBAL_STATE_GUARD)
        actual = global_state_guard(
            self.source.parent, hashlib.sha256(self.candidate).hexdigest(), hashlib.sha256(self.live).hexdigest(),
        )
        if actual != self.guard:
            raise FailSafeError(
                "The global state, its directory or the backup changed after this operation. "
                "Inspect both versions before using `recover resume`.", code="STATE_CHANGED_RETRY",
            )

    def execute(self, cfg: AppConfig, gate, *, superseding: str) -> int:
        # `app` imports this module; the envelope is reached lazily.
        from .app import commit_global_state

        commit_global_state(
            cfg, gate, OperationKind.RECOVER_ROLLBACK,
            family="restore",
            plan_id=hashlib.sha256(self.candidate).hexdigest(),
            action_count=1,
            state_root=self.source.parent,
            source=self.source,
            original=self.live,
            candidate=self.candidate,
            superseding=superseding,
        )
        return 1


def _plan_global_state_rollback(
    snapshot: Path, local_root: Path, target: str | None, *, guard: str | None = None,
) -> _GlobalStateRollback:
    """Prove the snapshot's global state can go back through `commit_global_state`.

    A restore would refuse the file as semantic-owned, and rightly: the global
    state is written only through that envelope, which re-validates the result.
    So the candidate is checked here with the same Guardian validation and the
    same schema rule `guardian restore` applies, before anything is closed.
    """
    if target not in (None, "local"):
        raise ConfigError(f"The global state lives on the local side; --target {target} does not apply")
    candidate = _read_snapshot_member(snapshot, _GLOBAL_STATE_FILE)
    source = local_root / _GLOBAL_STATE_FILE
    try:
        live = source.read_bytes()
    except FileNotFoundError as exc:
        raise FailSafeError(
            f"{source} is missing; a rollback backs up the live file first and cannot run without it"
        ) from exc
    except OSError as exc:
        raise FailSafeError(f"{source} cannot be read: {exc}") from exc
    accepted = {ValidationStatus.PASS, ValidationStatus.PASS_WITH_WARNING}
    report = validate_global_state_references(candidate)
    if report.status not in accepted:
        raise FailSafeError(
            f"The global state in snapshot {snapshot.name} fails validation ({report.status.value}); not restored"
        )
    live_report = validate_global_state_references(live)
    if (
        live_report.schema_id is not None and live_report.schema_id != report.schema_id
        and not holds_no_projects(live_report.project_count, live_report.binding_count)
        and not holds_no_projects(report.project_count, report.binding_count)
    ):
        raise FailSafeError(
            f"The live global state is schema {live_report.schema_id!r} and the snapshot's is "
            f"{report.schema_id!r}; Codex changed its format since, so the old state is not written back"
        )
    if live_report.schema_id is None and carries_project_state(live):
        # Projects in a shape no adapter knows: Codex wrote a newer format
        # after this operation, and the old one is not written over it
        # (CS-394) -- the rule `guardian restore` applies. A live file that is
        # not JSON at all is still put back: that is damage, not a format.
        raise FailSafeError(
            "The live global state holds projects in a format this version does not know; Codex changed "
            "its format since, so the old state is not written back"
        )
    rollback = _GlobalStateRollback(source, live, candidate, guard)
    if guard is not None:
        rollback.check_guard()
    return rollback


def _read_snapshot_member(snapshot: Path, relative: str) -> bytes:
    try:
        if snapshot.is_dir():
            return (snapshot / relative).read_bytes()
        with zipfile.ZipFile(snapshot, "r") as archive:
            return archive.read(relative)
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise FailSafeError(f"Snapshot {snapshot.name} does not hold a readable {relative}") from exc


def _load_recoverable(config_path: Path, operation_id: str):
    cfg = load_config(config_path)
    _require_mutation_compatible_config(cfg)
    journal = JournalStore(cfg.paths.temp_dir).load(operation_id)
    if journal.operation_id != operation_id:
        raise FailSafeError("Mutation journal identity does not match the requested operation")
    if journal.state in TERMINAL:
        raise FailSafeError(
            f"Operation {operation_id} is already {journal.state.value}; nothing to recover."
        )
    return cfg, journal, _make_safety_gate(cfg)


def _locate_snapshot(backup_root: Path, snapshot_name: str | None) -> Path | None:
    if not snapshot_name or not _plain_name(snapshot_name):
        return None
    candidate = backup_root / snapshot_name
    if candidate.exists() and _is_supported_snapshot(candidate):
        return candidate
    return None


def _no_op_rollback(
    cfg: AppConfig,
    journal: MutationJournal,
    gate,
    dry_run: bool,
) -> RecoveryOutcome:
    reason = "The operation never entered its commit phase, so no destination was replaced."
    if dry_run:
        return RecoveryOutcome(
            journal.operation_id, journal.family, journal.state.value,
            RecoveryAction.WOULD_RECOVER, journal.backup_snapshot, 0,
            f"Dry-run: {reason} The journal would be closed.",
            would=RecoveryAction.NOTHING_TO_ROLL_BACK,
        )
    _close_unchanged(cfg, journal, gate, OperationKind.RECOVER_ROLLBACK)
    return RecoveryOutcome(
        journal.operation_id, journal.family, journal.state.value,
        RecoveryAction.NOTHING_TO_ROLL_BACK, journal.backup_snapshot, 0, reason,
    )


def _close(store: JournalStore, journal: MutationJournal) -> None:
    """Drive the journal to FAILED along a legal transition path.

    ``COMMITTING`` has no direct edge to ``FAILED`` — a process killed mid
    commit must be acknowledged as ``RECOVERY_REQUIRED`` first, so the audit
    trail keeps saying that the commit phase was entered.
    """
    current = journal
    if current.state is JournalState.COMMITTING:
        current = store.transition(current, JournalState.RECOVERY_REQUIRED)
    store.transition(current, JournalState.FAILED)
    LOG.info("mutation journal %s closed as FAILED", journal.operation_id)
