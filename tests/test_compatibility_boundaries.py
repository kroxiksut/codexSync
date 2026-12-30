"""Unknown versions must survive a run of an older reader."""
from datetime import datetime, timezone
import json
import zipfile

import pytest

from codexsync.config import load_config
from codexsync.safety_gate import ProcessState, SafetyDecision
from codexsync.semantic_store import SemanticRecord, SemanticStore, session_hash_for
from codexsync.state_backup import ARCHIVE_MANIFEST, create_state_backup
from codexsync.work_scheduler import WorkScheduler


@pytest.mark.parametrize("original", [b'{broken', b'{"format":"codexsync-semantic-manifest-v1","entry_digest":"bad"}'])
@pytest.mark.parametrize("parallel", [False, True])
def test_recording_ancestry_preserves_a_damaged_entry(original, parallel, tmp_path):
    store = SemanticStore(tmp_path, "desk")
    entry = tmp_path / "manifest" / "desk" / f"{session_hash_for('damaged')}.json"
    entry.parent.mkdir(parents=True)
    entry.write_bytes(original)
    records = [SemanticRecord("damaged", "ACTIVE", "a" * 64, 1, 21, agreed=True)]
    if parallel:
        with WorkScheduler(io_workers=2) as scheduler:
            recorded = store.record_batch(records, scheduler)
    else:
        recorded = store.record_batch(records, None)
    assert recorded == 0
    assert entry.read_bytes() == original


@pytest.mark.parametrize("parallel", [False, True])
def test_recording_ancestry_preserves_an_entry_from_a_newer_format(tmp_path, parallel):
    store = SemanticStore(tmp_path, "desk")
    key = session_hash_for("newer")
    entry = tmp_path / "manifest" / "desk" / f"{key}.json"
    original = b'{"format":"codexsync-semantic-manifest-v99","evidence":"keep"}\n'
    entry.parent.mkdir(parents=True)
    entry.write_bytes(original)
    records = [
        SemanticRecord("newer", "ACTIVE", "a" * 64, 1, 21, agreed=True),
        SemanticRecord("other", "ACTIVE", "b" * 64, 2, 42, agreed=True),
    ]

    if parallel:
        with WorkScheduler(io_workers=2) as scheduler:
            recorded = store.record_batch(records, scheduler)
    else:
        recorded = store.record_batch(records, None)

    assert entry.read_bytes() == original
    assert recorded == 1
    assert store.confirmed_bases() == {session_hash_for("other")}


class _StoppedGate:
    def check(self, operation, *, final=False):
        return SafetyDecision(operation, ProcessState.STOPPED, True, "test gate")

    require = check


def test_copy_retention_preserves_an_archive_from_a_newer_format(tmp_path):
    local = tmp_path / "codex"
    local.mkdir()
    (local / "AGENTS.md").write_text("Synthetic instructions.\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    copies = tmp_path / "copies"
    config = tmp_path / "config.toml"
    config.write_text(
        f"""
[identity]
machine_id = "desk"

[paths]
workspace_root_dir = "{workspace.as_posix()}"
local_state_dir = "{local.as_posix()}"
cloud_root_dir = "${{workspace_root}}/sync"
backup_dir = "${{workspace_root}}/backups"
temp_dir = "${{workspace_root}}/.tmp"

[state_backup]
root_dir = "{copies.as_posix()}"
keep = 1
""",
        encoding="utf-8",
    )
    cfg = load_config(config)
    gate = _StoppedGate()
    old = create_state_backup(cfg, gate=gate, now=lambda: datetime(2026, 12, 26, tzinfo=timezone.utc))
    future_format = copies / "codex-desk-20261227T000000Z.zip"
    with zipfile.ZipFile(future_format, "w") as archive:
        archive.writestr(ARCHIVE_MANIFEST, json.dumps({
            "format": "codexsync-state-backup-v99",
            "machine": "desk",
            "created_at_utc": "2026-12-27T00:00:00Z",
        }))
        archive.writestr("AGENTS.md", "An older profile.\n")
    original = future_format.read_bytes()

    new = create_state_backup(cfg, gate=gate, now=lambda: datetime(2026, 12, 28, tzinfo=timezone.utc))

    assert future_format.read_bytes() == original
    assert new.path.is_file()
    assert new.pruned == (old.path.name,)
    assert not old.path.exists()
