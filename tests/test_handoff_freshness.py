"""A delivered mirror snapshot cannot establish the source's current state (CS-590)."""
from pathlib import Path
from unittest.mock import patch

import pytest

from codexsync.handoff import (
    FileMark,
    HandoffError,
    delivery,
    mark_working,
    path_key,
    read_board,
    record_handoff,
    record_path,
)


def test_source_working_again_keeps_the_date_of_the_delivered_snapshot(tmp_path):
    sent = record_handoff(
        tmp_path, "source", files={"key": FileMark(3, "old")}, taken=(),
        now=lambda: "2026-12-01T10:00:00Z",
    )
    mark_working(tmp_path, "source", now=lambda: "2026-12-16T10:00:00Z")
    board = read_board(tmp_path)
    snapshot, = board.source_snapshots("target", [delivery(sent, sent.files)])
    assert snapshot.machine == "source"
    assert snapshot.handed_off_at_utc == "2026-12-01T10:00:00Z"
    assert snapshot.working
    assert (snapshot.missing, snapshot.differing) == (0, 0)


def test_new_publication_never_inherits_a_delivery_check_for_an_older_id(tmp_path):
    first = record_handoff(tmp_path, "source", files={"key": FileMark(3, "old")}, taken=())
    second = record_handoff(tmp_path, "source", files={"key": FileMark(3, "new")}, taken=())
    record_handoff(tmp_path, "target", files={}, taken=(second,), new_handoff=False)
    board = read_board(tmp_path)
    snapshot, = board.source_snapshots("target", [delivery(first, first.files)])
    assert snapshot.machine == "source"
    assert snapshot.missing is None and snapshot.differing is None


def test_a_machine_that_only_received_work_has_no_publication_date(tmp_path):
    record_handoff(tmp_path, "receiver", files={}, taken=(), new_handoff=False)
    snapshot, = read_board(tmp_path).source_snapshots("target")
    assert snapshot.handed_off_at_utc is None
    assert not snapshot.working
    assert snapshot.missing is None and snapshot.differing is None


def test_late_import_with_an_old_rollout_date_and_different_archive_are_both_reported(tmp_path):
    imported = path_key("sessions/2024/01/01/rollout-2024-01-01.jsonl")
    archived = path_key("archived_sessions/rollout-2025-01-01.jsonl")
    sent = record_handoff(
        tmp_path, "source", taken=(), now=lambda: "2026-12-16T10:00:00Z",
        files={imported: FileMark(2, "imported"), archived: FileMark(3, "new")},
    )
    board = read_board(tmp_path)
    snapshot, = board.source_snapshots("target", [delivery(sent, {archived: FileMark(3, "old")})])
    assert (snapshot.missing, snapshot.differing) == (1, 1)
    retried, = board.source_snapshots("target", [delivery(sent, sent.files)])
    assert (retried.missing, retried.differing) == (0, 0)
    assert read_board(tmp_path).pending("target") == [sent]


def test_inaccessible_board_does_not_replace_a_previous_publication_with_a_blank_record(tmp_path):
    previous = record_handoff(tmp_path, "source", files={"key": FileMark(3, "old")}, taken=())
    with patch.object(Path, "iterdir", side_effect=PermissionError("board locked")):
        with pytest.raises(HandoffError):
            mark_working(tmp_path, "source", sleep=lambda _: None)
    assert read_board(tmp_path).own("source") == previous


def test_unreadable_source_entry_is_reported_even_when_its_metadata_is_unavailable(tmp_path):
    record_handoff(tmp_path, "source", files={"key": FileMark(3, "old")}, taken=())
    path = record_path(tmp_path, "source")
    original = Path.stat

    def held(entry, *args, **kwargs):
        if entry == path:
            raise PermissionError("locked")
        return original(entry, *args, **kwargs)

    with patch.object(Path, "stat", held):
        board = read_board(tmp_path)
    assert path.name in board.unreadable
    assert not board.others("target")
