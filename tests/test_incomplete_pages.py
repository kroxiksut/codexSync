"""A matching catalogue path does not establish a complete chat history (CS-591)."""
from contextlib import closing
import json
import sqlite3

import pytest

from codexsync.issue_report import _chat_list
from codexsync.preflight import _check_session_visibility, session_visibility
from codexsync.semantic_transfer import SAME_PATH_LAYOUT_ID, build_transfer_plan
from codexsync.session_catalog import scan_sessions
from codexsync.sqlite_audit import PlacementStatus, ThreadPlacements


CHAT = "01a0dc5e-bb77-7a21-8e44-f5b4e27fc152"
BASE = f"sessions/rollout-{CHAT}.jsonl"
PAGE = f"sessions/rollout-{CHAT}_01a10697-e26e-7921-b16b-2582c41a376c.jsonl"


def _write(root, path, *, history_base=None, turns=1):
    payload = {"id": CHAT, "history_mode": "paginated"}
    if history_base is not None:
        payload.update(session_id=CHAT, history_base=history_base)
    rows = [{"type": "session_meta", "ordinal": 0, "payload": payload}]
    rows.extend({"type": "event_msg", "ordinal": i, "payload": {"type": "user_message", "message": str(i)}}
                for i in range(1, turns + 1))
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return file.stat().st_size


def _placement(path):
    return ThreadPlacements(PlacementStatus.AVAILABLE, {CHAT: path})


@pytest.mark.parametrize("history_base", [
    {"thread_id": CHAT, "end_ordinal_exclusive": 3, "end_byte_offset": 80},
    {"thread_id": CHAT, "end_ordinal_exclusive": "3"},
    "unrecognised",
])
def test_doctor_warns_when_only_the_named_page_exists_and_its_origin_is_unverified(tmp_path, history_base):
    _write(tmp_path, PAGE, history_base=history_base)
    with closing(sqlite3.connect(tmp_path / "state_5.sqlite")) as db, db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, archived INTEGER)")
        db.execute("INSERT INTO threads VALUES (?, ?, 0)", (CHAT, str(tmp_path / PAGE)))

    check = _check_session_visibility(tmp_path, scan_sessions(tmp_path))
    assert check.status == "WARN"
    assert "unresolved_files=1" in check.details
    assert "listed_at_another_path=0" in check.details


def test_a_page_starting_at_zero_is_distinct_from_the_initial_file(tmp_path):
    _write(tmp_path, BASE)
    _write(tmp_path, PAGE, history_base={"thread_id": CHAT, "end_ordinal_exclusive": 0, "end_byte_offset": 0})
    summary = session_visibility(scan_sessions(tmp_path), _placement(BASE))
    assert summary.elsewhere == summary.older_pages == 1


def test_issue_report_explains_uncertain_visibility_without_including_private_paths_or_ids(tmp_path):
    _write(tmp_path, PAGE, history_base={"thread_id": CHAT, "end_ordinal_exclusive": 2, "end_byte_offset": 60})
    with closing(sqlite3.connect(tmp_path / "state_5.sqlite")) as db, db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, archived INTEGER)")
        db.execute("INSERT INTO threads VALUES (?, ?, 0)", (CHAT, str(tmp_path.parent / "private-file")))

    report = _chat_list(tmp_path, scan_sessions(tmp_path))
    assert report["unknown_path"] == report["unresolved_files"] == 1
    assert CHAT not in json.dumps(report)
    assert "private-file" not in json.dumps(report)


@pytest.mark.parametrize("destination", ["local", "mirror"])
def test_a_refused_initial_file_does_not_leave_an_orphan_page_after_transfer(tmp_path, destination):
    local, mirror = tmp_path / "local", tmp_path / "mirror"
    source, target = (mirror, local) if destination == "local" else (local, mirror)
    offset = _write(source, BASE, turns=2)
    _write(source, PAGE, history_base={"thread_id": CHAT, "end_ordinal_exclusive": 3, "end_byte_offset": offset})
    # Another file occupies the initial file's path. Only the continuation can land.
    (target / BASE).parent.mkdir(parents=True)
    (target / BASE).write_bytes(b"partial delivery")

    def plan():
        return build_transfer_plan(
            scan_sessions(local), scan_sessions(mirror), local_root=local, remote_root=mirror,
            source_machine="desktop", target_machine="laptop", layout_id=SAME_PATH_LAYOUT_ID,
        )

    assert not plan().writable_items
    # Once the unrelated file is out of the way, the whole chain can arrive on retry.
    (target / BASE).rename(target / "partial")
    assert {item.target_relative_path for item in plan().writable_items} == {BASE, PAGE}
