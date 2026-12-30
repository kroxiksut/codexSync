"""Handing work from one machine to the next (CS-328, `D-018`).

Two machines share one workspace, as they do through a cloud client: one
cloud copy, one manifest, one handoff folder, and a `.codex` each. Nothing
here waits on a real clock or reads the real process list: the gate is
replaced where `app` calls it, and time is injected.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import textwrap
import unittest
from unittest import mock
import uuid

from codexsync.app import (
    HandoffNotDelivered,
    HandoffResult,
    handoff_status,
    run_handoff,
    watch_handoff,
)
from codexsync import app as app_module
from codexsync.config import load_config
from codexsync.exceptions import ConfigError, ConflictError, FailSafeError, SafetyPreconditionError
from codexsync.handoff import (
    STATE_HANDED_OFF,
    STATE_WORKING,
    FileMark,
    Fingerprinter,
    HandoffRecord,
    delivery,
    mark_working,
    read_board,
    record_handoff,
    record_path,
    write_record,
)
from codexsync.notifications import NOTIFY_KEYS, Notifier, message, notify
from codexsync.safety_gate import OperationKind, ProcessState, SafetyDecision

SANDBOX = Path(__file__).resolve().parents[1] / "test-sandbox"


class _Gate:
    def __init__(self, state: ProcessState = ProcessState.STOPPED) -> None:
        self.state = state
        #: Every operation a write asked the gate about, in order.
        self.required: list[OperationKind] = []

    def check(self, operation: OperationKind, *, final: bool = False) -> SafetyDecision:
        allowed = self.state is ProcessState.STOPPED
        return SafetyDecision(operation, self.state, allowed, "test gate")

    def require(self, operation: OperationKind, *, final: bool = False) -> SafetyDecision:
        self.required.append(operation)
        if self.state is ProcessState.RUNNING:
            raise SafetyPreconditionError("Codex is running")
        return self.check(operation, final=final)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Workspace(unittest.TestCase):
    def setUp(self) -> None:
        self.root = SANDBOX / f"handoff-{uuid.uuid4().hex[:8]}"
        self.workspace = self.root / "workspace"
        self.cloud = self.workspace / "sync"
        self.handoff_root = self.workspace / "handoff"
        self.cloud.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root, True)
        self.gate = _Gate()
        patcher = mock.patch("codexsync.app._make_safety_gate", side_effect=lambda cfg: self.gate)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Project file hashes are cached per machine; never in the real one here.
        cache = mock.patch("codexsync.app._project_hash_cache_root", return_value=self.root / "hash-cache")
        cache.start()
        self.addCleanup(cache.stop)

    def machine(self, name: str, *, conflict_policy: str | None = None, **handoff: object) -> tuple[Path, Path]:
        """A `.codex` and a config for machine ``name`` in the shared workspace."""
        local = self.root / name / "codex"
        local.mkdir(parents=True, exist_ok=True)
        extra = "".join(f"{key} = {json.dumps(value)}\n" for key, value in handoff.items())
        config = self.root / name / "config.toml"
        config.write_text(textwrap.dedent(f"""
            [identity]
            machine_id = "{name}"

            [sync]
            mode = "cold"
            session_mode = "all"

            [paths]
            workspace_root_dir = "{self.workspace.as_posix()}"
            local_state_dir = "{local.as_posix()}"
            cloud_root_dir = "{self.cloud.as_posix()}"
            backup_dir = "{(self.workspace / 'backups').as_posix()}"
            temp_dir = "{(self.workspace / '.tmp').as_posix()}"

            [guardian]
            root_dir = "{(self.workspace / 'guardian').as_posix()}"

            [semantic]
            root_dir = "{(self.workspace / 'semantic').as_posix()}"

            [targets]
            include_roots = ["sessions", "skills"]

            [backup]
            backup_before_overwrite = true
            compression = "none"

            [state]
            manifest_file = "{(self.workspace / 'manifest.json').as_posix()}"

            [conflict]
            policy = "{conflict_policy or 'prefer_newer_mtime'}"
        """).strip() + f"""

