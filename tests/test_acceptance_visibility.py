"""A listed thread can still point at an earlier page (CS-591)."""
from contextlib import redirect_stdout
import io
import json
import sqlite3
import textwrap
from unittest import mock

import pytest

from codexsync import app as app_module
from codexsync.cli import _print_handoff_result
from codexsync.safety_gate import ProcessState, SafetyDecision
from codexsync.thread_catalogue import RefreshStatus


class _StoppedGate:
    def check(self, operation, *, final=False):
        return SafetyDecision(operation, ProcessState.STOPPED, True, "synthetic profile")

    def require(self, operation, *, final=False):
        return self.check(operation, final=final)


@pytest.mark.parametrize("catalogue_names_latest", [False, True])
def test_handoff_distinguishes_the_latest_page_from_an_earlier_one(tmp_path, catalogue_names_latest):
    profile = tmp_path / "target" / "codex"
    mirror = tmp_path / "shared" / "mirror"
    profile.mkdir(parents=True)
    mirror.mkdir(parents=True)
    (profile / ".codex-global-state.json").write_text('{"local-projects":{}}', encoding="utf-8")
    chat_id = "01a0dc5e-bb77-7a21-8e44-f5b4e27fc152"
    page_id = "01a10697-e26e-7921-b16b-2582c41a376c"
    base = profile / "sessions" / "2026" / "09" / "26" / f"rollout-2026-09-26T14-19-51-{chat_id}.jsonl"
    page = profile / "sessions" / "2026" / "10" / "04" / f"rollout-2026-10-04T19-06-19-{chat_id}_{page_id}.jsonl"
    base.parent.mkdir(parents=True)
    page.parent.mkdir(parents=True)

    def write_page(path, history_base=None):
        payload = {"id": chat_id, "cwd": "C:/work", "history_mode": "paginated"}
        if history_base:
            payload.update(session_id=chat_id, history_base=history_base)
        rows = [
            {"type": "session_meta", "ordinal": 0, "payload": payload},
            {"type": "event_msg", "ordinal": 1, "payload": {"type": "user_message", "message": "turn"}},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    write_page(base)
    write_page(page, {"thread_id": chat_id, "end_ordinal_exclusive": 2, "end_byte_offset": 1})
    database = profile / "state_5.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, archived INTEGER, name TEXT)")
        connection.execute(
            "CREATE TABLE backfill_state (id INTEGER PRIMARY KEY, status TEXT, last_watermark TEXT, "
            "last_success_at INTEGER, updated_at INTEGER)"
        )
        connection.execute("INSERT INTO threads VALUES (?, ?, 0, 'synthetic chat')",
                           (chat_id, str(page if catalogue_names_latest else base)))
        connection.execute("INSERT INTO backfill_state VALUES (1, 'complete', NULL, NULL, 1)")
    connection.close()
    before = database.read_bytes()
    config = tmp_path / "target" / "config.toml"
    config.write_text(textwrap.dedent(f"""
        [identity]
        machine_id = "target"
        [sync]
        mode = "cold"
        session_mode = "all"
        [paths]
        workspace_root_dir = "{(tmp_path / 'shared').as_posix()}"
        local_state_dir = "{profile.as_posix()}"
        cloud_root_dir = "{mirror.as_posix()}"
        backup_dir = "{(tmp_path / 'shared' / 'backups').as_posix()}"
        temp_dir = "{(tmp_path / 'shared' / 'tmp').as_posix()}"
        [guardian]
        root_dir = "{(tmp_path / 'shared' / 'guardian').as_posix()}"
        [semantic]
        root_dir = "{(tmp_path / 'shared' / 'semantic').as_posix()}"
        [targets]
        include_roots = ["sessions", "skills"]
        [backup]
        backup_before_overwrite = true
        compression = "none"
        [state]
        manifest_file = "{(tmp_path / 'shared' / 'manifest.json').as_posix()}"
        [handoff]
        root_dir = "{(tmp_path / 'shared' / 'handoff').as_posix()}"
    """), encoding="utf-8")
    with mock.patch.object(app_module, "_make_safety_gate", return_value=_StoppedGate()), \
            mock.patch.object(app_module, "_project_hash_cache_root", return_value=tmp_path / "hash-cache"):
        result = app_module.run_handoff(config)

    assert result.catalogue_status is RefreshStatus.NOT_NEEDED
    assert result.visibility.older_pages == int(not catalogue_names_latest)
    assert result.needs_attention is (not catalogue_names_latest)
    with redirect_stdout(io.StringIO()) as output:
        _print_handoff_result(result)
    if not catalogue_names_latest:
        assert "older" in output.getvalue().lower()
    assert database.read_bytes() == before, "a sync must not rewrite the catalogue to hide the warning"
