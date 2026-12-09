"""Stopping a real file sync must leave a truthful journal and a usable mirror."""
import errno
import json
import os
import threading
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from codexsync.app import build_context, run_sync
from codexsync import recovery, sync_engine
from codexsync.backup import BackupManager
from codexsync.cancellation import CancellationToken, OperationCancelled, OperationRolledBack
from codexsync.exceptions import FailSafeError, SafetyPreconditionError
from codexsync.models import DeleteAction
from codexsync.mutation_journal import JournalState, JournalStore
from codexsync.recovery import resume_operation, rollback_operation
from codexsync.sync_engine import SyncEngine
from codexsync.work_scheduler import WorkScheduler
from test_recovery import _StoppedGate, _write_config


@pytest.fixture
def mirror(tmp_path):
    local, cloud = tmp_path / "local-state/data", tmp_path / "cloud/data"
    local.mkdir(parents=True)
    cloud.mkdir(parents=True)
    for name in ("a", "b", "c"):
        (local / name).write_text("new " + name)
        if name != "a":
            (cloud / name).write_text("old")
            os.utime(cloud / name, (1000, 1000))
    config = _write_config(tmp_path)
    gate = _StoppedGate()
    with patch("codexsync.app._make_safety_gate", return_value=gate), patch(
        "codexsync.recovery._make_safety_gate", return_value=gate,
    ):
        yield local, cloud, config, JournalStore(tmp_path / ".tmp"), gate


@pytest.fixture
def private_mirror(mirror):
    _, _, config, _, _ = mirror
    if os.name == "posix":
        private = config.parent / "private-staging"
        private.mkdir(mode=0o700)
        config.write_text(config.read_text().replace(
            "[paths]\n", f'[paths]\nprivate_staging_dirs = ["{private.as_posix()}"]\n',
        ))
    return mirror


@pytest.mark.parametrize("phase", ["stage_chats", "backup_chats", "precommit"])
def test_stop_before_commit_cleans_own_staging_and_next_run_replans(private_mirror, phase):
    local, cloud, config, store, gate = private_mirror
    token = CancellationToken()
    foreign = cloud / ".b.someone-else.codexsync.tmp"
    foreign.write_bytes(b"foreign")
    events = []

    def progress(event):
        events.append(event)
        if event.phase == phase and event.completed == 1:
            token.request_cancel()

    real_require = gate.require
    def check(operation, *, final=False):
        if final and phase == "precommit":
            token.request_cancel()
        return real_require(operation, final=final)

    with patch.object(gate, "require", side_effect=check), pytest.raises(OperationCancelled):
        run_sync(build_context(config), False, cancellation=token, event_progress=progress)
    assert events[-1].status == "cancelled"
    assert store.non_terminal() == []
    only = store.load(next(store.root.glob("*.json")).stem)
    assert only.failure == "OperationCancelled"
    assert only.failure_code == "OPERATION_CANCELLED"
    assert sorted(p.name for p in cloud.iterdir()) == [foreign.name, "b", "c"]
    assert (cloud / "b").read_text() == (cloud / "c").read_text() == "old"
    assert foreign.read_bytes() == b"foreign"
    if os.name == "posix":
        assert not list((config.parent / "private-staging").iterdir())
    (local / "a").write_text("edited after stop")
    run_sync(build_context(config), False)
    assert (cloud / "a").read_text() == "edited after stop"
    assert build_context(config).plan.action_count == 0


@pytest.mark.skipif(os.name != "posix", reason="Windows can delete stages by handle")
def test_stop_without_private_staging_reports_leftovers_and_preserves_a_peer_stage(mirror, caplog):
    _, cloud, config, store, _ = mirror
    token = CancellationToken()
    peer_stages = []

    def stop(event):
        if event.phase == "backup_chats" and event.completed == 1:
            [stage] = cloud.glob(".b.*.codexsync.tmp")
            stage.rename(stage.with_suffix(".peer-moved"))
            stage.write_bytes(b"arrived from a peer")
            peer_stages.append(stage)
            (cloud / "a").write_bytes(b"peer target")
            token.request_cancel()

    with pytest.raises(OperationCancelled):
        run_sync(build_context(config), False, cancellation=token, event_progress=stop)
    [stage] = peer_stages
    assert stage.read_bytes() == b"arrived from a peer"
    assert (cloud / "a").read_bytes() == b"peer target"
    assert (cloud / "b").read_text() == "old"
    assert "private_staging_dirs" in caplog.text
    assert store.non_terminal() == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX private staging")