[handoff]
root_dir = "{self.handoff_root.as_posix()}"
{extra}""", encoding="utf-8")
        return config, local

    @staticmethod
    def write(path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    def session(root: Path, session_id: str, records: int = 1) -> Path:
        path = root / "sessions" / "2026" / "09" / "27" / f"rollout-{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "session_meta", "payload": {"id": session_id, "cwd": "C:/work"}}]
        rows += [{"type": "event", "n": index} for index in range(records)]
        path.write_bytes(b"".join(json.dumps(row, sort_keys=True).encode() + b"\n" for row in rows))
        return path


class HandoffRecordTests(_Workspace):
    def test_a_record_reads_back_exactly(self) -> None:
        record = HandoffRecord(
            "laptop", STATE_HANDED_OFF, "2026-09-27T10:00:00Z", "abc", 3, "2026-09-27T10:00:00Z",
            {"desktop": "def"}, {"k": FileMark(5, "0" * 64)},
        )
        write_record(self.handoff_root, record)
        board = read_board(self.handoff_root)
        self.assertEqual(board.records, {"laptop": record})
        self.assertEqual(board.unreadable, {})
        leftovers = [path.name for path in self.handoff_root.iterdir() if path.name != "laptop.json"]
        self.assertEqual(leftovers, [], "the staging file must not stay behind")

    def test_a_half_delivered_file_is_not_believed(self) -> None:
        write_record(self.handoff_root, HandoffRecord("laptop", STATE_WORKING, "t"))
        path = record_path(self.handoff_root, "laptop")
        path.write_text(path.read_text(encoding="utf-8").replace("working", "handed_off"), encoding="utf-8")
        board = read_board(self.handoff_root)
        self.assertEqual(board.records, {})
        self.assertIn("laptop.json", board.unreadable)

    def test_a_copy_under_another_machines_name_is_not_adopted(self) -> None:
        write_record(self.handoff_root, HandoffRecord("laptop", STATE_WORKING, "t"))
        shutil.copyfile(record_path(self.handoff_root, "laptop"), self.handoff_root / "desktop.json")
        board = read_board(self.handoff_root)
        self.assertEqual(set(board.records), {"laptop"})
        self.assertIn("desktop.json", board.unreadable)

    def test_pending_is_decided_by_id_never_by_time(self) -> None:
        write_record(self.handoff_root, HandoffRecord("desktop", STATE_HANDED_OFF, "2000-01-01T00:00:00Z", "d1"))
        write_record(self.handoff_root, HandoffRecord(
            "laptop", STATE_HANDED_OFF, "2099-01-01T00:00:00Z", "l1", accepted={"desktop": "d0"},
        ))
        board = read_board(self.handoff_root)
        self.assertEqual([record.machine for record in board.pending("laptop")], ["desktop"])
        write_record(self.handoff_root, HandoffRecord(
            "laptop", STATE_HANDED_OFF, "1990-01-01T00:00:00Z", "l1", accepted={"desktop": "d1"},
        ))
        self.assertEqual(read_board(self.handoff_root).pending("laptop"), [])

    def test_a_handoff_a_later_one_carries_is_not_waited_for_on_a_third_machine(self) -> None:
        from codexsync.handoff import awaiting_delivery, delivery

        # A hands off config.toml = h1; B takes it, edits it to h2, hands off (CS-438).
        a = HandoffRecord("a", STATE_HANDED_OFF, "t", "a1", files={"k": FileMark(1, "h1"), "j": FileMark(1, "x")})
        b = HandoffRecord(
            "b", STATE_HANDED_OFF, "t", "b1", accepted={"a": "a1"},
            files={"k": FileMark(1, "h2"), "j": FileMark(1, "x")},
        )
        current = {"k": FileMark(1, "h2"), "j": FileMark(1, "x")}
        self.assertFalse(delivery(a, current).delivered, "A's own fingerprint can never match again")
        self.assertEqual(awaiting_delivery([a, b]), [b])
        self.assertTrue(all(delivery(record, current).delivered for record in awaiting_delivery([a, b])))
        # B took an older handoff of A's: A's latest is still waited for.
        older = HandoffRecord("b", STATE_HANDED_OFF, "t", "b1", accepted={"a": "a0"}, files=dict(b.files))
        self.assertEqual(awaiting_delivery([a, older]), [a, older])
        # B's fingerprint does not name a file A handed off: still waited for.
        partial = HandoffRecord("b", STATE_HANDED_OFF, "t", "b1", accepted={"a": "a1"}, files={"k": FileMark(1, "h2")})
        self.assertEqual(awaiting_delivery([a, partial]), [a, partial])

    def test_the_wait_returns_when_only_a_superseded_handoff_differs(self) -> None:
        from codexsync.app import _wait_for_delivery

        a = HandoffRecord("a", STATE_HANDED_OFF, "t", "a1", files={"k": FileMark(1, "h1")})
        b = HandoffRecord("b", STATE_HANDED_OFF, "t", "b1", accepted={"a": "a1"}, files={"k": FileMark(1, "h2")})
        prints = mock.Mock()
        prints.files.return_value = {"k": FileMark(1, "h2")}
        clock = iter([0.0, 0.0])
        waited = _wait_for_delivery(
            None, [a, b], prints, wait_seconds=60.0, poll_seconds=1.0,
            monotonic=lambda: next(clock), sleep=lambda seconds: self.fail("must not wait"), on_wait=None,
        )
        self.assertEqual(waited, 0.0)

    def test_a_run_that_handed_nothing_off_keeps_the_previous_handoff(self) -> None:
        first = record_handoff(self.handoff_root, "laptop", files={"k": FileMark(1, "a")}, taken=())
        again = record_handoff(self.handoff_root, "laptop", files={"k": FileMark(2, "b")}, taken=(), new_handoff=False)
        self.assertEqual(again.handoff_id, first.handoff_id)
        self.assertEqual(again.files, first.files)
        self.assertEqual(again.generation, first.generation)
        fresh = record_handoff(self.handoff_root, "laptop", files={"k": FileMark(2, "b")}, taken=())
        self.assertNotEqual(fresh.handoff_id, first.handoff_id)
        self.assertEqual(fresh.generation, first.generation + 1)

    def test_marking_working_keeps_the_last_handoff(self) -> None:
        handed = record_handoff(self.handoff_root, "laptop", files={"k": FileMark(1, "a")}, taken=())
        working = mark_working(self.handoff_root, "laptop")
        self.assertEqual(working.state, STATE_WORKING)
        self.assertEqual((working.handoff_id, working.files), (handed.handoff_id, handed.files))


class DeliveryTests(_Workspace):
    def test_delivery_recognizes_late_replacement_with_the_same_size_and_timestamp(self) -> None:
        config, _ = self.machine("laptop")
        cfg = load_config(config)
        path = self.write(self.cloud / "skills" / "tool.md", "new")
        record = HandoffRecord("desktop", STATE_HANDED_OFF, "t", "d1", files=Fingerprinter().files(cfg))
        self.write(path, "old")
        stamp = path.stat()
        clock = _Clock()

        def finish_delivery(seconds):
            clock.sleep(seconds)
            self.write(path, "new")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        waited = app_module._wait_for_delivery(
            cfg, [record], Fingerprinter(), wait_seconds=2, poll_seconds=1,
            monotonic=clock.monotonic, sleep=finish_delivery, on_wait=None,
        )
        self.assertEqual(waited, 1)

    def test_fresh_delivery_does_not_confirm_a_file_changed_while_hashing(self) -> None:
        from codexsync import handoff as handoff_module

        config, _ = self.machine("laptop")
        cfg = load_config(config)
        self.write(self.cloud / "skills" / "a.md", "one")
        prints = Fingerprinter()
        record = HandoffRecord("a", STATE_HANDED_OFF, "t", "a1", files=prints.files(cfg))
        real = handoff_module._sha256

        def change_after_read(path):
            digest = real(path)
            path.write_text("longer", encoding="utf-8")
            return digest

        with mock.patch.object(handoff_module, "_sha256", change_after_read):
            self.assertFalse(delivery(record, prints.files(cfg, fresh=True)).delivered)

    def test_missing_cloud_root_cannot_be_announced_as_an_empty_handoff(self) -> None:
        from codexsync.handoff import HandoffError

        config, _ = self.machine("laptop")
        self.cloud.rmdir()
        with self.assertRaises(HandoffError):
            Fingerprinter().files(load_config(config), strict=True)

    def test_delivery_is_rechecked_when_cached_file_changes_without_a_timestamp_change(self) -> None:
        from codexsync.app import _wait_for_delivery, HandoffNotDelivered
        from codexsync.handoff import path_key

        config, _ = self.machine("laptop")
        cfg = load_config(config)
        path = self.write(self.cloud / "skills" / "a.md", "one")
        second = self.write(self.cloud / "skills" / "b.md", "two")
        prints = Fingerprinter()
        marks = prints.files(cfg)
        a = HandoffRecord("a", STATE_HANDED_OFF, "t", "a1", files={path_key("skills/a.md"): marks[path_key("skills/a.md")]})
        b = HandoffRecord("b", STATE_HANDED_OFF, "t", "b1", files={path_key("skills/b.md"): marks[path_key("skills/b.md")]})
        second.unlink()
        stamp = path.stat()
        clock = _Clock()

        def arrive(seconds):
            clock.sleep(seconds)
            path.write_text("bad", encoding="utf-8")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.write(second, "two")

        with self.assertRaises(HandoffNotDelivered):
            _wait_for_delivery(cfg, [a, b], prints, wait_seconds=1, poll_seconds=1,
                               monotonic=clock.monotonic, sleep=arrive, on_wait=None)

    def test_own_handoff_refuses_a_file_added_while_hashing(self) -> None:
        from codexsync import handoff as handoff_module
        from codexsync.handoff import HandoffError

        config, _ = self.machine("laptop")
        cfg = load_config(config)
        self.write(self.cloud / "skills" / "a.md", "one")
        real = handoff_module._sha256

        def late_file(path):
            digest = real(path)
            self.write(self.cloud / "skills" / "b.md", "late")
            return digest

        with mock.patch.object(handoff_module, "_sha256", late_file):
            with self.assertRaises(HandoffError):
                Fingerprinter().files(cfg, strict=True)

    def test_own_handoff_rehashes_even_if_size_and_time_are_restored(self) -> None:
        config, _ = self.machine("laptop")
        cfg = load_config(config)
        path = self.write(self.cloud / "skills" / "a.md", "one")
        stamp = path.stat()
        fingerprints = Fingerprinter()
        before = fingerprints.files(cfg, strict=True)
        path.write_text("two", encoding="utf-8")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertNotEqual(before, fingerprints.files(cfg, strict=True))

    def test_every_file_must_match_and_extra_files_do_not_matter(self) -> None:
        config, _ = self.machine("laptop")
        cfg = load_config(config)
        self.write(self.cloud / "skills" / "a.md", "one")
        fingerprints = Fingerprinter()
        record = HandoffRecord("desktop", STATE_HANDED_OFF, "t", "d1", files=fingerprints.files(cfg))
        self.assertTrue(delivery(record, fingerprints.files(cfg)).delivered)
        self.write(self.cloud / "skills" / "b.md", "extra")
        self.assertTrue(delivery(record, fingerprints.files(cfg)).delivered)
        self.write(self.cloud / "skills" / "a.md", "different")
        late = delivery(record, fingerprints.files(cfg))
        self.assertEqual((late.delivered, late.differing, late.missing), (False, 1, 0))
        (self.cloud / "skills" / "a.md").unlink()
        self.assertEqual(delivery(record, fingerprints.files(cfg)).missing, 1)

    def test_this_machines_own_fingerprint_never_skips_an_unreadable_file(self) -> None:
        from codexsync import handoff as handoff_module
        from codexsync.handoff import HandoffError

        config, _ = self.machine("laptop")
        cfg = load_config(config)
        self.write(self.cloud / "skills" / "a.md", "one")
        real = handoff_module._sha256
        failures = [2]

        def flaky(path):
            if failures[0] > 0:
                failures[0] -= 1
                raise PermissionError(32, "held by the cloud client")
            return real(path)

        pauses: list[float] = []
        with mock.patch.object(handoff_module, "_sha256", flaky):
            marks = Fingerprinter(sleep=pauses.append).files(cfg, strict=True)
        self.assertEqual(len(marks), 1, "a brief lock is waited out")
        self.assertEqual(len(pauses), 2)
        with mock.patch.object(handoff_module, "_sha256", side_effect=PermissionError(32, "held")):
            with self.assertRaises(HandoffError):
                Fingerprinter(sleep=lambda seconds: None).files(cfg, strict=True)
            self.assertEqual(Fingerprinter().files(cfg), {}, "a look at others' handoffs stays lenient")

    def test_secrets_and_staging_files_are_never_fingerprinted(self) -> None:
        config, _ = self.machine("laptop")
        cfg = load_config(config)
        self.write(self.cloud / "skills" / "auth.json", "{}")
        self.write(self.cloud / "skills" / ".a.md.x.codexsync.tmp", "half")
        self.assertEqual(Fingerprinter().files(cfg), {})

    def test_the_fingerprint_names_no_path(self) -> None:
        config, _ = self.machine("laptop")
        self.write(self.cloud / "skills" / "secret-project-name.md", "x")
        keys = list(Fingerprinter().files(load_config(config)))
        self.assertEqual(len(keys), 1)
        self.assertNotIn("secret", keys[0])


class RunHandoffTests(_Workspace):
    def test_profile_changed_after_settings_plan_prevents_the_first_replace(self) -> None:
        config, local = self.machine("desktop")
        _, other = self.machine("other")
        self.write(local / "skills" / "tool.md", "old profile")
        real = app_module.build_context

        def redirect_profile(*args, **kwargs):
            context = real(*args, **kwargs)
            self.write(config, config.read_text(encoding="utf-8").replace(local.as_posix(), other.as_posix()))
            return context

        with mock.patch.object(app_module, "build_context", redirect_profile):
            with self.assertRaises(SafetyPreconditionError):
                run_handoff(config)
        self.assertFalse((self.cloud / "skills" / "tool.md").exists())

    def test_changed_profile_between_phases_cannot_receive_chats_for_the_original_target(self) -> None:
        config, local = self.machine("desktop")
        _, other = self.machine("other")
        chat = "33333333-3333-3333-3333-333333333333"
        self.session(self.cloud, chat)

        def switch_profile(phase, _done, _total):
            if phase == "sync_chats":
                self.write(config, config.read_text(encoding="utf-8").replace(local.as_posix(), other.as_posix()))

        with self.assertRaises(SafetyPreconditionError):
            run_handoff(config, progress=switch_profile)
        self.assertFalse((other / "sessions").exists())

    def test_profile_changed_during_planning_cannot_publish_the_other_profiles_files(self) -> None:
        config, local = self.machine("desktop")
        _, other = self.machine("other")
        self.write(other / "skills" / "tool.md", "other profile")
        real = app_module._full_sync_chat_plan

        def redirect_profile(*args, **kwargs):
            plan = real(*args, **kwargs)
            self.write(config, config.read_text(encoding="utf-8").replace(local.as_posix(), other.as_posix()))
            return plan

        with mock.patch.object(app_module, "_full_sync_chat_plan", redirect_profile):
            with self.assertRaises(SafetyPreconditionError):
                run_handoff(config)
        self.assertFalse((self.cloud / "skills" / "tool.md").exists())
        self.assertFalse(read_board(self.handoff_root).records)

    def test_a_proven_cloud_deletion_alone_must_replace_the_stale_fingerprint(self) -> None:
        config, local = self.machine("desktop")
        config.write_text(config.read_text(encoding="utf-8").replace(
            "[sync]\n", '[sync]\ndelete_policy = "propagate"\n',
        ), encoding="utf-8")
        for name in ("tool", "keep", "also-keep"):
            self.write(local / "skills" / f"{name}.md", name)
        first = run_handoff(config)
        (local / "skills" / "tool.md").unlink()
        second = run_handoff(config)
        self.assertFalse((self.cloud / "skills" / "tool.md").exists())
        self.assertNotEqual(second.record.handoff_id, first.record.handoff_id)
        self.assertEqual(second.record.files, Fingerprinter().files(load_config(config), strict=True))

    def test_rollback_after_commit_record_failure_preserves_a_later_codex_edit(self) -> None:
        from codexsync.mutation_journal import JournalState, JournalStore
        from codexsync.recovery import rollback_operation

        config, local = self.machine("desktop", conflict_policy="prefer_cloud")
        destination = self.write(local / "skills" / "tool.md", "old")
        os.utime(destination, (1000, 1000))
        self.write(self.cloud / "skills" / "tool.md", "received")
        transition = JournalStore.transition

        def fail_commit(store, journal, state, **kwargs):
            if state is JournalState.COMMITTED:
                raise OSError("disk full writing journal")
            return transition(store, journal, state, **kwargs)

        with mock.patch.object(JournalStore, "transition", fail_commit), self.assertRaises(OSError):
            run_handoff(config)
        self.assertEqual(destination.read_text(encoding="utf-8"), "received")
        store = JournalStore(load_config(config).paths.temp_dir)
        [journal] = store.non_terminal()
        self.write(destination, "new private edit")
        with mock.patch("codexsync.recovery._make_safety_gate", return_value=self.gate):
            for dry_run in (True, False):
                with self.assertRaises(app_module.FailSafeError):
                    rollback_operation(config, journal.operation_id, dry_run=dry_run)
        self.assertEqual(destination.read_text(encoding="utf-8"), "new private edit")
        self.assertEqual(store.non_terminal(), [journal])

    def test_power_loss_without_a_receipt_does_not_authorize_rollback_over_new_work(self) -> None:
        from codexsync.mutation_journal import JournalState, JournalStore
        from codexsync.recovery import list_journals, rollback_operation

        class PowerLoss(BaseException):
            pass

        config, local = self.machine("desktop", conflict_policy="prefer_cloud")
        destination = self.write(local / "skills" / "tool.md", "old")
        os.utime(destination, (1000, 1000))
        self.write(self.cloud / "skills" / "tool.md", "received")
        transition = JournalStore.transition

        def interrupt(store, journal, state, **kwargs):
            if state is JournalState.COMMITTED:
                raise PowerLoss()
            return transition(store, journal, state, **kwargs)

        with mock.patch.object(JournalStore, "transition", interrupt), self.assertRaises(PowerLoss):
            run_handoff(config)
        self.assertEqual(destination.read_text(encoding="utf-8"), "received")
        self.write(destination, "later work")
        [journal] = list_journals(config)
        self.assertFalse(journal.can_rollback)
        with mock.patch("codexsync.recovery._make_safety_gate", return_value=self.gate):
            with self.assertRaises(app_module.FailSafeError):
                rollback_operation(config, journal.operation_id, dry_run=False)
        self.assertEqual(destination.read_text(encoding="utf-8"), "later work")

    def test_restart_after_settings_commit_accepts_only_the_verified_local_replacement(self) -> None:
        desktop, local = self.machine("desktop")
        laptop, target = self.machine("laptop", conflict_policy="prefer_local")
        for root in (local, target):
            self.write(root / ".codex-global-state.json", '{"local-projects":{}}')
        self.write(local / "skills" / "tool.md", "sent by desktop")
        self.write(local / "skills" / "other.md", "another setting")
        sent = run_handoff(desktop)
        edit = self.write(target / "skills" / "tool.md", "laptop edit")
        with mock.patch.object(app_module, "apply_session_transfer", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                run_handoff(laptop, wait_seconds=0)

        published = self.cloud / "skills" / "tool.md"
        self.assertEqual(published.read_text(encoding="utf-8"), "laptop edit")
        self.assertEqual(read_board(self.handoff_root).pending("laptop"), [sent.record])
        self.write(edit, "new private edit after restart")
        self.write(published, "unverified other copy")
        with self.assertRaises(HandoffNotDelivered):
            run_handoff(laptop, wait_seconds=0)
        self.assertEqual(published.read_text(encoding="utf-8"), "unverified other copy")
        self.write(published, "laptop edit")
        self.assertTrue(handoff_status(laptop, check_delivery=True).deliveries[0].delivered)
        self.assertFalse(app_module.preview_full_sync(laptop).waiting_for)
        retried = run_handoff(laptop, wait_seconds=0)
        self.assertFalse(retried.deferred)
        self.assertEqual(retried.record.accepted, {"desktop": sent.record.handoff_id})
        self.assertEqual(published.read_text(encoding="utf-8"), "new private edit after restart")
        self.assertEqual(edit.read_text(encoding="utf-8"), "new private edit after restart")

    def test_chat_sent_over_a_delivered_prefix_survives_project_failure_and_retry(self) -> None:
        desktop, local = self.machine("desktop")
        laptop, target = self.machine("laptop")
        for root in (local, target):
            self.write(root / ".codex-global-state.json", '{"local-projects":{}}')
        chat = "33333333-3333-3333-3333-333333333333"
        self.session(local, chat, records=1)
        sent = run_handoff(desktop)
        path = self.session(target, chat, records=2)
        with mock.patch.object(app_module, "sync_projects", side_effect=app_module.ProjectsNotCarried("busy")):
            partial = run_handoff(laptop, wait_seconds=0)
        self.assertEqual(partial.deferred, ("desktop",))
        self.assertEqual(partial.session_actions, 1)
        self.assertEqual(read_board(self.handoff_root).pending("laptop"), [sent.record])
        self.session(target, chat, records=3)
        latest = path.read_bytes()
        retried = run_handoff(laptop, wait_seconds=0)
        self.assertFalse(retried.deferred)
        self.assertEqual(retried.record.accepted, {"desktop": sent.record.handoff_id})
        self.assertEqual(path.read_bytes(), latest)
        from codexsync.jsonl_codec import open_jsonl

        [mirror] = list((self.cloud / "sessions").rglob("rollout-*"))
        with open_jsonl(mirror) as content:
            self.assertEqual(content.read(), latest)

    def test_owed_marker_failure_stops_before_publishing_an_unannounced_file(self) -> None:
        desktop, local = self.machine("desktop")
        self.write(local / "skills" / "tool.md", "new work")
        marker = app_module._handoff_owed_marker(load_config(desktop), "desktop")
        marker.mkdir(parents=True)
        with self.assertRaises(app_module.FailSafeError):
            run_handoff(desktop)
        self.assertFalse((self.cloud / "skills" / "tool.md").exists())
        self.assertFalse(read_board(self.handoff_root).records)

    def test_mirror_changed_after_delivery_is_not_loaded_or_acknowledged(self) -> None:
        desktop, local = self.machine("desktop")
        laptop, target = self.machine("laptop")
        self.write(local / "skills" / "tool.md", "original")
        sent = run_handoff(desktop)
        mirror = self.cloud / "skills" / "tool.md"
        real = app_module._full_sync_chat_plan

        def change_mirror(*args, **kwargs):
            plan = real(*args, **kwargs)
            self.write(mirror, "stale")
            return plan

        with mock.patch.object(app_module, "_full_sync_chat_plan", change_mirror):
            with self.assertRaises(HandoffNotDelivered):
                run_handoff(laptop, wait_seconds=0)
        self.assertFalse((target / "skills" / "tool.md").exists())
        self.assertEqual(read_board(self.handoff_root).pending("laptop"), [sent.record])

    def test_new_generation_during_settings_planning_stops_before_first_write(self) -> None:
        desktop, local = self.machine("desktop")
        laptop, target = self.machine("laptop")
        self.write(local / "skills" / "tool.md", "original")
        sent = run_handoff(desktop)
        real = app_module.build_context

        def publish_again(*args, **kwargs):
            context = real(*args, **kwargs)
            record_handoff(self.handoff_root, "desktop", files=sent.record.files, taken=())
            return context

        with mock.patch.object(app_module, "build_context", publish_again):
            with self.assertRaises(SafetyPreconditionError):
                run_handoff(laptop, wait_seconds=0)
        self.assertFalse((target / "skills" / "tool.md").exists())
        self.assertIsNone(read_board(self.handoff_root).own("laptop"))

    def test_new_chat_during_settings_planning_stops_before_first_write(self) -> None:
        desktop, local = self.machine("desktop")
        self.write(local / "skills" / "tool.md", "original")
        real = app_module.build_context

        def new_chat(*args, **kwargs):
            context = real(*args, **kwargs)
            self.session(local, "22222222-2222-2222-2222-222222222222")
            return context

        with mock.patch.object(app_module, "build_context", new_chat):
            with self.assertRaises(SafetyPreconditionError):
                run_handoff(desktop)
        self.assertFalse((self.cloud / "skills" / "tool.md").exists())
        self.assertFalse(read_board(self.handoff_root).records)

    def test_three_machine_round_trip_retries_a_partial_step_without_losing_work(self) -> None:
        machines = {name: self.machine(name) for name in ("a", "b", "c")}
        for _, root in machines.values():
            self.write(root / ".codex-global-state.json", '{"local-projects":{}}')
        for name in ("a", "b", "c"):
            config, root = machines[name]
            if name != "a":
                previous = "a" if name == "b" else "b"
                if name == "c":
                    with mock.patch("codexsync.app.sync_projects", side_effect=app_module.ProjectsNotCarried("locked")):
                        partial = run_handoff(config)
                    self.assertIn(previous, partial.deferred)
                run_handoff(config)
            self.write(root / "skills" / f"{name}.md", name)
            run_handoff(config)
        config, root = machines["a"]
        run_handoff(config)
        for name in machines:
            self.assertEqual((root / "skills" / f"{name}.md").read_text(encoding="utf-8"), name)
        again = run_handoff(config)
        self.assertEqual(again.sync_actions, 0)
        self.assertEqual(again.session_actions, 0)

    def test_new_source_chat_after_planning_stops_before_settings_are_written(self) -> None:
        desktop, codex = self.machine("desktop")
        self.write(codex / "skills" / "tool.md", "one")
        real = app_module._full_sync_chat_plan

        def changed(*args, **kwargs):
            plan = real(*args, **kwargs)
            self.session(codex, "22222222-2222-2222-2222-222222222222")
            return plan

        with mock.patch.object(app_module, "_full_sync_chat_plan", changed):
            with self.assertRaises(SafetyPreconditionError):
                run_handoff(desktop)
        self.assertFalse((self.cloud / "skills" / "tool.md").exists())
        self.assertFalse(read_board(self.handoff_root).records)

    def test_failed_project_step_keeps_incoming_generation_pending_until_retry(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, laptop_codex = self.machine("laptop")
        for root in (desktop_codex, laptop_codex):
            self.write(root / ".codex-global-state.json", '{"local-projects":{}}')
        self.write(desktop_codex / "skills" / "tool.md", "one")
        sent = run_handoff(desktop)
        with mock.patch("codexsync.app.sync_projects", side_effect=app_module.ProjectsNotCarried("unavailable")):
            partial = run_handoff(laptop)
        self.assertIn("projects", partial.steps_not_done)
        self.assertEqual(partial.deferred, ("desktop",))
        self.assertEqual([r.handoff_id for r in read_board(self.handoff_root).pending("laptop")], [sent.record.handoff_id])
        retried = run_handoff(laptop)
        self.assertEqual(retried.deferred, ())
        self.assertEqual(read_board(self.handoff_root).pending("laptop"), [])

    def test_forced_undelivered_generation_is_not_acknowledged(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, _ = self.machine("laptop")
        self.write(desktop_codex / "skills" / "tool.md", "one")
        sent = run_handoff(desktop)
        (self.cloud / "skills" / "tool.md").unlink()
        result = run_handoff(laptop, wait_seconds=0, accept_undelivered=True)
        self.assertEqual(result.deferred, ("desktop",))
        self.assertEqual([r.handoff_id for r in read_board(self.handoff_root).pending("laptop")], [sent.record.handoff_id])

    def test_cooperative_stop_joins_the_chat_scan_before_any_handoff_write(self) -> None:
        from codexsync import session_catalog
        from codexsync.cancellation import CancellationToken, OperationCancelled
        from codexsync.progress_log import iter_progress_records

        config, codex = self.machine("desktop")
        self.session(codex, "first")
        self.session(codex, "second")
        settings = self.write(codex / "skills" / "project.txt", "local settings")
        token = CancellationToken(allow_rollback=False)
        events = []

        def progress(phase: str, done: int, total: int) -> None:
            if phase == "sessions" and done == 1:
                token.request_cancel()

        with mock.patch.object(session_catalog, "_scan_jsonl", wraps=session_catalog._scan_jsonl) as read:
            with self.assertRaises(OperationCancelled):
                run_handoff(config, progress=progress, cancellation=token, event_progress=events.append)

        self.assertEqual(read.call_count, 1, "stop before decoding the next chat")
        self.assertFalse((self.cloud / settings.relative_to(codex)).exists())
        self.assertFalse(app_module._handoff_owed_marker(load_config(config), "desktop").exists())
        self.assertFalse(read_board(self.handoff_root).records)
        self.assertEqual([event.status for event in events], ["cancelled"])
        folder = app_module.progress_events_folder(config)
        records = [record for log in folder.glob("sync-*.complete.jsonl") for record in iter_progress_records(log)]
        self.assertEqual([record["status"] for record in records], ["cancelled"])

    def test_settings_noop_locks_full_sync_into_finish_mode_before_chats(self) -> None:
        from codexsync.cancellation import CancellationToken

        config, _ = self.machine("desktop")
        token = CancellationToken(allow_rollback=False)
        observed = []

        def progress(phase: str, done: int, total: int) -> None:
            if phase == "sync_chats" and done == 0:
                observed.append((token.state, token.request_cancel(), token.request_rollback()))

        result = run_handoff(config, progress=progress, cancellation=token)
        self.assertEqual(result.sync_actions, 0)
        self.assertTrue(observed)
        self.assertEqual(set(observed), {("committing", False, False)})
        self.assertEqual(token.state, "committing", "caller owns the full operation's token")

    def test_an_unreadable_file_keeps_the_previous_handoff_id(self) -> None:
        from codexsync.handoff import HandoffError

        desktop, desktop_codex = self.machine("desktop")
        self.write(desktop_codex / "skills" / "tool.md", "one")
        first = run_handoff(desktop)
        self.write(desktop_codex / "skills" / "tool.md", "two")
        real = Fingerprinter.files

        def files(self_, cfg, *, strict=False):
            if strict:
                raise HandoffError("could not read skills/tool.md")
            return real(self_, cfg)

        with mock.patch.object(Fingerprinter, "files", files), self.assertLogs("codexsync.app", level="ERROR"):
            second = run_handoff(desktop)
        self.assertFalse(second.handed_off)
        self.assertEqual(second.record.handoff_id, first.record.handoff_id, "CS-464: no id without a full fingerprint")

        # The next run writes nothing to the cloud, but "two" is there and was
        # never announced: it hands it off now, once.
        third = run_handoff(desktop)
        self.assertTrue(third.handed_off, "the handoff owed by the failed run is made")
        self.assertNotEqual(third.record.handoff_id, first.record.handoff_id)
        fourth = run_handoff(desktop)
        self.assertFalse(fourth.handed_off, "and only once")
        self.assertEqual(fourth.record.handoff_id, third.record.handoff_id)

    def test_one_machine_hands_off_and_the_next_loads_it(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, laptop_codex = self.machine("laptop")
        for root in (desktop_codex, laptop_codex):
            self.write(root / ".codex-global-state.json", '{"local-projects":{}}')
        self.write(desktop_codex / "skills" / "tool.md", "from the desktop")
        self.session(desktop_codex, "11111111-1111-1111-1111-111111111111")

        sent = run_handoff(desktop)
        self.assertTrue(sent.handed_off)
        self.assertEqual(sent.taken, ())
        self.assertTrue((self.cloud / "skills" / "tool.md").is_file())
        mirrored = list((self.cloud / "sessions").rglob("rollout-*"))
        self.assertEqual(len(mirrored), 1, "the chat goes to the cloud copy")

        loaded = run_handoff(laptop)
        self.assertEqual(loaded.taken, ("desktop",))
        self.assertEqual((laptop_codex / "skills" / "tool.md").read_text(encoding="utf-8"), "from the desktop")
        self.assertTrue(loaded.handed_off, "the laptop published its metadata for the first time")
        self.assertTrue(loaded.record.publications)
        board = read_board(self.handoff_root)
        self.assertEqual(board.records["laptop"].accepted, {"desktop": sent.record.handoff_id})
        self.assertEqual(board.pending("laptop"), [])
        self.assertEqual([item.machine for item in board.pending("desktop")], ["laptop"])
        self.assertFalse(run_handoff(laptop).handed_off, "unchanged metadata does not make another handoff")

    def test_each_half_says_how_many_files_it_has_written(self) -> None:
        # CS-339: "Syncing settings 1 of 1", not a bare phase name, while it writes.
        desktop, desktop_codex = self.machine("desktop")
        self.write(desktop_codex / "skills" / "tool.md", "from the desktop")
        self.session(desktop_codex, "11111111-1111-1111-1111-111111111111")
        reports: list[tuple[str, int, int]] = []
        run_handoff(desktop, progress=lambda phase, done, total: reports.append((phase, done, total)))
        for phase in ("sync_settings", "sync_chats"):
            with self.subTest(phase=phase):
                counted = [(done, total) for name, done, total in reports if name == phase and total]
                self.assertTrue(counted, f"{phase} reported no count: {reports}")
                self.assertEqual(counted[-1][0], counted[-1][1], "the last report is the whole set")

    def test_a_later_step_that_fails_does_not_cost_the_handoff(self) -> None:
        # A peer's names file arriving mid-run once made the names step refuse
        # its own plan after settings and chats were in the cloud, so no record
        # was written and nobody was told of the work that had been delivered.
        desktop, desktop_codex = self.machine("desktop")
        self.session(desktop_codex, "11111111-1111-1111-1111-111111111111")
        failing = mock.patch(
            "codexsync.app.sync_chat_names", side_effect=ConfigError("chat names changed since then"),
        )
        with failing, self.assertLogs("codexsync", level="ERROR"):
            sent = run_handoff(desktop)
        self.assertTrue(sent.handed_off)
        self.assertEqual(sent.steps_not_done, ("projects", "chat_names"))
        self.assertEqual(sent.chat_names_set, 0)
        board = read_board(self.handoff_root)
        self.assertEqual(board.records["desktop"].handoff_id, sent.record.handoff_id, "the record is written")
        self.assertEqual(
            board.pending("laptop")[0].machine, "desktop", "the other machine learns of the handoff"
        )

    def test_project_list_failure_is_reported_even_when_chat_files_were_transferred(self) -> None:
        from codexsync.thread_catalogue import RefreshStatus

        desktop, _ = self.machine("desktop")
        with mock.patch("codexsync.app.sync_projects", side_effect=app_module.ProjectsNotCarried("unavailable")):
            result = run_handoff(desktop)
        self.assertIn("projects", result.steps_not_done)
        self.assertIs(result.catalogue_status, RefreshStatus.NO_CATALOGUE)

    def test_a_full_preview_sees_files_and_chats_and_writes_nothing(self) -> None:
        # `sync --dry-run` at `[sync] scope = "full"` (D-028).
        desktop, desktop_codex = self.machine("desktop")
        self.write(desktop_codex / "skills" / "tool.md", "from the desktop")
        self.session(desktop_codex, "11111111-1111-1111-1111-111111111111")
        preview = app_module.preview_full_sync(desktop)
        summary = app_module.summarize_full_sync(preview)
        self.assertEqual(summary.source_coverage.local_only, 1)
        self.assertEqual(summary.source_coverage.observed_at_utc, preview.chats.created_at_utc)
        self.assertEqual(preview.machine, "desktop")
        self.assertEqual(preview.files.plan.action_count, 1, "the skill file")
        self.assertEqual(
            sum(1 for item in preview.chats.items if app_module.transfer_direction(item) == "mirror"), 1,
        )
        # As `sync --dry-run` always has, codexSync's own empty folders and
        # manifest may be prepared; no file and no chat is copied.
        copied = [path for path in self.cloud.rglob("*") if path.is_file()]
        self.assertEqual(copied, [], "nothing copied into the cloud folder")

    def test_preview_distinguishes_last_publication_from_a_working_source(self) -> None:
        desktop, _ = self.machine("desktop")
        record_handoff(self.handoff_root, "laptop", files={}, taken=(), now=lambda: "2026-12-01T10:00:00Z")
        mark_working(self.handoff_root, "laptop", now=lambda: "2026-12-16T10:00:00Z")
        summary = app_module.summarize_full_sync(app_module.preview_full_sync(desktop))
        snapshot, = summary.source_snapshots
        self.assertEqual(snapshot.handed_off_at_utc, "2026-12-01T10:00:00Z")
        self.assertTrue(snapshot.working)
        self.assertEqual((snapshot.missing, snapshot.differing), (0, 0))

    def test_unreadable_handoff_board_stops_before_writing(self) -> None:
        desktop, codex = self.machine("desktop")
        self.write(codex / "skills" / "tool.md", "local")
        with mock.patch("codexsync.app.read_board", return_value=app_module.Board({}, {"laptop.json": "locked"})):
            with self.assertRaises(FailSafeError):
                run_handoff(desktop)
        self.assertFalse(any(path.is_file() for path in self.cloud.rglob("*")))
        self.assertEqual(read_board(self.handoff_root).records, {}, "no handoff is recorded")

    def test_a_preview_while_codex_runs_is_a_picture_and_writes_nothing(self) -> None:
        # CS-411: `plan` and the window's Dry run, which run while Codex is
        # open; `sync --dry-run` still wants it closed.
        desktop, desktop_codex = self.machine("desktop")
        self.write(desktop_codex / "skills" / "tool.md", "from the desktop")
        self.session(desktop_codex, "11111111-1111-1111-1111-111111111111")
        self.gate.state = ProcessState.RUNNING
        with self.assertRaises(SafetyPreconditionError):
            app_module.preview_full_sync(desktop)
        preview = app_module.preview_full_sync(desktop, enforce_safety=False)
        self.assertTrue(preview.volatile)
        summary = app_module.summarize_full_sync(preview)
        self.assertEqual((summary.files, summary.chats_to_cloud, summary.chats_to_codex), (1, 1, 0))
        self.assertEqual((summary.machine, summary.chats_to_decide), ("desktop", 0))
        self.assertTrue(summary.volatile)
        self.assertEqual([path for path in self.cloud.rglob("*") if path.is_file()], [], "nothing copied")
        self.assertEqual(read_board(self.handoff_root).records, {}, "no handoff is recorded")

    def test_plan_prints_the_whole_sync_while_codex_runs(self) -> None:
        from codexsync.cli import main
        import contextlib
        import io

        desktop, desktop_codex = self.machine("desktop")
        self.session(desktop_codex, "11111111-1111-1111-1111-111111111111")
        self.gate.state = ProcessState.RUNNING
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("codexsync.cli.configure_logging"), \
                mock.patch("codexsync.cli._emit_verbose_process_snapshot"):
            code = main(["-c", str(desktop), "plan"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Full sync plan on desktop", text)
        self.assertIn("Codex is running", text)
        self.assertIn("chats: 1 to the cloud copy, 0 into .codex", text)

    def test_each_later_step_builds_its_plan_once(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        self.session(desktop_codex, "11111111-1111-1111-1111-111111111111")
        calls = {}
        patches = []
        for name in ("sync_projects", "sync_chat_names", "refresh_thread_catalogue"):
            real = getattr(app_module, name)
            spy = mock.patch(f"codexsync.app.{name}", side_effect=real)
            calls[name] = spy.start()
            patches.append(spy)
        try:
            sent = run_handoff(desktop)
        finally:
            for spy in patches:
                spy.stop()
        # This fixture has no global state, so projects were not carried.
        self.assertEqual(sent.steps_not_done, ("projects",))
        for name, spy in calls.items():
            self.assertEqual(spy.call_count, 1, name)
            if name == "refresh_thread_catalogue":
                # Only read: a sync never asks Codex to rebuild its chat list (D-032).
                self.assertEqual(spy.call_args.kwargs, {}, name)
            else:
                self.assertIs(spy.call_args.kwargs["planned_here"], True, name)

    def test_a_chat_started_on_the_other_machine_is_carried_by_default(self) -> None:
        # D-020 amendment (2026-10-03): carrying new chats is the job, so a
        # config without a `new_chats` line writes them into `.codex`.
        desktop, desktop_codex = self.machine("desktop")
        laptop, _ = self.machine("laptop")
        self.session(desktop_codex, "22222222-2222-2222-2222-222222222222")
        run_handoff(desktop)
        loaded = run_handoff(laptop)
        self.assertEqual(loaded.new_chats_written, 1)
        self.assertEqual(loaded.chats_not_loaded, 0)

    def test_a_chat_that_cannot_be_placed_in_codex_is_counted_not_called_loaded(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, _ = self.machine("laptop")
        laptop.write_text(
            laptop.read_text(encoding="utf-8").replace("[semantic]\n", '[semantic]\nnew_chats = "keep_in_cloud"\n', 1),
            encoding="utf-8",
        )
        self.session(desktop_codex, "22222222-2222-2222-2222-222222222222")
        run_handoff(desktop)
        loaded = run_handoff(laptop)
        # Kept in the cloud by choice: the chat stays in the mirror, and says so.
        self.assertEqual(loaded.chats_not_loaded, 1)
        self.assertEqual(loaded.new_chats_kept_in_cloud, 1)

    def test_a_chat_continued_on_the_other_machine_is_loaded_in_place(self) -> None:
        # CS-330a: both machines hold the chat, the laptop's catalogue names its
        # file, and the continuation made on the desktop replaces that file.
        session_id = "33333333-3333-3333-3333-333333333333"
        desktop, desktop_codex = self.machine("desktop")
        laptop, laptop_codex = self.machine("laptop")
        self.session(desktop_codex, session_id, records=1)
        here = self.session(laptop_codex, session_id, records=1)
        connection = sqlite3.connect(laptop_codex / "state_5.sqlite")
        try:
            connection.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, archived INTEGER)")
            connection.execute("INSERT INTO threads VALUES (?, ?, 0)", (session_id, str(here)))
            connection.commit()
        finally:
            connection.close()
        run_handoff(desktop)
        run_handoff(laptop)

        continued = self.session(desktop_codex, session_id, records=3)
        run_handoff(desktop)
        loaded = run_handoff(laptop)
        self.assertEqual(loaded.chats_not_loaded, 0)
        self.assertEqual(loaded.session_actions, 1)
        self.assertEqual(here.read_bytes(), continued.read_bytes())
        self.assertEqual(
            [path.name for path in here.parent.iterdir()], [here.name], "one file for one chat"
        )

    def test_the_other_machine_is_known_without_any_path_rule(self) -> None:
        # CS-345: the laptop's config had no [[path_mappings]], so the Sessions
        # page opened by hand had no other machine to offer.
        from codexsync.app import known_machines

        desktop, _ = self.machine("desktop")
        laptop, _ = self.machine("laptop")
        self.assertEqual(known_machines(laptop).usual_source, None, "nobody has handed off yet")
        run_handoff(desktop)
        known = known_machines(laptop)
        self.assertIn("desktop", known.names)
        self.assertIn("laptop", known.names)
        self.assertEqual(known.usual_source, "desktop", "the pair the full sync uses")

    def test_a_chat_archived_on_one_machine_is_archived_on_the_other(self) -> None:
        # D-023: the laptop run of 2026-10-02 stopped for good on chats the
        # desktop had archived, with nothing to decide anywhere.
        session_id = "55555555-5555-5555-5555-555555555555"
        desktop, desktop_codex = self.machine("desktop")
        laptop, laptop_codex = self.machine("laptop")
        there = self.session(desktop_codex, session_id, records=1)
        here = self.session(laptop_codex, session_id, records=1)
        connection = sqlite3.connect(laptop_codex / "state_5.sqlite")
        try:
            connection.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, archived INTEGER)")
            connection.execute("INSERT INTO threads VALUES (?, ?, 0)", (session_id, str(here)))
            connection.commit()
        finally:
            connection.close()
        run_handoff(desktop)
        run_handoff(laptop)

        archived = desktop_codex / "archived_sessions" / there.name
        archived.parent.mkdir(parents=True)
        there.replace(archived)
        run_handoff(desktop)
        mirrored = sorted(path.relative_to(self.cloud).as_posix() for path in self.cloud.rglob("rollout-*"))
        self.assertEqual(len(mirrored), 1, mirrored)
        self.assertTrue(mirrored[0].startswith("archived_sessions/"), "the mirror follows the desktop")

        loaded = run_handoff(laptop)
        self.assertEqual(loaded.chats_not_loaded, 0)
        self.assertTrue((laptop_codex / "archived_sessions" / here.name).is_file())
        self.assertFalse(here.exists(), "one file for one chat")

    def test_a_diverged_chat_stops_the_sync_naming_the_pair_and_the_kind(self) -> None:
        # CS-342: the window needs to know which pair and what kind of decision.
        from codexsync.exceptions import ChatDecisionsNeeded

        session_id = "44444444-4444-4444-4444-444444444444"
        desktop, desktop_codex = self.machine("desktop")
        laptop, laptop_codex = self.machine("laptop")
        self.session(desktop_codex, session_id, records=1)
        run_handoff(desktop)
        # The laptop holds a different history of the same chat.
        path = self.session(laptop_codex, session_id, records=0)
        path.write_bytes(path.read_bytes() + b'{"type": "event", "n": "laptop"}\n')
        with self.assertRaises(ChatDecisionsNeeded) as caught:
            run_handoff(laptop)
        self.assertEqual((caught.exception.source, caught.exception.target), ("desktop", "laptop"))
        self.assertEqual(caught.exception.divergences, 1)
        self.assertIsInstance(caught.exception, ConflictError, "still exit 2 on the command line")

    def test_an_undelivered_handoff_is_waited_for_then_refused_with_nothing_written(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, laptop_codex = self.machine("laptop", delivery_wait_minutes=1)
        self.write(desktop_codex / "skills" / "tool.md", "from the desktop")
        run_handoff(desktop)
        # The cloud client has not brought the file here yet.
        (self.cloud / "skills" / "tool.md").unlink()
        clock = _Clock()
        seen: list = []
        with self.assertRaises(HandoffNotDelivered) as caught:
            run_handoff(laptop, monotonic=clock.monotonic, sleep=clock.sleep, on_wait=seen.append)
        self.assertEqual(caught.exception.deliveries[0].missing, 1)
        self.assertGreaterEqual(clock.now, 60.0)
        self.assertTrue(seen, "the wait is reported while it lasts")
        self.assertFalse((laptop_codex / "skills").exists(), "nothing was loaded")
        self.assertNotIn("laptop", read_board(self.handoff_root).records)

    def test_a_handoff_that_arrives_while_waiting_is_loaded(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, laptop_codex = self.machine("laptop")
        self.write(desktop_codex / "skills" / "tool.md", "from the desktop")
        run_handoff(desktop)
        moved = self.cloud / "skills" / "tool.md"
        held = moved.read_bytes()
        moved.unlink()
        clock = _Clock()

        def arrive(seconds: float) -> None:
            clock.sleep(seconds)
            moved.write_bytes(held)

        result = run_handoff(laptop, monotonic=clock.monotonic, sleep=arrive)
        self.assertEqual(result.taken, ("desktop",))
        self.assertGreater(result.waited_seconds, 0)
        self.assertTrue((laptop_codex / "skills" / "tool.md").is_file())

    def test_accept_undelivered_loads_anyway_when_asked(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, _ = self.machine("laptop")
        self.write(desktop_codex / "skills" / "tool.md", "one")
        run_handoff(desktop)
        (self.cloud / "skills" / "tool.md").write_text("changed by someone else", encoding="utf-8")
        result = run_handoff(laptop, wait_seconds=0, accept_undelivered=True)
        self.assertEqual(result.taken, ("desktop",))

    def test_a_conflict_stops_the_handoff_before_any_write(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, laptop_codex = self.machine("laptop", conflict_policy="manual_abort")
        self.write(desktop_codex / "skills" / "tool.md", "base")
        run_handoff(desktop)
        run_handoff(laptop)
        # Both machines changed the same file since they last agreed.
        self.write(desktop_codex / "skills" / "tool.md", "desktop edit")
        self.write(laptop_codex / "skills" / "tool.md", "laptop edit")
        run_handoff(desktop)
        before = read_board(self.handoff_root).records["laptop"]
        with self.assertRaises(ConflictError):
            run_handoff(laptop)
        self.assertEqual((laptop_codex / "skills" / "tool.md").read_text(encoding="utf-8"), "laptop edit")
        self.assertEqual(read_board(self.handoff_root).records["laptop"], before, "no handoff was recorded")

    def test_codex_open_refuses_before_waiting_or_writing(self) -> None:
        laptop, _ = self.machine("laptop")
        self.gate.state = ProcessState.RUNNING
        with self.assertRaises(SafetyPreconditionError):
            run_handoff(laptop)
        self.assertFalse(self.handoff_root.exists())

    def test_without_a_handoff_folder_it_sits_beside_the_manifest(self) -> None:
        # CS-335: the shared folder is already chosen; a second one is never asked for.
        config, _ = self.machine("laptop")
        text = config.read_text(encoding="utf-8").replace(f'root_dir = "{self.handoff_root.as_posix()}"', 'root_dir = ""')
        config.write_text(text, encoding="utf-8")
        self.assertEqual(handoff_status(config).root, self.workspace / "handoff")
        run_handoff(config)
        self.assertTrue((self.workspace / "handoff" / "laptop.json").is_file())

    def test_without_a_handoff_folder_or_a_manifest_there_is_no_handoff(self) -> None:
        config, _ = self.machine("laptop")
        text = config.read_text(encoding="utf-8").replace(f'root_dir = "{self.handoff_root.as_posix()}"', 'root_dir = ""')
        manifest = (self.workspace / "manifest.json").as_posix()
        text = text.replace(f'manifest_file = "{manifest}"', "")
        config.write_text(text, encoding="utf-8")
        with self.assertRaises(ConfigError):
            handoff_status(config)

    def test_status_reports_what_is_pending_and_how_much_arrived(self) -> None:
        desktop, desktop_codex = self.machine("desktop")
        laptop, _ = self.machine("laptop")
        self.write(desktop_codex / "skills" / "tool.md", "x")
        run_handoff(desktop)
        mark_working(self.handoff_root, "desktop")
        status = handoff_status(laptop, check_delivery=True)
        self.assertEqual(status.pending, ("desktop",))
        self.assertEqual(status.working_elsewhere, ("desktop",))
        self.assertTrue(status.deliveries[0].delivered)


class ContinuedOnBothMachinesTests(_Workspace):
    """CS-417: one chat continued on both machines offline, end to end.

    Each half was covered on its own -- the stop on a divergence, a bundle on a
    decision, an in-place write of a fast-forward -- but no test crossed from a
    decided divergence to the write over the file Codex's catalogue names.
    The other machine's branch wins in both variants, so that write is the one
    being proven.
    """

    SESSION = "66666666-6666-6666-6666-666666666666"

    @staticmethod
    def history(root: Path, session_id: str, *events: tuple[str, str]) -> Path:
        path = root / "sessions" / "2026" / "10" / "01" / f"rollout-{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "session_meta", "payload": {"id": session_id, "cwd": "C:/work"}}]
        rows += [{"type": "event", "timestamp": stamp, "text": text} for stamp, text in events]
        path.write_bytes(b"".join(json.dumps(row, sort_keys=True).encode() + b"\n" for row in rows))
        return path

    def two_machines_that_continued_one_chat(self, *, conflict_policy: str | None = None):
        base = ("2026-10-01T10:00:00.000Z", "common")
        desktop, desktop_codex = self.machine("desktop", conflict_policy=conflict_policy)
        laptop, laptop_codex = self.machine("laptop", conflict_policy=conflict_policy)
        self.history(desktop_codex, self.SESSION, base)
        here = self.history(laptop_codex, self.SESSION, base)
        connection = sqlite3.connect(laptop_codex / "state_5.sqlite")
        try:
            connection.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, archived INTEGER)")
            connection.execute("INSERT INTO threads VALUES (?, ?, 0)", (self.SESSION, str(here)))
            connection.commit()
        finally:
            connection.close()
        run_handoff(desktop)
        run_handoff(laptop)

        # Offline on both: each adds its own turn to the common history. The
        # desktop's is the later one, so `newer` keeps it too.
        there = self.history(desktop_codex, self.SESSION, base, ("2026-10-03T10:00:00.000Z", "desktop"))
        self.history(laptop_codex, self.SESSION, base, ("2026-10-02T10:00:00.000Z", "laptop"))
        self.winner = there.read_bytes()
        self.loser = here.read_bytes()
        run_handoff(desktop)
        return desktop, laptop, laptop_codex, here

    def mirrored(self) -> bytes:
        from codexsync.jsonl_codec import open_jsonl

        (path,) = [path for path in self.cloud.rglob("rollout-*") if path.is_file()]
        with open_jsonl(path) as handle:
            return handle.read()

    def assert_resolved_and_kept(self, laptop_codex: Path, here: Path, conflict_id: str) -> Path:
        from codexsync.sqlite_audit import read_thread_placements

        # (1) The winning branch is in .codex byte for byte, at the path the
        # catalogue names, and it is the only file of the chat.
        self.assertEqual(here.read_bytes(), self.winner)
        placements = read_thread_placements(laptop_codex)
        self.assertEqual(placements.by_session[self.SESSION], here.relative_to(laptop_codex).as_posix())
        chat_files = [path for path in laptop_codex.rglob(f"rollout-{self.SESSION}*") if path.is_file()]
        self.assertEqual(chat_files, [here], "one file for one chat")
        # (2) Both branches are kept whole in the bundle the decision names.
        bundle = self.workspace / "semantic" / "conflicts" / conflict_id
        self.assertTrue((bundle / "COMMITTED").is_file())
        kept = sorted((bundle / name).read_bytes() for name in ("left.jsonl", "right.jsonl"))
        self.assertEqual(kept, sorted((self.winner, self.loser)))
        # (3) The mirror holds the winner.
        self.assertEqual(self.mirrored(), self.winner)
        return bundle

    def assert_quiet_afterwards(self, desktop: Path, laptop: Path, here: Path, bundle: Path) -> None:
        # The bundle does not depend on a backup: every snapshot expiring
        # takes nothing of it.
        shutil.rmtree(self.workspace / "backups", ignore_errors=True)
        before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in bundle.iterdir()}
        # (4) Nothing left to decide or write, on either machine.
        for config in (desktop, laptop, desktop, laptop):
            result = run_handoff(config)
            self.assertEqual(result.session_actions, 0, config.parent.name)
            self.assertEqual(result.chats_not_loaded, 0, config.parent.name)
        self.assertEqual(here.read_bytes(), self.winner)
        self.assertEqual(self.mirrored(), self.winner)
        after = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in bundle.iterdir()}
        self.assertEqual(after, before, "the bundle is never rewritten")
        self.assertEqual(len(list(bundle.parent.iterdir())), 1, "one bundle for one conflict")

    def test_a_person_keeps_the_other_machines_branch(self) -> None:
        from codexsync.app import record_branch_resolution, scan_session_transfer, session_pair_name
        from codexsync.exceptions import ChatDecisionsNeeded
        from codexsync.semantic_transfer import save_transfer_plan

        desktop, laptop, laptop_codex, here = self.two_machines_that_continued_one_chat(
            conflict_policy="manual_abort",
        )
        with self.assertRaises(ChatDecisionsNeeded):
            run_handoff(laptop)
        self.assertEqual(here.read_bytes(), self.loser, "nothing written before the decision")

        # What the Sessions page does: scan the pair, record the choice where
        # the full sync looks for it.
        plan = scan_session_transfer(laptop, source_machine="desktop", target_machine="laptop")
        plans = self.workspace / "plans"
        plan_path = save_transfer_plan(plan, plans / "decide.json")
        (item,) = [item for item in plan.items if item.conflict_id]
        record_branch_resolution(
            plan_path, conflict_id=item.conflict_id, choice="KEEP_REMOTE",
            output_path=plans / f"sessions-resolutions-{session_pair_name('desktop', 'laptop')}.json",
        )

        loaded = run_handoff(laptop)
        self.assertEqual(loaded.session_actions, 1)
        bundle = self.assert_resolved_and_kept(laptop_codex, here, item.conflict_id)
        self.assert_quiet_afterwards(desktop, laptop, here, bundle)

    def test_the_newer_rule_keeps_the_other_machines_branch(self) -> None:
        from codexsync.semantic_transfer import load_transfer_plan

        desktop, laptop, laptop_codex, here = self.two_machines_that_continued_one_chat()
        loaded = run_handoff(laptop)
        self.assertEqual(loaded.chats_decided_by_rule, 1)
        self.assertEqual(loaded.session_actions, 1)
        plan = load_transfer_plan(self.workspace / "plans" / "handoff-sessions-plan-desktop-laptop.json")
        (item,) = [item for item in plan.items if item.conflict_id]
        bundle = self.assert_resolved_and_kept(laptop_codex, here, item.conflict_id)
        self.assert_quiet_afterwards(desktop, laptop, here, bundle)


class WatchTests(_Workspace):
    @unittest.skipUnless(os.name == "posix", "POSIX private staging")
    def test_watcher_warns_once_before_polling_or_creating_sync_files(self) -> None:
        config, local = self.machine("laptop")
        states = iter([
            ProcessState.STOPPED,  # Startup has no files to stage.
            ProcessState.RUNNING, ProcessState.STOPPED,
            ProcessState.RUNNING, ProcessState.STOPPED,
        ])
        observation = 0
        notices = []
        first = self.cloud / "skills/first.md"
        second = self.cloud / "skills/second.md"
        runtime = [
            self.workspace / name for name in ("plans", "manifest.json", "backups", ".tmp")
        ]

        def probe():
            nonlocal observation
            observation += 1
            state = next(states)
            self.gate.state = state
            if observation == 3:
                self.write(local / "skills/first.md", "first")
            elif observation == 5:
                self.write(local / "skills/second.md", "second")
            return state

        def notify(key, **_values):
            if key == "notify.private_staging_unconfigured":
                notices.append((observation, [path.exists() for path in runtime]))

        with self.assertLogs("codexsync.app", level="WARNING") as logs:
            watch_handoff(config, probe=probe, notifier=notify, sleep=lambda _delay: None,
                          should_stop=lambda: observation >= 5)
        self.assertEqual(notices, [(0, [False] * len(runtime))])
        self.assertEqual(sum("paths.private_staging_dirs" in row for row in logs.output), 1)
        self.assertEqual(first.read_text(encoding="utf-8"), "first")
        self.assertEqual(second.read_text(encoding="utf-8"), "second")

    @unittest.skipUnless(os.name == "posix", "POSIX private staging")
    def test_watcher_warning_is_logged_when_desktop_notifications_are_off(self) -> None:
        config, _ = self.machine("laptop", notify=False)
        with (
            self.assertLogs("codexsync.app", level="WARNING") as logs,
            mock.patch("codexsync.notifications.notify") as desktop_notice,
        ):
            watch_handoff(config, probe=lambda: ProcessState.UNKNOWN, should_stop=lambda: True)
        desktop_notice.assert_not_called()
        self.assertEqual(sum("paths.private_staging_dirs" in row for row in logs.output), 1)

    def _watch(self, states: list[ProcessState], outcome=None):
        config, _ = self.machine("laptop")
        calls: list[str] = []
        notes: list[tuple[str, dict]] = []
        sequence = iter(states)
        remaining = [len(states) - 1]

        def act(path):
            calls.append("handoff")
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome or HandoffResult("laptop", (), 0, 0, True, HandoffRecord("laptop", STATE_HANDED_OFF, "t"))

        def stop() -> bool:
            remaining[0] -= 1
            return remaining[0] < 0

        watch_handoff(
            config, probe=lambda: next(sequence), handoff=act,
            notifier=lambda key, **values: notes.append((key, values)),
            sleep=lambda seconds: None, should_stop=stop,
        )
        return calls, notes

    def test_a_start_with_codex_closed_loads(self) -> None:
        calls, _ = self._watch([ProcessState.STOPPED])
        self.assertEqual(calls, ["handoff"])

    def test_watcher_does_not_claim_chats_are_loaded_when_catalogue_misses_them(self) -> None:
        result = HandoffResult(
            "laptop", ("desktop",), 0, 1, False,
            HandoffRecord("laptop", STATE_HANDED_OFF, "t"),
            chats_codex_does_not_list=1,
        )
        _, notes = self._watch([ProcessState.STOPPED], outcome=result)
        self.assertEqual(notes[-1][0], "notify.loaded_attention")

    def test_watcher_requires_attention_when_catalogue_was_not_checked(self) -> None:
        result = HandoffResult(
            "laptop", ("desktop",), 0, 1, False,
            HandoffRecord("laptop", STATE_HANDED_OFF, "t"),
        )
        _, notes = self._watch([ProcessState.STOPPED], outcome=result)
        self.assertEqual(notes[-1][0], "notify.loaded_attention")

    def test_closing_codex_hands_off_and_says_so(self) -> None:
        calls, notes = self._watch([ProcessState.RUNNING, ProcessState.RUNNING, ProcessState.STOPPED])
        self.assertEqual(calls, ["handoff"])
        self.assertEqual(notes[-1][0], "notify.handed_off")
        self.assertEqual(read_board(self.handoff_root).records["laptop"].state, STATE_WORKING)

    def test_an_undetermined_state_is_neither_a_start_nor_a_close(self) -> None:
        calls, _ = self._watch([ProcessState.RUNNING, ProcessState.UNKNOWN, ProcessState.UNKNOWN])
        self.assertEqual(calls, [])
        calls, notes = self._watch([ProcessState.UNKNOWN, ProcessState.STOPPED])
        # Not a close (nothing says "handed off"), but the start's load, late (CS-449).
        self.assertEqual(calls, ["handoff"])
        self.assertNotIn("notify.handed_off", [key for key, _ in notes])

    def test_a_sample_that_fails_does_not_end_the_watcher(self) -> None:
        config, _ = self.machine("laptop")
        samples = iter([ProcessState.RUNNING, OSError("config.toml is locked"), ProcessState.STOPPED])
        calls: list[str] = []
        remaining = [2]

        def probe():
            value = next(samples)
            if isinstance(value, BaseException):
                raise value
            return value

        def stop() -> bool:
            remaining[0] -= 1
            return remaining[0] < 0

        with self.assertLogs("codexsync.app", level="WARNING"):
            watch_handoff(
                config, probe=probe,
                handoff=lambda path: calls.append("handoff") or HandoffResult(
                    "laptop", (), 0, 0, True, HandoffRecord("laptop", STATE_HANDED_OFF, "t"),
                ),
                notifier=lambda key, **values: None, sleep=lambda seconds: None, should_stop=stop,
            )
        self.assertEqual(calls, ["handoff"], "the close after the failed sample still hands off")

    def test_an_undelivered_load_is_retried_while_codex_stays_closed(self) -> None:
        from codexsync.handoff import Delivery
        from codexsync.preflight import SessionVisibility
        from codexsync.sqlite_audit import PlacementStatus

        config, _ = self.machine("laptop")
        outcomes = [HandoffNotDelivered([Delivery("desktop", "d1", 3, 1, 0)])] * 2 + [
            HandoffResult("laptop", ("desktop",), 0, 0, False, HandoffRecord("laptop", STATE_HANDED_OFF, "t"),
                          visibility=SessionVisibility(PlacementStatus.AVAILABLE)),
        ]
        calls: list[int] = []
        notes: list[str] = []
        polls = [0]

        def act(path):
            calls.append(polls[0])
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        def stop() -> bool:
            polls[0] += 1
            return polls[0] > 10

        with self.assertLogs("codexsync.app", level="INFO"):
            watch_handoff(
                config, probe=lambda: ProcessState.STOPPED, handoff=act,
                notifier=lambda key, **values: notes.append(key),
                sleep=lambda seconds: None, should_stop=stop,
            )
        # At start, then after 1 poll, then after 2 more: the pause grows.
        self.assertEqual(calls, [0, 1, 3])
        self.assertEqual(notes, ["notify.not_delivered", "notify.loaded"], "a failed retry says nothing new")

    def test_starting_codex_warns_about_work_not_handed_off_elsewhere(self) -> None:
        write_record(self.handoff_root, HandoffRecord("desktop", STATE_WORKING, "2026-09-27T08:00:00Z", "d1"))
        _, notes = self._watch([ProcessState.RUNNING])
        keys = [key for key, _ in notes]
        self.assertIn("notify.working_elsewhere", keys)
        self.assertEqual(dict(notes)["notify.working_elsewhere"]["machine"], "desktop")

    def test_starting_codex_warns_about_a_handoff_not_loaded_here(self) -> None:
        write_record(self.handoff_root, HandoffRecord(
            "desktop", STATE_HANDED_OFF, "t", "d1", 1, "2026-09-27T08:00:00Z",
        ))
        _, notes = self._watch([ProcessState.RUNNING])
        self.assertEqual([key for key, _ in notes], ["notify.not_taken"])

    def test_every_refusal_is_reported_and_the_watcher_goes_on(self) -> None:
        from codexsync.handoff import Delivery

        for error, key in (
            (ConflictError("x"), "notify.conflict"),
            (HandoffNotDelivered([Delivery("desktop", "d1", 3, 1, 0)]), "notify.not_delivered"),
            (RuntimeError("boom"), "notify.failed"),
        ):
            with self.subTest(key=key):
                self.tearDown_machine()
                with self.assertLogs("codexsync.app", level="INFO"):
                    calls, notes = self._watch(
                        [ProcessState.STOPPED, ProcessState.RUNNING, ProcessState.STOPPED], outcome=error,
                    )
                self.assertEqual(calls, ["handoff", "handoff"])
                self.assertEqual([k for k, _ in notes].count(key), 2)

    def tearDown_machine(self) -> None:
        shutil.rmtree(self.root / "laptop", ignore_errors=True)
        shutil.rmtree(self.handoff_root, ignore_errors=True)


class NotificationTests(unittest.TestCase):
    def test_windows_shows_a_toast_without_a_window_and_passes_text_out_of_band(self) -> None:
        seen: dict = {}

        def run(argv, **kwargs):
            seen["argv"], seen["kwargs"] = argv, kwargs
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True):
            self.assertTrue(notify("T", "Body with 'quotes' & <tags>", run=run, platform="win32"))
        self.assertEqual(seen["argv"][0], "powershell.exe")
        self.assertNotIn("quotes", " ".join(seen["argv"]), "text never goes on the command line")
        self.assertEqual(seen["kwargs"]["env"]["CODEXSYNC_NOTIFY_BODY"], "Body with 'quotes' & <tags>")
        self.assertEqual(seen["kwargs"]["creationflags"], 0x08000000)

    def test_macos_and_linux(self) -> None:
        argvs: list = []

        def run(argv, **kwargs):
            argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0)

        notify("T", "B", run=run, platform="darwin")
        notify("T", "B", run=run, platform="linux")
        self.assertEqual(argvs[0][0], "osascript")
        self.assertEqual(argvs[0][-2:], ["T", "B"])
        self.assertEqual(argvs[1][0], "notify-send")

    def test_a_failing_notification_never_raises(self) -> None:
        def run(argv, **kwargs):
            raise FileNotFoundError("no powershell")

        with self.assertLogs("codexsync.notifications", level="WARNING"):
            self.assertFalse(notify("T", "B", run=run, platform="win32"))

    def test_switched_off_shows_nothing(self) -> None:
        run = mock.Mock()
        with self.assertLogs("codexsync.notifications", level="INFO"):
            self.assertFalse(Notifier(enabled=False, run=run)("notify.conflict"))
        run.assert_not_called()

    def test_every_key_has_a_sentence_in_every_language(self) -> None:
        for language in ("en", "ru", "zh"):
            for key in NOTIFY_KEYS:
                with self.subTest(language=language, key=key):
                    text = message(key, language=language, machine="m", since="s", arrived=1, total=2,
                                   reason="r", count=3)
                    self.assertNotEqual(text, key)
                    self.assertNotIn("{", text)

    def test_russian_is_russian(self) -> None:
        self.assertIn("Файлы", message("notify.loaded", language="ru", machine="desktop"))
        self.assertIn("desktop", message("notify.loaded", language="ru", machine="desktop"))


class HandoffConfigTests(_Workspace):
    def test_switching_on_without_a_folder_is_refused(self) -> None:
        config, _ = self.machine("laptop", enabled=True)
        text = config.read_text(encoding="utf-8").replace(f'root_dir = "{self.handoff_root.as_posix()}"', 'root_dir = ""')
        manifest = (self.workspace / "manifest.json").as_posix()
        text = text.replace(f'manifest_file = "{manifest}"', "")
        config.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "set state.manifest_file"):
            load_config(config)

    def test_the_watcher_replaces_the_sign_in_sync(self) -> None:
        config, _ = self.machine("laptop", enabled=True)
        config.write_text(
            config.read_text(encoding="utf-8") + "\n[scheduler]\nsync_at_login = true\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ConfigError, "sync_at_login"):
            load_config(config)

    def test_a_quoted_boolean_is_refused(self) -> None:
        config, _ = self.machine("laptop", enabled="true")
        with self.assertRaisesRegex(ConfigError, "handoff.enabled must be a boolean"):
            load_config(config)

    def test_the_folder_may_not_sit_in_the_cloud_mirror(self) -> None:
        config, _ = self.machine("laptop")
        text = config.read_text(encoding="utf-8").replace(
            f'root_dir = "{self.handoff_root.as_posix()}"', f'root_dir = "{(self.cloud / "handoff").as_posix()}"'
        )
        config.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "handoff.root_dir must not overlap paths.cloud_root_dir"):
            load_config(config)

    def test_the_wait_is_bounded(self) -> None:
        config, _ = self.machine("laptop", delivery_wait_minutes=100000)
        with self.assertRaisesRegex(ConfigError, "delivery_wait_minutes"):
            load_config(config)


class HandoffTaskTests(unittest.TestCase):
    def test_the_watcher_starts_at_sign_in_and_has_no_time_limit(self) -> None:
        from codexsync.system_scheduler import (
            HANDOFF_MODE,
            HANDOFF_SLOT,
            JobDefinition,
            ScheduledJob,
            SystemdUserScheduler,
            job_arguments,
            render_task_xml,
            task_name_for,
        )

        root = Path(__file__).resolve().anchor
        job = ScheduledJob(HANDOFF_MODE, None, True, 30, 0)
        self.assertEqual(job_arguments(HANDOFF_MODE, Path(root) / "c.toml")[-2:], ["handoff", "watch"])
        with self.assertRaises(ValueError):
            ScheduledJob(HANDOFF_MODE, 600, True)
        with self.assertRaises(ValueError):
            ScheduledJob(HANDOFF_MODE, None, False)
        definition = JobDefinition(job, (str(Path(root) / "bin" / "codexsync"),), Path(root) / "c.toml", Path(root) / "logs")
        from datetime import datetime, timezone

        xml = render_task_xml(definition, user_id="u", now=datetime(2026, 9, 27, tzinfo=timezone.utc))
        self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", xml)
        self.assertIn("LogonTrigger", xml)
        self.assertTrue(task_name_for("u", HANDOFF_SLOT).endswith("CodexSync Handoff (u)"))
        units = SystemdUserScheduler(home=Path(root) / "home", slot=HANDOFF_SLOT).render(definition)
        self.assertIn("TimeoutStartSec=infinity", units["codexsync-handoff.service"].decode())


if __name__ == "__main__":
    unittest.main()
