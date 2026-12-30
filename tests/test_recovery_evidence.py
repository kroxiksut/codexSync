"""A rollback must use the journal, backup and destination it actually checked."""
from dataclasses import replace
import hashlib
import json
import os

import pytest

from codexsync import app, recovery
from codexsync.backup import BackupManager
from codexsync.config import load_config
from codexsync.exceptions import FailSafeError, OperationBusyError, SafetyPreconditionError
from codexsync.mutation_journal import AppliedFile, JournalState, JournalStore, rollback_roots_id
from codexsync.operation_lock import OperationLock
from codexsync.recovery import list_journals, resume_operation, rollback_operation
from codexsync.safety_gate import OperationKind
from test_recovery import _StoppedGate, _write_config
from test_recovery_rollback import _state


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    local, cloud = tmp_path / "local-state", tmp_path / "cloud"
    (local / "data").mkdir(parents=True)
    cloud.mkdir()
    gate = _StoppedGate()
    monkeypatch.setattr(recovery, "_make_safety_gate", lambda cfg: gate)
    return _write_config(tmp_path), JournalStore(tmp_path / ".tmp"), gate


@pytest.fixture
def interrupted(tmp_path, workspace):
    config, store, _ = workspace
    live = tmp_path / "local-state/data/a.txt"
    live.write_bytes(b"old")
    manager = BackupManager(tmp_path / "backups", "machine-a")
    journal = store.begin("sync", "a" * 64, 1, backup_snapshot=manager.snapshot_name, machine_id="machine-a")
    backup = manager.backup_file(live, "data/a.txt", side="local")
    manifest = manager.finalize()
    journal = store.transition(journal, JournalState.BACKED_UP)
    journal = store.transition(journal, JournalState.COMMITTING)
    live.write_bytes(b"new")
    journal = store.transition(journal, JournalState.RECOVERY_REQUIRED)
    return config, store, journal, live, backup, manifest


def test_rollback_cannot_close_a_run_that_still_holds_the_lock(tmp_path, workspace):
    config, store, _ = workspace
    with OperationLock(tmp_path / ".tmp", state_root=tmp_path / "local-state", machine_id="machine-a", family="sync"):
        journal = store.begin("sync", "a" * 64, 1, backup_snapshot="pending", machine_id="machine-a")
        with pytest.raises(OperationBusyError):
            rollback_operation(config, journal.operation_id, dry_run=False)
        assert store.non_terminal() == [journal]


def test_a_run_entering_commit_during_recovery_cannot_be_closed_as_untouched(workspace, monkeypatch):
    config, store, gate = workspace
    journal = store.begin("sync", "a" * 64, 1, backup_snapshot="pending", machine_id="machine-a")
    journal = store.transition(journal, JournalState.BACKED_UP)

    def writer_commits(operation, *, final=False):
        if not final:
            store.transition(journal, JournalState.COMMITTING)

    monkeypatch.setattr(gate, "require", writer_commits)
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    assert store.load(journal.operation_id).state is JournalState.COMMITTING


@pytest.mark.parametrize("recover", [resume_operation, rollback_operation])
def test_codex_starting_before_journal_closure_keeps_the_operation_open(workspace, monkeypatch, recover):
    config, store, gate = workspace
    journal = store.begin("sync", "a" * 64, 1, backup_snapshot="pending", machine_id="machine-a")

    def started(operation, *, final=False):
        if final:
            raise SafetyPreconditionError("Codex started")

    monkeypatch.setattr(gate, "require", started)
    with pytest.raises(SafetyPreconditionError):
        recover(config, journal.operation_id, dry_run=False)
    assert store.non_terminal() == [journal]


