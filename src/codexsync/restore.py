"""Restore of a committed backup snapshot into local or cloud state.

Restore is a mutation: it runs the same envelope as sync (operation lock,
mutation journal, backup-first, final process check before every replace).
Legacy snapshots without a codexsync-backup-v1 manifest are accepted only
with an explicit id plus --allow-legacy-snapshot and can never carry
semantic-owned state.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
from typing import Callable
import uuid
import zipfile

from .backup import BackupManager
from .config import load_config
from .exceptions import ConfigError
from .filters import PathFilter
from .models import AppConfig, CopyAction, SyncPlan
from .mutation_journal import JournalState, JournalStore, snapshot_belongs_to
from .operation_lock import OperationLock
from .runtime import (
    _hash_file,
    _is_included_root,
    _is_semantic_owned,
    _make_safety_gate,
    _plan_hash,
    _require_mutation_compatible_config,
    _require_within,
    initialize_runtime_paths,
)
from .safety_gate import OperationKind
from .state_locator import locate_local_state_dir
from .sync_engine import SyncEngine

LOG = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class RestoreResult:
    snapshot_name: str
    target: str
    restored_files: int


#: ``BackupManager`` names a snapshot ``<machine>-<yyyyMMddTHHmmssZ>-<12 hex>``.
#: The machine part is a normalised id and may itself contain ``-``, which is
#: why the timestamp and suffix are anchored at the end instead of splitting.
_BACKUP_NAME_RE = re.compile(r"^(?P<machine>.+)-(?P<ts>\d{8}T\d{6}Z)-(?P<suffix>[0-9a-f]{12})$")
_MANIFEST_SUFFIX = ".manifest.json"
#: The values a backup manifest entry may carry in ``side``.
BACKUP_SIDES = ("local", "cloud")
#: Where one snapshot entry goes back to: ``(side, root)``, or ``None`` to skip it.
Destination = Callable[[str], "tuple[str, Path] | None"]


@dataclass(frozen=True, slots=True)
class BackupSnapshotInfo:
    """One entry of the backup directory, described without reading its payload."""

    #: Directory or ``.zip`` name inside ``paths.backup_dir``; what ``restore --from`` takes.
    name: str
    compressed: bool
    #: The manifest is ``codexsync-backup-v1``, ``committed`` and names this
    #: snapshot. Restore still re-hashes the payload before trusting it.
    committed: bool
    #: No manifest at all: restorable only with ``--allow-legacy-snapshot``.
    legacy: bool
    entries: int | None
    total_bytes: int | None
    modified_utc: str
    machine: str | None
    created_utc: str | None
    #: Why a manifest that exists is not accepted; ``None`` for committed and legacy.
    problem: str | None


def list_backup_snapshots(config_path: Path) -> list[BackupSnapshotInfo]:
    """List backup snapshots, newest first, creating and hashing nothing.

    A GUI shows this list on open, so it must be cheap and side-effect free:
    it reads each snapshot's small manifest JSON but never the payload (a
    snapshot can be hundreds of MiB, and ``restore --dry-run`` already proves
    the hashes before anything is written). It deliberately does not call
    ``initialize_runtime_paths``, which would create the backup directory.
    """
    cfg = load_config(config_path)
    backup_root = cfg.paths.backup_dir
    if not backup_root.is_dir():
        return []
    result: list[BackupSnapshotInfo] = []
    for path in backup_root.iterdir():
        if path.name.endswith((_MANIFEST_SUFFIX, ".tmp")) or not _is_supported_snapshot(path):
            continue
        try:
            info = _describe_backup_snapshot(path)
        except OSError:
            # Pruned or replaced between iterdir and stat: it is no longer a
            # snapshot anyone can restore, so it is not listed.
            continue
        result.append(info)
    result.sort(key=lambda item: (item.created_utc or item.modified_utc, item.name), reverse=True)
    return result


def _describe_backup_snapshot(path: Path) -> BackupSnapshotInfo:
    modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    compressed = path.is_file()
    stem = path.name[: -len(".zip")] if compressed else path.name
    machine: str | None = None
    created: str | None = None
    match = _BACKUP_NAME_RE.match(stem)
    if match is not None:
        try:
            parsed = datetime.strptime(match.group("ts"), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            parsed = None
        if parsed is not None:
            machine = match.group("machine")
            created = _iso_utc(parsed)

    committed = False
    legacy = False
    entries: int | None = None
    total_bytes: int | None = None
    problem: str | None = None
    if not _backup_manifest_path(path).is_file():
        legacy = True
    else:
        try:
            parsed_entries = _read_backup_manifest_entries(path)
        except ConfigError as exc:
            problem = str(exc)
        else:
            committed = True
            entries = len(parsed_entries)
            total_bytes = sum(size for _sha, size in parsed_entries.values())
    return BackupSnapshotInfo(
        name=path.name,
        compressed=compressed,
        committed=committed,
        legacy=legacy,
        entries=entries,
        total_bytes=total_bytes,
        modified_utc=_iso_utc(modified),
        machine=machine,
        created_utc=created,
        problem=problem,
    )


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

def restore_from_backup(
    config_path: Path,
    snapshot_name: str | None,
    target: str,
    dry_run: bool,
    manual_terminate_confirmation_override: bool | None = None,
    allow_legacy_snapshot: bool = False,
) -> RestoreResult:
    """Restore every file of one snapshot into ``target``, as the caller chose.

    This is the explicit command, and the caller names the root: the files go
    there whichever side they were backed up from. `recover rollback` is the
    one that follows the side each manifest entry records (CS-293).
    """
    cfg = load_config(config_path)
    safety_gate = _make_safety_gate(cfg)
    _require_mutation_compatible_config(cfg)
    safety_gate.require(OperationKind.RESTORE)
    initialize_runtime_paths(cfg)

    target_root = _resolve_restore_target(cfg, target)
    if snapshot_name:
        snapshot = _resolve_snapshot_dir(
            cfg.paths.backup_dir,
            snapshot_name,
            allow_legacy_snapshot=allow_legacy_snapshot,
        )
    else:
        snapshot = _newest_own_snapshot(cfg.paths.backup_dir, cfg.identity.machine_id or platform.node(), target)
    _verify_backup_snapshot(snapshot, allow_legacy_snapshot=allow_legacy_snapshot)

    def destination(_rel: str) -> tuple[str, Path]:
        return target, target_root

    plan, extracted_snapshot_dir = _build_restore_plan_from_snapshot(
        snapshot=snapshot,
        destination=destination,
        include_roots=cfg.targets.include_roots,
        exclude_globs=cfg.filters.exclude_globs,
        temp_root=cfg.paths.temp_dir,
    )
    execute_restore_plan(cfg, safety_gate, plan, extracted_snapshot_dir, dry_run=dry_run)
    return RestoreResult(
        snapshot_name=snapshot.name,
        target=target,
        restored_files=plan.action_count,
    )


def execute_restore_plan(
    cfg: AppConfig,
    safety_gate,
    plan: SyncPlan,
    extracted_snapshot_dir: Path | None,
    *,
    dry_run: bool,
    superseding: str | None = None,
) -> None:
    """Run a restore plan through the mutation envelope, then drop its staging.

    Shared by `restore` and `recover rollback`, so a rollback is exactly as
    careful as a restore: operation lock, journal, backup of what is replaced,
    the process re-checked before each replace. The lock is the local state
    root's even for a cloud-side write -- the key every family takes, since a
    sync writes both sides under it (CS-304). ``superseding`` is the journal
    a rollback undoes; it stays open while this runs (``JournalStore.begin``).
    """
    mgr = BackupManager(
        backup_root=cfg.paths.backup_dir,
        machine_id=cfg.identity.machine_id or platform.node(),
        retention_days=cfg.backup.retention_days,
        max_backups=cfg.backup.max_backups,
        compression=cfg.backup.compression,
        journal_root=cfg.paths.temp_dir,
    )
    recovery_required = False
    try:
        if dry_run:
            SyncEngine(mgr, cfg.paths.temp_dir, True, True).execute(plan, dry_run=True)
        else:
            with OperationLock(
                cfg.paths.temp_dir,
                state_root=locate_local_state_dir(cfg),
                machine_id=cfg.identity.machine_id or platform.node(),
                family="restore",
            ):
                journals = JournalStore(cfg.paths.temp_dir)
                journal = journals.begin(
                    "restore",
                    _plan_hash(plan),
                    plan.action_count,
                    backup_snapshot=mgr.snapshot_name,
                    machine_id=cfg.identity.machine_id or platform.node(),
                    superseding=superseding,
                )
                current = [journal]

                def after_backup() -> None:
                    current[0] = journals.transition(current[0], JournalState.BACKED_UP)

                def pre_commit() -> None:
                    safety_gate.require(OperationKind.RESTORE, final=True)
                    current[0] = journals.transition(current[0], JournalState.COMMITTING)

                engine = SyncEngine(
                    backup_manager=mgr,
                    temp_dir=cfg.paths.temp_dir,
                    backup_before_overwrite=True,
                    fail_on_unknown=True,
                    pre_commit_check=pre_commit,
                    before_replace_check=lambda: safety_gate.require(OperationKind.RESTORE, final=True),
                    after_backup=after_backup,
                    # Staging writes siblings into the target: re-check first (CS-460).
                    before_stage_check=lambda: safety_gate.require(OperationKind.RESTORE),
                )
                try:
                    engine.execute(plan, dry_run=False)
                    current[0] = journals.transition(current[0], JournalState.COMMITTED)
                    mgr.prune()
                except Exception as exc:
                    recovery_required = current[0].state is JournalState.COMMITTING
                    failure = JournalState.RECOVERY_REQUIRED if recovery_required else JournalState.FAILED
                    try:
                        current[0] = journals.transition(current[0], failure, failure=exc)
                    except Exception:
                        LOG.exception("Could not persist terminal restore journal state")
                    raise
    finally:
        if extracted_snapshot_dir is not None and not recovery_required:
            shutil.rmtree(extracted_snapshot_dir, ignore_errors=True)


def _resolve_restore_target(cfg: AppConfig, target: str) -> Path:
    if target == "local":
        return locate_local_state_dir(cfg)
    if target == "cloud":
        return cfg.paths.cloud_root_dir
    raise ConfigError(f"Unsupported restore target: {target}")

def _resolve_snapshot_dir(
    backup_root: Path,
    snapshot_name: str | None,
    *,
    allow_legacy_snapshot: bool = False,
) -> Path:
    if snapshot_name:
        snapshot = (backup_root / snapshot_name).resolve()
        if snapshot.exists() and _is_supported_snapshot(snapshot):
            if not _backup_manifest_path(snapshot).is_file() and not allow_legacy_snapshot:
                raise ConfigError("Legacy backup requires --allow-legacy-snapshot and an explicit id")
            return snapshot
        if snapshot.suffix.lower() != ".zip":
            zip_candidate = (backup_root / f"{snapshot_name}.zip").resolve()
            if zip_candidate.exists() and _is_supported_snapshot(zip_candidate):
                if not _backup_manifest_path(zip_candidate).is_file() and not allow_legacy_snapshot:
                    raise ConfigError("Legacy backup requires --allow-legacy-snapshot and an explicit id")
                return zip_candidate
        raise ConfigError(f"Backup snapshot not found: {snapshot_name}", code="BACKUP_NOT_FOUND", params={"name": snapshot_name})

    snapshots = [
        p for p in backup_root.iterdir()
        if _is_supported_snapshot(p) and _backup_manifest_path(p).is_file()
    ] if backup_root.exists() else []
    if not snapshots:
        raise ConfigError(f"No backup snapshots found in: {backup_root}", code="NO_BACKUPS", params={"path": str(backup_root)})
    snapshots.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return snapshots[0]

def _newest_own_snapshot(backup_root: Path, machine_id: str, target: str) -> Path:
    """The snapshot `restore` takes when none is named (CS-514).

    The backup folder is shared: the newest snapshot in it may be another
    machine's, or one a sync took of the other side, and restoring every file
    of it into ``target`` puts those files where they never were. Without
    ``--from`` only this machine's own snapshots qualify, and only one whose
    manifest records every entry as backed up from ``target``.
    """
    candidates: list[Path] = []
    if backup_root.is_dir():
        for path in backup_root.iterdir():
            if not _is_supported_snapshot(path) or not snapshot_belongs_to(path.name, machine_id):
                continue
            if not _backup_manifest_path(path).is_file():
                continue
            try:
                sides = read_backup_manifest_sides(path)
            except ConfigError:
                continue
            if sides and all(side == target for side in sides.values()):
                candidates.append(path)
    if not candidates:
        raise ConfigError(
            f"No backup snapshot of this machine holds only {target}-side files; name one with --from",
            code="NO_OWN_BACKUP_FOR_TARGET",
            params={"target": target},
        )
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0].resolve()


def _is_supported_snapshot(path: Path) -> bool:
    return path.is_dir() or (path.is_file() and path.suffix.lower() == ".zip")

def _backup_manifest_path(snapshot: Path) -> Path:
    return snapshot.with_name(snapshot.name + ".manifest.json")

def _verify_backup_snapshot(
    snapshot: Path, *, allow_legacy_snapshot: bool,
) -> dict[str, tuple[str, int, str | None]] | None:
    """Return the manifest whose payload verified, or None for an allowed legacy backup."""
    manifest_path = _backup_manifest_path(snapshot)
    if not manifest_path.is_file():
        if allow_legacy_snapshot:
            return None
        raise ConfigError("Backup snapshot has no committed codexSync manifest", code="BACKUP_UNTRUSTED")
    entries = _parse_backup_manifest(snapshot)
    actual = _snapshot_hash_inventory(snapshot)
    if actual != {rel: (sha, size) for rel, (sha, size, _side) in entries.items()}:
        raise ConfigError("Backup snapshot contents do not match its committed manifest", code="BACKUP_UNTRUSTED")
    return entries


def _read_backup_manifest_entries(snapshot: Path) -> dict[str, tuple[str, int]]:
    """Parse and structurally validate a snapshot's committed manifest.

    Shared by restore verification and the read-only listing so that a
    snapshot the listing calls ``committed`` is exactly one whose manifest
    restore would accept; only the payload hash comparison is left to restore.
    """
    return {rel: (sha, size) for rel, (sha, size, _side) in _parse_backup_manifest(snapshot).items()}


def read_backup_manifest_sides(snapshot: Path) -> dict[str, str | None]:
    """Which side (``local``/``cloud``) each entry was backed up from.

    ``None`` for an entry written before the side was recorded (CS-293): such
    an entry could have come from either root, and nothing in the snapshot
    says which.
    """
    return {rel: side for rel, (_sha, _size, side) in _parse_backup_manifest(snapshot).items()}


def _parse_backup_manifest(snapshot: Path) -> dict[str, tuple[str, int, str | None]]:
    manifest_path = _backup_manifest_path(snapshot)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError("Backup snapshot manifest is invalid") from exc
    if not isinstance(raw, dict) or raw.get("format") != "codexsync-backup-v1":
        raise ConfigError("Backup snapshot manifest is unsupported")
    if raw.get("committed") is not True:
        raise ConfigError("Backup snapshot manifest is uncommitted")
    if raw.get("snapshot") != snapshot.name or not isinstance(raw.get("entries"), list):
        raise ConfigError("Backup snapshot manifest does not match the selected snapshot")
    entries: dict[str, tuple[str, int, str | None]] = {}
    for item in raw["entries"]:
        if not isinstance(item, dict):
            raise ConfigError("Backup snapshot manifest entry is invalid")
        rel = item.get("relative_path")
        sha = item.get("sha256")
        size = item.get("size")
        side = item.get("side")
        if (
            not isinstance(rel, str)
            or rel in entries
            or not isinstance(sha, str)
            or len(sha) != 64
            or not isinstance(size, int)
            or size < 0
            or side not in (None, *BACKUP_SIDES)
        ):
            raise ConfigError("Backup snapshot manifest entry is invalid")
        entries[rel] = (sha, size, side)
    return entries

def _snapshot_hash_inventory(snapshot: Path) -> dict[str, tuple[str, int]]:
    result: dict[str, tuple[str, int]] = {}
    if snapshot.is_dir():
        for source in snapshot.rglob("*"):
            if source.is_symlink():
                raise ConfigError("Backup snapshot contains a symlink")
            if source.is_file():
                rel = source.relative_to(snapshot).as_posix()
                result[rel] = (_hash_file(source), source.stat().st_size)
        return result
    with zipfile.ZipFile(snapshot, "r") as archive:
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            rel = _safe_zip_relative(entry)
            if rel in result:
                raise ConfigError("Backup zip contains duplicate entries")
            digest = hashlib.sha256()
            with archive.open(entry, "r") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            result[rel] = (digest.hexdigest(), entry.file_size)
    return result

def _build_restore_plan_from_snapshot(
    snapshot: Path,
    destination: Destination,
    include_roots: list[str] | None,
    exclude_globs: list[str],
    temp_root: Path,
) -> tuple[SyncPlan, Path | None]:
    """Plan putting each snapshot entry back where ``destination`` says.

    ``destination(relative_path)`` returns the side and root for that entry,
    or ``None`` to leave it out. The side decides the plan list (`to_local` or
    `to_cloud`), which is what the restore's own backup then records.

    ``include_roots=None`` takes every entry, ignoring today's filters too: a
    rollback puts back what its operation replaced, and the config may have
    narrowed since -- filtering then skipped files silently and still closed
    the journal (CS-492).
    """
    if snapshot.is_dir():
        return _build_restore_plan(snapshot, destination, include_roots, exclude_globs), None
    if snapshot.is_file() and snapshot.suffix.lower() == ".zip":
        return _build_restore_plan_from_zip_snapshot(
            snapshot_zip=snapshot,
            destination=destination,
            include_roots=include_roots,
            exclude_globs=exclude_globs,
            temp_root=temp_root,
        )
    raise ConfigError(f"Unsupported backup snapshot format: {snapshot}")

def _build_restore_plan_from_zip_snapshot(
    snapshot_zip: Path,
    destination: Destination,
    include_roots: list[str] | None,
    exclude_globs: list[str],
    temp_root: Path,
) -> tuple[SyncPlan, Path]:
    path_filter = PathFilter(exclude_globs)
    allowed_roots = _allowed_roots(include_roots)
    staging_dir = temp_root / f".codexsync-restore-{uuid.uuid4().hex}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    plan = SyncPlan()
    seen_entries: set[str] = set()
    with zipfile.ZipFile(snapshot_zip, mode="r") as zf:
        for entry in zf.infolist():
            if entry.is_dir():
                continue
            rel = _safe_zip_relative(entry)
            if rel in seen_entries:
                raise ConfigError(f"Backup zip contains a duplicate entry: {rel}")
            seen_entries.add(rel)
            if _is_semantic_owned(rel):
                raise ConfigError("Legacy restore contains semantic-owned state and requires the semantic restore pipeline")
            if not _filter_allows(rel, allowed_roots, path_filter):
                continue
            where = destination(rel)
            if where is None:
                continue
            side, target_root = where
            staged = staging_dir / f"{uuid.uuid4().hex}.bin"
            with zf.open(entry, "r") as src, staged.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            dst_path = target_root / Path(rel.replace("/", os.sep))
            _require_within(dst_path, target_root, "restore target")
            _plan_list(plan, side).append(CopyAction(src=staged, dst=dst_path, relative_path=rel))
    return plan, staging_dir

def _build_restore_plan(
    snapshot_dir: Path,
    destination: Destination,
    include_roots: list[str] | None,
    exclude_globs: list[str],
) -> SyncPlan:
    path_filter = PathFilter(exclude_globs)
    allowed_roots = _allowed_roots(include_roots)
    plan = SyncPlan()

    snapshot_root = snapshot_dir.resolve()
    for source in snapshot_dir.rglob("*"):
        if source.is_symlink():
            raise ConfigError("Legacy snapshot contains a symlink and cannot be restored safely")
        if not source.is_file():
            continue
        _require_within(source, snapshot_root, "snapshot source")
        rel = source.relative_to(snapshot_dir).as_posix()
        if _is_semantic_owned(rel):
            raise ConfigError("Legacy restore contains semantic-owned state and requires the semantic restore pipeline")
        if not _filter_allows(rel, allowed_roots, path_filter):
            continue
        where = destination(rel)
        if where is None:
            continue
        side, target_root = where
        dst = target_root / Path(rel.replace("/", os.sep))
        _require_within(dst, target_root, "restore target")
        _plan_list(plan, side).append(CopyAction(src=source, dst=dst, relative_path=rel))

    return plan


def _allowed_roots(include_roots: list[str] | None) -> list[str] | None:
    if include_roots is None:
        return None
    return [root.strip("/\\") for root in include_roots if root.strip("/\\")]


def _filter_allows(rel: str, allowed_roots: list[str] | None, path_filter: PathFilter) -> bool:
    """Today's config filters; ``None`` roots means a rollback, which takes everything."""
    if allowed_roots is None:
        return True
    return _is_included_root(rel, allowed_roots) and not path_filter.is_excluded(rel)


def _plan_list(plan: SyncPlan, side: str) -> list[CopyAction]:
    if side == "local":
        return plan.to_local
    if side == "cloud":
        return plan.to_cloud
    raise ConfigError(f"Unsupported restore side: {side}")

def _safe_zip_relative(entry: zipfile.ZipInfo) -> str:
    raw = entry.filename.replace("\\", "/")
    path = PurePosixPath(raw)
    if (
        not raw
        or raw.startswith(("/", "//"))
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or (path.parts and ":" in path.parts[0])
    ):
        raise ConfigError("Backup zip contains an unsafe path")
    unix_mode = (entry.external_attr >> 16) & 0xFFFF
    if unix_mode and stat.S_ISLNK(unix_mode):
        raise ConfigError("Backup zip contains a symlink entry")
    return path.as_posix()