def test_configured_staging_directory_must_be_private(private_mirror):
    _, cloud, config, store, _ = private_mirror
    private = config.parent / "private-staging"
    private.chmod(0o755)

    with pytest.raises(FailSafeError, match="private_staging_dirs"):
        run_sync(build_context(config), False)
    assert set(p.name for p in cloud.iterdir()) == {"b", "c"}
    assert (cloud / "b").read_text() == (cloud / "c").read_text() == "old"
    assert not list(private.iterdir())
    assert store.non_terminal() == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX private staging")
def test_private_staging_directory_swap_cannot_redirect_preparation(private_mirror):
    _, cloud, config, _, _ = private_mirror
    other = config.parent / "other"
    other.mkdir()
    peer_file = other / "peer.txt"
    peer_file.write_bytes(b"untouched")
    moved = []
    lock = threading.Lock()
    prepare = SyncEngine._prepare_copy

    def replace_directory(engine, item):
        with lock:
            if not moved:
                path = item[1].parent
                saved = path.with_name("relocated-staging")
                path.rename(saved)
                path.symlink_to(other, target_is_directory=True)
                moved.append(path)
        return prepare(engine, item)

    with patch.object(SyncEngine, "_prepare_copy", new=replace_directory), pytest.raises(FailSafeError):
        run_sync(build_context(config), False)
    [stage_link] = moved
    assert stage_link.readlink() == other
    assert set(other.iterdir()) == {peer_file}
    assert peer_file.read_bytes() == b"untouched"
    assert not (cloud / "a").exists()
    assert (cloud / "b").read_text() == (cloud / "c").read_text() == "old"


@pytest.mark.skipif(os.name != "posix", reason="POSIX private staging")
@pytest.mark.parametrize("peer_uses_link", [False, True])
def test_parent_swap_during_final_check_cannot_redirect_private_stage(private_mirror, peer_uses_link):
    _, cloud, config, _, gate = private_mirror
    relocated = cloud.with_name("relocated-data")
    other = config.parent / "other"
    other.mkdir()
    real_require = gate.require

    def require(operation, *, final=False):
        if final and not relocated.exists():
            cloud.rename(relocated)
            if peer_uses_link:
                cloud.symlink_to(other, target_is_directory=True)
            else:
                cloud.mkdir()
        return real_require(operation, final=final)

    with patch.object(gate, "require", side_effect=require), pytest.raises(FailSafeError):
        run_sync(build_context(config), False)
    assert relocated.is_dir()
    assert not (relocated / "a").exists()
    assert not (cloud / "a").exists()
    assert not list(other.iterdir())
    assert (relocated / "b").read_text() == (relocated / "c").read_text() == "old"