def test_loss_of_backup_manifest_after_commit_began_does_not_prove_nothing_was_written(interrupted):
    config, store, journal, live, backup, manifest = interrupted
    manifest.rename(manifest.with_suffix(".delayed"))
    for dry_run in (True, False):
        with pytest.raises(FailSafeError):
            rollback_operation(config, journal.operation_id, dry_run=dry_run)
    [item] = list_journals(config)
    assert item.can_resume and not item.can_rollback
    assert store.non_terminal() == [journal]
    assert live.read_bytes() == b"new" and backup.read_bytes() == b"old"


def test_empty_snapshot_and_matching_empty_manifest_cannot_prove_rollback(interrupted, tmp_path):
    config, store, journal, live, backup, manifest = interrupted
    delayed = backup.rename(tmp_path / "delayed")
    raw = json.loads(manifest.read_text())
    raw["entries"] = []
    manifest.write_text(json.dumps(raw))
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    [item] = list_journals(config)
    assert not item.can_rollback and item.can_resume
    assert store.non_terminal() == [journal]
    assert live.read_bytes() == b"new" and delayed.read_bytes() == b"old"


@pytest.mark.parametrize("receipt,state", [
    ({}, "RECOVERY_REQUIRED"), ("", "RECOVERY_REQUIRED"), ([], "COMMITTING"),
])
def test_damaged_receipt_cannot_close_a_handoff_as_if_no_files_were_installed(
    interrupted, tmp_path, receipt, state,
):
    config, store, journal, live, backup, _ = interrupted
    path = store.root / f"{journal.operation_id}.json"
    raw = json.loads(path.read_text())
    raw.update(rollback_files=receipt, state=state,
               rollback_roots=rollback_roots_id(tmp_path / "local-state", tmp_path / "cloud"))
    path.write_text(json.dumps(raw))
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    [item] = list_journals(config)
    assert not item.can_rollback
    assert json.loads(path.read_text()) == raw
    assert live.read_bytes() == b"new" and backup.read_bytes() == b"old"


def test_non_object_journal_stays_visible_as_unreadable_and_blocks_other_writes(interrupted):
    config, store, journal, *_ = interrupted
    path = store.root / f"{journal.operation_id}.json"
    path.write_text("[]")
    [item] = list_journals(config)
    assert not item.readable and not item.can_rollback and not item.can_resume
    with pytest.raises(FailSafeError):
        store.begin("sync", "b" * 64, 1, machine_id="machine-a")
    assert path.read_text() == "[]"