@pytest.mark.skipif(os.name != "posix", reason="POSIX private staging")
def test_interrupted_private_commit_without_a_receipt_cannot_claim_rollback(private_mirror, monkeypatch):
    _, cloud, config, store, _ = private_mirror
    real_link = os.link

    class Interrupted(BaseException):
        pass

    def interrupt_after_publication(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        if kwargs.get("dst_dir_fd") is not None and dst == "a":
            raise Interrupted()

    monkeypatch.setattr(os, "link", interrupt_after_publication)
    with pytest.raises(Interrupted):
        run_sync(build_context(config), False)
    [journal] = store.non_terminal()
    assert journal.state == JournalState.COMMITTING
    assert journal.rollback_files is None
    assert (cloud / "a").read_text() == "new a"

    with pytest.raises(FailSafeError, match="receipt"):
        rollback_operation(config, journal.operation_id, dry_run=False)
    assert store.non_terminal() == [journal]
    assert (cloud / "a").read_text() == "new a"
    raw = json.loads((store.root / f"{journal.operation_id}.json").read_text())
    with pytest.raises(ValueError):
        JournalState(raw["state"])  # Older versions decode the JSON value directly.
    raw["rollback_files"] = []
    (store.root / f"{journal.operation_id}.json").write_text(json.dumps(raw))
    with pytest.raises(FailSafeError):
        store.load(journal.operation_id)
    raw["state"] = "PRIVATE_SYNC_RECOVERY_REQUIRED"
    for malformed in ({}, ""):
        raw["rollback_files"] = malformed
        (store.root / f"{journal.operation_id}.json").write_text(json.dumps(raw))
        with pytest.raises(FailSafeError):
            store.load(journal.operation_id)
    raw["rollback_files"] = []
    (store.root / f"{journal.operation_id}.json").write_text(json.dumps(raw))
    assert store.load(journal.operation_id).rollback_files == ()
    raw["requires_rollback_receipt"] = False
    (store.root / f"{journal.operation_id}.json").write_text(json.dumps(raw))
    with pytest.raises(FailSafeError):
        store.load(journal.operation_id)


@pytest.mark.skipif(os.name != "posix", reason="POSIX private staging")
def test_parent_move_at_publication_leaves_rollback_pending(private_mirror, monkeypatch):
    _, cloud, config, store, _ = private_mirror
    relocated = cloud.with_name("relocated-data")
    replace, link = os.replace, os.link

    def move_parent_at_publish(publish):
        def run(src, dst, **kwargs):
            if kwargs.get("dst_dir_fd") is not None and dst == "a":
                cloud.rename(relocated)
                cloud.mkdir()
            return publish(src, dst, **kwargs)
        return run

    monkeypatch.setattr(os, "replace", move_parent_at_publish(replace))
    monkeypatch.setattr(os, "link", move_parent_at_publish(link))
    with pytest.raises(FailSafeError):
        run_sync(build_context(config), False)
    [journal] = store.non_terminal()
    assert (relocated / "a").read_text() == "new a"
    assert not list(cloud.iterdir())
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    assert store.non_terminal() == [journal]
    assert (relocated / "a").read_text() == "new a"


@pytest.mark.skipif(os.name != "posix", reason="POSIX private staging")
def test_directory_disappearing_at_commit_is_never_recreated_before_the_gate(private_mirror, monkeypatch):
    local, cloud, config, _, gate = private_mirror
    (local / "nested").mkdir()
    (local / "nested/file").write_text("new file")
    for existing in [*local.iterdir(), *cloud.iterdir()]:
        if existing.is_file():
            existing.unlink()
    target_parent = cloud / "nested"
    publish = SyncEngine._replace_private_staged
    walk_parent = sync_engine._destination_parent
    disappeared = []

    def prepare_peer_directory(engine, stage, dst, *args, **kwargs):
        if dst.parent == target_parent:
            target_parent.mkdir()
        return publish(engine, stage, dst, *args, **kwargs)

    @contextmanager
    def peer_directory_disappears(path, *args, **kwargs):
        with walk_parent(path, *args, **kwargs) as result:
            yield result
        if path == target_parent and result[1] == target_parent and not disappeared:
            target_parent.rmdir()
            disappeared.append(path)

    real_require = gate.require
    def refuse(operation, *, final=False):
        if final:
            assert not target_parent.exists()
            raise SafetyPreconditionError("Codex started")
        return real_require(operation, final=final)

    monkeypatch.setattr(SyncEngine, "_replace_private_staged", prepare_peer_directory)
    monkeypatch.setattr(sync_engine, "_destination_parent", peer_directory_disappears)
    with patch.object(gate, "require", side_effect=refuse), pytest.raises((FailSafeError, SafetyPreconditionError)):
        run_sync(build_context(config), False, cancellation=CancellationToken())
    assert disappeared == [target_parent]
    assert not target_parent.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX private staging")
def test_file_arriving_at_publication_is_preserved(private_mirror, monkeypatch):
    _, cloud, config, _, _ = private_mirror
    replace, link = os.replace, os.link

    def deliver_at_publish(publish):
        def run(src, dst, **kwargs):
            if kwargs.get("dst_dir_fd") is not None and dst == "a":
                (cloud / "a").write_bytes(b"peer arrival")
            return publish(src, dst, **kwargs)
        return run

    monkeypatch.setattr(os, "replace", deliver_at_publish(replace))
    monkeypatch.setattr(os, "link", deliver_at_publish(link))
    with pytest.raises(FailSafeError):
        run_sync(build_context(config), False)
    assert (cloud / "a").read_bytes() == b"peer arrival"
    assert not list((config.parent / "private-staging").iterdir())


@pytest.mark.skipif(os.name != "posix", reason="POSIX private staging")
@pytest.mark.parametrize("rollback_case", ["overwrite_only", "new_file", "relocated"])
def test_cross_mount_replace_keeps_destination_and_verified_backup(private_mirror, monkeypatch, rollback_case):
    _, cloud, config, store, _ = private_mirror
    real_replace = os.replace
    private = config.parent / "private-staging"
    targets = []
    if rollback_case == "overwrite_only":
        (cloud / "a").write_text("old a")
        os.utime(cloud / "a", (1000, 1000))
    failed_name = "c" if rollback_case == "new_file" else "b"

    def replace(src, dst, **kwargs):
        if dst == cloud / failed_name or (kwargs.get("dst_dir_fd") is not None and dst == failed_name):
            if (source_fd := kwargs.get("src_dir_fd")) is not None:
                identity = os.fstat(source_fd)
                [src] = [entry / src for entry in private.iterdir() if entry.stat().st_ino == identity.st_ino]
            targets.append(src)
            raise OSError(errno.EXDEV, "mount changed before replacement")
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(FailSafeError, match="private_staging_dirs"):
        run_sync(build_context(config), False)
    [stage] = targets
    assert stage.is_relative_to(private)
    assert (cloud / "a").read_text() == "new a"
    expected_b = "new b" if rollback_case == "new_file" else "old"
    assert (cloud / "b").read_text() == expected_b
    assert (cloud / "c").read_text() == "old"
    assert not list(private.iterdir())
    [journal] = store.non_terminal()
    assert journal.state == JournalState.RECOVERY_REQUIRED
    assert journal.backup_snapshot
    expected_applied = ["data/a", "data/b"] if rollback_case == "new_file" else ["data/a"]
    assert [file.relative_path for file in journal.rollback_files] == expected_applied
    if rollback_case == "relocated":
        relocated = cloud.with_name("relocated-data")
        real_identity = recovery._identity

        def move_after_identity(path, **kwargs):
            identity = real_identity(path, **kwargs)
            if (path == cloud or (path == "a" and kwargs.get("dir_fd") is not None)) and not relocated.exists():
                cloud.rename(relocated)
                cloud.mkdir()
            return identity

        with patch.object(recovery, "_identity", move_after_identity), pytest.raises(FailSafeError):
            rollback_operation(config, journal.operation_id, dry_run=False)
        assert store.non_terminal() == [journal]
        assert (relocated / "a").read_text() == "new a"
        assert not list(cloud.iterdir())
        return

    if rollback_case == "new_file":
        with pytest.raises(FailSafeError) as raised:
            rollback_operation(config, journal.operation_id, dry_run=False)
        assert raised.value.code == "ROLLBACK_PUBLIC_FILE_DELETE_UNSAFE"
        assert store.non_terminal() == [journal]
        assert (cloud / "a").read_text() == "new a"
        assert (cloud / "b").read_text() == "new b"
        return

    rollback_operation(config, journal.operation_id, dry_run=False)
    assert store.non_terminal() == []
    assert (cloud / "a").read_text() == "old a"
    assert (cloud / "b").read_text() == (cloud / "c").read_text() == "old"
    path = store.root / f"{journal.operation_id}.json"
    assert JournalState(json.loads(path.read_text())["state"]) is JournalState.FAILED


def test_stop_in_scan_never_begins_a_journal(mirror):
    _, _, config, store, _ = mirror
    from codexsync.filters import PathFilter
    token = CancellationToken()
    visited = []
    def cancel(_self, rel):
        visited.append(rel)
        token.request_cancel()
        return False
    with patch.object(PathFilter, "is_excluded", cancel), pytest.raises(OperationCancelled):
        build_context(config, cancellation=token)
    assert 1 <= len(visited) <= 2
    assert not store.root.exists()


def test_worker_error_during_stop_survives_join_and_no_new_items_start():
    token = CancellationToken()
    active = threading.Barrier(2)
    stopped = threading.Event()
    started = []
    def work(item):
        started.append(item)
        active.wait(timeout=5)
        if item == 0:
            token.request_cancel()
            stopped.set()
        else:
            assert stopped.wait(5)
            raise OSError("cloud file disappeared")
    with WorkScheduler(io_workers=2) as scheduler, pytest.raises(OSError, match="disappeared"):
        scheduler.map_read(work, range(10), cancellation=token)
    assert sorted(started) == [0, 1]


@pytest.mark.parametrize("retry", [False, True])
def test_rollback_removes_new_file_restores_overwrite_and_preserves_untouched(mirror, retry):
    _, cloud, config, store, gate = mirror
    token = CancellationToken()
    events = []
    accepted = []
    def observe(event):
        events.append(event)
        if event.phase == "apply_chats" and event.completed == 2:
            accepted.extend([token.request_cancel(), token.request_rollback()])
            (cloud / "c").write_text("arrived from another machine")

    real_require = gate.require
    def check(operation, *, final=False):
        if retry and operation.value == "restore" and final:
            raise SafetyPreconditionError("Codex started")
        return real_require(operation, final=final)

    with patch.object(gate, "require", side_effect=check), pytest.raises(
        SafetyPreconditionError if retry else OperationRolledBack
    ):
        run_sync(build_context(config), False, cancellation=token, event_progress=observe)
    assert accepted == [False, True]
    if retry:
        [journal] = store.non_terminal()
        assert journal.state == JournalState.RECOVERY_REQUIRED
        assert events[-1].status == "recovery_required"
        rollback_operation(config, journal.operation_id, dry_run=False)
    else:
        assert events[-1].status == "rolled_back"
    assert not (cloud / "a").exists()
    assert (cloud / "b").read_text() == "old"
    assert (cloud / "c").read_text() == "arrived from another machine"
    assert store.non_terminal() == []
    assert any(json.loads(p.read_text())["family"] == "restore" for p in store.root.glob("*.json"))


def test_partial_rollback_retry_leaves_already_restored_files_alone(mirror):
    _, cloud, config, store, gate = mirror
    token = CancellationToken()
    def stop(event):
        if event.phase == "apply_chats" and event.completed == 3:
            token.request_rollback()
    real_require = gate.require
    def check(operation, *, final=False):
        # Fail after two files have actually been restored, rather than on an
        # implementation-specific count of final gate calls. Retry/gate call
        # counts differ across platforms while the filesystem promise does not.
        if (operation.value == "restore" and final
                and (cloud / "b").read_text() == "old"
                and (cloud / "c").read_text() == "old"):
            raise SafetyPreconditionError("Codex started during rollback")
        return real_require(operation, final=final)
    with patch.object(gate, "require", side_effect=check), pytest.raises(SafetyPreconditionError):
        run_sync(build_context(config), False, cancellation=token, event_progress=stop)
    pending = store.non_terminal()
    assert {j.family for j in pending} == {"sync", "restore"}
    original = next(j for j in pending if j.family == "sync")
    assert (cloud / "b").read_text() == "old"
    restored = (cloud / "b").stat()
    rollback_operation(config, original.operation_id, dry_run=False)
    assert store.non_terminal() == []
    assert restored.st_ino == (cloud / "b").stat().st_ino
    assert (cloud / "c").read_text() == "old"
    assert not (cloud / "a").exists()


def test_changed_config_cannot_redirect_a_deletion_rollback_to_another_root(mirror):
    _, cloud, config, store, gate = mirror
    ctx = build_context(config)
    ctx.plan.to_cloud.clear()
    ctx.plan.deletions = [DeleteAction(cloud / "b", "data/b", "cloud")]
    token = CancellationToken()
    def stop(event):
        if event.phase == "delete_chat_files" and event.completed == 1:
            token.request_rollback()
    real_require = gate.require
    def check(operation, *, final=False):
        if operation.value == "recover_rollback":
            raise SafetyPreconditionError("Codex started")
        return real_require(operation, final=final)
    with patch.object(gate, "require", side_effect=check), pytest.raises(SafetyPreconditionError):
        run_sync(ctx, False, cancellation=token, event_progress=stop)
    [journal] = store.non_terminal()
    new_cloud = config.parent / "other-cloud"
    new_cloud.mkdir()
    config.write_text(config.read_text().replace(cloud.parent.as_posix(), new_cloud.as_posix()))
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    assert not (new_cloud / "data/b").exists()
    assert store.non_terminal() == [journal]


def test_stop_during_plan_fingerprint_does_not_open_other_sources(mirror):
    _, _, config, store, _ = mirror
    from pathlib import Path
    ctx = build_context(config)
    token = CancellationToken()
    paths = {a.src for a in ctx.plan.to_cloud}
    reads = []
    real_open = Path.open
    def intercept(path, *args, **kwargs):
        if path in paths:
            reads.append(path)
            token.request_cancel()
        return real_open(path, *args, **kwargs)
    with patch.object(Path, "open", intercept), pytest.raises(OperationCancelled):
        run_sync(ctx, False, cancellation=token)
    assert len(reads) == 1
    assert not store.root.exists()


def test_rollback_requested_during_replace_keeps_its_scope_if_verification_fails(mirror):
    _, cloud, config, store, _ = mirror
    token = CancellationToken()
    from codexsync import sync_engine
    real_replace = os.replace
    real_link = os.link
    real_hash = sync_engine._sha256_file
    requested = []
    def replace_file(src, dst, **kwargs):
        if dst == cloud / "a" or (kwargs.get("dst_dir_fd") is not None and dst == "a"):
            requested.append(token.request_rollback())
        return real_replace(src, dst, **kwargs)
    def link_file(src, dst, **kwargs):
        if kwargs.get("dst_dir_fd") is not None and dst == "a":
            requested.append(token.request_rollback())
        return real_link(src, dst, **kwargs)
    def hash_file(path):
        if path == cloud / "a" and requested:
            raise OSError("read error after replace")
        return real_hash(path)
    with patch("os.replace", replace_file), patch("os.link", link_file), patch.object(
        sync_engine, "_sha256_file", hash_file,
    ), pytest.raises(OSError):
        run_sync(build_context(config), False, cancellation=token)
    assert requested == [True]
    assert (cloud / "a").read_text() == "new a"
    (cloud / "b").write_text("independent edit")
    [original] = store.non_terminal()
    rollback_operation(config, original.operation_id, dry_run=False)
    assert not (cloud / "a").exists()
    assert (cloud / "b").read_text() == "independent edit"


def test_stop_during_staging_removes_empty_directories_created_only_for_staging(private_mirror):
    local, cloud, config, _, _ = private_mirror
    (local / "new/nested").mkdir(parents=True)
    (local / "new/nested/file").write_text("payload")
    (local / "shared").mkdir()
    (local / "shared/file").write_text("payload")
    token = CancellationToken()
    def stop(event):
        if event.phase == "stage_chats" and event.completed == 1:
            (cloud / "shared").mkdir(exist_ok=True)
            (cloud / "shared/peer").write_text("foreign arrival")
            token.request_cancel()
    with pytest.raises(OperationCancelled):
        run_sync(build_context(config), False, cancellation=token, event_progress=stop)
    assert not (cloud / "new").exists()
    assert (cloud / "shared/peer").read_text() == "foreign arrival"
    assert not (cloud / "shared/file").exists()


def test_stop_while_backup_is_copying_does_not_start_the_next_backup(mirror):
    _, cloud, config, store, _ = mirror
    token = CancellationToken()
    started = []
    real = BackupManager.backup_file
    def backup(manager, file, relative, *, side):
        started.append(relative)
        token.request_cancel()
        return real(manager, file, relative, side=side)
    with patch.object(BackupManager, "backup_file", backup), pytest.raises(OperationCancelled):
        run_sync(build_context(config), False, cancellation=token)
    assert started == ["data/b"]
    assert not (cloud / "a").exists()
    assert (cloud / "b").read_text() == "old"
    assert store.non_terminal() == []


def test_retry_after_partial_commit_replans_and_leaves_installed_inode_untouched(mirror):
    local, cloud, config, store, gate = mirror
    token = CancellationToken()
    real_require = gate.require
    def check(operation, *, final=False):
        if final and (cloud / "a").exists():
            raise SafetyPreconditionError("Codex started after first replace")
        return real_require(operation, final=final)
    with patch.object(gate, "require", side_effect=check), pytest.raises(SafetyPreconditionError):
        run_sync(build_context(config), False, cancellation=token)
    [pending] = store.non_terminal()
    first = (cloud / "a").stat().st_ino
    resume_operation(config, pending.operation_id, dry_run=False)
    (local / "c").write_text("edited before retry")
    ctx = build_context(config)
    assert [a.relative_path for a in ctx.plan.to_cloud] == ["data/b", "data/c"]
    run_sync(ctx, False, cancellation=CancellationToken())
    assert (cloud / "a").stat().st_ino == first
    assert (cloud / "c").read_text() == "edited before retry"