@pytest.mark.parametrize("changed", ["backup", "destination", "handoff_destination"])
def test_snapshot_rollback_does_not_install_unverified_bytes_or_overwrite_a_later_edit(
    interrupted, monkeypatch, changed, tmp_path,
):
    config, store, journal, live, backup, _ = interrupted
    if changed == "handoff_destination":
        info = live.stat()
        receipt = AppliedFile("data/a.txt", "local", True, hashlib.sha256(live.read_bytes()).hexdigest(),
                              (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        journal = replace(journal, rollback_files=(receipt,),
                          rollback_roots=rollback_roots_id(tmp_path / "local-state", tmp_path / "cloud"))
        store.write(journal)
    execute = recovery.execute_restore_plan

    def peer_edit(*args, **kwargs):
        target = backup if changed == "backup" else live
        info = target.stat()
        target.write_bytes(b"own")
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        return execute(*args, **kwargs)

    monkeypatch.setattr(recovery, "execute_restore_plan", peer_edit)
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    assert live.read_bytes() == (b"new" if changed == "backup" else b"own")
    assert store.load(journal.operation_id) == journal


def test_legacy_global_state_journal_cannot_distinguish_a_new_edit_and_requires_manual_comparison(
    tmp_path, workspace,
):
    config, store, _ = workspace
    live = tmp_path / "local-state/.codex-global-state.json"
    live.write_bytes(_state("D:/old"))
    manager = BackupManager(tmp_path / "backups", "machine-a")
    journal = store.begin("chats", "a" * 64, 1, backup_snapshot=manager.snapshot_name, machine_id="machine-a")
    backup = manager.backup_file(live, live.name, side="local")
    manager.finalize()
    journal = store.transition(journal, JournalState.BACKED_UP)
    journal = store.transition(journal, JournalState.COMMITTING)
    live.write_bytes(_state("D:/later"))
    for dry_run in (True, False):
        with pytest.raises(FailSafeError, match="recover resume"):
            rollback_operation(config, journal.operation_id, dry_run=dry_run)
    [item] = list_journals(config)
    assert item.can_resume and not item.can_rollback and "compare" in item.rollback_refusal.lower()
    assert store.non_terminal() == [journal]
    resume_operation(config, journal.operation_id, dry_run=False)
    assert not store.non_terminal()
    assert live.read_bytes() == _state("D:/later") and backup.read_bytes() == _state("D:/old")


def test_changed_global_state_snapshot_is_refused_even_when_the_new_copy_also_validates(
    interrupted_state, monkeypatch,
):
    config, store, journal, live, backup = interrupted_state
    read = recovery._read_snapshot_member

    def peer_edit(*args):
        backup.write_bytes(_state("D:/peer"))
        return read(*args)

    monkeypatch.setattr(recovery, "_read_snapshot_member", peer_edit)
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    assert live.read_bytes() == _state("D:/new")
    assert store.non_terminal() == [journal]


def test_parent_journal_close_failure_does_not_repeat_a_committed_rollback_over_new_work(interrupted, monkeypatch):
    config, store, journal, live, backup, _ = interrupted
    write = JournalStore.write

    def full_disk(self, updated):
        if updated.operation_id == journal.operation_id and updated.state is JournalState.FAILED:
            raise OSError("disk full")
        return write(self, updated)

    with monkeypatch.context() as patch:
        patch.setattr(JournalStore, "write", full_disk)
        with pytest.raises(FailSafeError, match="recover resume"):
            rollback_operation(config, journal.operation_id, dry_run=False)
    assert live.read_bytes() == b"old"
    live.write_bytes(b"later edit")
    for dry_run in (True, False):
        with pytest.raises(FailSafeError, match="recover resume"):
            rollback_operation(config, journal.operation_id, dry_run=dry_run)
    items = list_journals(config)
    [original] = [item for item in items if item.operation_id == journal.operation_id]
    assert not original.can_rollback and original.can_resume
    assert len(items) == 2
    resume_operation(config, journal.operation_id, dry_run=False)
    assert not store.non_terminal()
    assert live.read_bytes() == b"later edit" and backup.read_bytes() == b"old"


@pytest.mark.parametrize("where", ["foreign", "outside"])
def test_legacy_journal_cannot_restore_an_unrelated_snapshot(interrupted, tmp_path, where):
    config, store, journal, live, backup, _ = interrupted
    other = tmp_path / "other"
    other.write_bytes(b"unrelated version")
    folder = tmp_path / ("elsewhere" if where == "outside" else "backups")
    manager = BackupManager(folder, "machine-a" if where == "outside" else "other-machine")
    manager.backup_file(other, "data/a.txt", side="local")
    manager.finalize()
    name = manager.snapshot_name if where == "foreign" else f"../elsewhere/{manager.snapshot_name}"
    journal = replace(journal, backup_snapshot=name)
    store.write(journal)
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    [item] = list_journals(config)
    assert not item.can_rollback
    assert store.non_terminal() == [journal]
    assert live.read_bytes() == b"new" and backup.read_bytes() == b"old"


def test_recovery_never_closes_a_journal_outside_the_journal_directory(workspace):
    config, store, _ = workspace
    journal = store.begin("sync", "a" * 64, 1, machine_id="machine-a")
    path = store.root / f"{journal.operation_id}.json"
    raw = json.loads(path.read_text())
    raw["operation_id"] = "../unrelated"
    unrelated = store.root.parent / "unrelated.json"
    unrelated.write_text(json.dumps(raw))
    with pytest.raises(FailSafeError):
        resume_operation(config, "../unrelated", dry_run=False)
    assert json.loads(unrelated.read_text()) == raw
    assert store.non_terminal() == [journal]


@pytest.fixture
def interrupted_state(tmp_path, workspace, monkeypatch):
    config, store, gate = workspace
    live = tmp_path / "local-state/.codex-global-state.json"
    original, installed = _state("D:/old"), _state("D:/new")
    live.write_bytes(original)

    class PowerCut(BaseException):
        pass

    def interrupt_after_replace(candidate):
        assert candidate == installed
        raise PowerCut

    with monkeypatch.context() as patch:
        patch.setattr(app, "validate_global_state_references", interrupt_after_replace)
        with pytest.raises(PowerCut):
            app.commit_global_state(
                load_config(config), gate, OperationKind.CHAT_MOVE, family="chats", plan_id="a" * 64,
                action_count=1, state_root=live.parent, source=live, original=original, candidate=installed,
            )
    [journal] = store.non_terminal()
    assert journal.state is JournalState.COMMITTING
    assert live.read_bytes() == installed
    return config, store, journal, live, tmp_path / "backups" / journal.backup_snapshot / live.name


@pytest.mark.parametrize("change", ["new_edit", "root_replaced", "snapshot_and_manifest"])
def test_interrupted_global_state_rollback_requires_the_same_root_installed_bytes_and_original(
    interrupted_state, change,
):
    config, store, journal, live, backup = interrupted_state
    if change == "new_edit":
        journal = store.transition(journal, JournalState.RECOVERY_REQUIRED)
        live.write_bytes(_state("D:/edit"))
    elif change == "root_replaced":
        old = live.parent.rename(live.parent.with_name("old-root"))
        live.parent.mkdir()
        live.write_bytes((old / live.name).read_bytes())
    else:
        backup.write_bytes(_state("D:/alternate"))
        manifest = backup.parent.with_name(journal.backup_snapshot + ".manifest.json")
        raw = json.loads(manifest.read_text())
        raw["entries"][0].update(sha256=hashlib.sha256(backup.read_bytes()).hexdigest(), size=backup.stat().st_size)
        manifest.write_text(json.dumps(raw))
    before = live.read_bytes(), backup.read_bytes()
    for dry_run in (True, False):
        with pytest.raises(FailSafeError):
            rollback_operation(config, journal.operation_id, dry_run=dry_run)
    assert (live.read_bytes(), backup.read_bytes()) == before
    assert store.non_terminal() == [journal]


def test_only_guard_aware_readers_can_undo_an_open_state_change(interrupted_state):
    config, store, journal, live, backup = interrupted_state
    path = store.root / f"{journal.operation_id}.json"
    with pytest.raises(ValueError):
        JournalState(json.loads(path.read_text())["state"])  # Older readers decode the state directly.
    journal = store.transition(journal, JournalState.RECOVERY_REQUIRED)
    with pytest.raises(ValueError):
        JournalState(json.loads(path.read_text())["state"])
    rollback_operation(config, journal.operation_id, dry_run=False)
    assert live.read_bytes() == backup.read_bytes() == _state("D:/old")
    assert JournalState(json.loads(path.read_text())["state"]) is JournalState.FAILED
    assert not store.non_terminal()


def test_lost_global_state_guard_cannot_be_interpreted_as_a_legacy_snapshot(interrupted_state):
    config, store, journal, live, backup = interrupted_state
    path = store.root / f"{journal.operation_id}.json"
    raw = json.loads(path.read_text())
    raw.pop("global_state_guard", None)
    path.write_text(json.dumps(raw))
    with pytest.raises(FailSafeError):
        rollback_operation(config, journal.operation_id, dry_run=False)
    assert live.read_bytes() == _state("D:/new") and backup.read_bytes() == _state("D:/old")
    assert json.loads(path.read_text()) == raw
