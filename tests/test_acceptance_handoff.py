"""Synthetic handoffs with partial delivery and conflicting histories (CS-584/589/591)."""
from contextlib import closing
from dataclasses import replace
import errno
from unittest import mock
import json
import sqlite3
import textwrap

import pytest

from codexsync.app import HandoffResult
from codexsync import app as app_module
from codexsync.config_edit import change_path_mappings
from codexsync.exceptions import ConflictError
from codexsync.handoff import HandoffRecord, STATE_HANDED_OFF
from codexsync.handoff import read_board
from codexsync.jsonl_codec import open_jsonl
from codexsync.preflight import SessionVisibility
from codexsync.sqlite_audit import PlacementStatus
from codexsync.safety_gate import OperationKind, ProcessState, SafetyDecision
from codexsync.session_scope import SessionScope
from codexsync.thread_catalogue import RefreshStatus

from test_chat_archive import catalogue
from test_project_sync import _project, _state


@pytest.mark.parametrize("waiting", ["projects_waiting", "chat_names_waiting"])
def test_waiting_work_is_not_reported_as_a_finished_handoff(waiting):
    complete = HandoffResult(
        "target", ("source",), 1, 1, False,
        HandoffRecord("target", STATE_HANDED_OFF, "t"),
        catalogue_status=RefreshStatus.NOT_NEEDED,
        visibility=SessionVisibility(PlacementStatus.AVAILABLE),
    )
    assert not complete.needs_attention
    result = replace(complete, **{waiting: 1})
    assert result.needs_attention, f"{waiting} is still waiting after the file copy"


class _StoppedGate:
    def check(self, operation: OperationKind, *, final: bool = False):
        return SafetyDecision(operation, ProcessState.STOPPED, True, "synthetic profile")

    def require(self, operation: OperationKind, *, final: bool = False):
        return self.check(operation, final=final)


@pytest.fixture
def synthetic_machines(tmp_path_factory):
    # Leave room for dated rollout filenames beneath the Windows backup path.
    tmp_path = tmp_path_factory.mktemp("handoff")
    cloud = tmp_path / "shared" / "mirror"
    cloud.mkdir(parents=True)
    board = tmp_path / "shared" / "handoff"
    configs, profiles = {}, {}
    for machine in ("source", "target", "third"):
        profile = tmp_path / machine / "codex"
        profile.mkdir(parents=True)
        (profile / ".codex-global-state.json").write_text('{"local-projects":{}}', encoding="utf-8")
        config = profile.parent / "config.toml"
        config.write_text(textwrap.dedent(f"""
            [identity]
            machine_id = "{machine}"
            [sync]
            mode = "cold"
            session_mode = "all"
            [paths]
            workspace_root_dir = "{(tmp_path / 'shared').as_posix()}"
            local_state_dir = "{profile.as_posix()}"
            cloud_root_dir = "{cloud.as_posix()}"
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
            root_dir = "{board.as_posix()}"
        """), encoding="utf-8")
        configs[machine], profiles[machine] = config, profile
    with mock.patch.object(app_module, "_make_safety_gate", return_value=_StoppedGate()), \
            mock.patch.object(app_module, "_project_hash_cache_root", return_value=tmp_path / "hash-cache"):
        yield configs, profiles, cloud, board


def test_retry_takes_the_new_generation_and_preserves_a_local_edit(synthetic_machines):
    """A failed project stage must not make a later retry lose either side's work."""
    configs, profiles, cloud, board = synthetic_machines
    source_file = profiles["source"] / "skills" / "shared.md"
    source_file.parent.mkdir()
    source_file.write_text("first", encoding="utf-8")
    first = app_module.run_handoff(configs["source"])
    with mock.patch.object(app_module, "sync_projects", side_effect=app_module.ProjectsNotCarried("locked")):
        partial = app_module.run_handoff(configs["target"])
    assert partial.deferred == ("source",)
    assert read_board(board).pending("target")[0].handoff_id == first.record.handoff_id
    target_edit = profiles["target"] / "skills" / "local.md"
    target_edit.write_text("target edit", encoding="utf-8")
    source_file.write_text("second version", encoding="utf-8")
    newer = app_module.run_handoff(configs["source"])
    assert newer.record.handoff_id != first.record.handoff_id
    retried = app_module.run_handoff(configs["target"])
    assert not retried.deferred
    assert not read_board(board).pending("target")
    assert (profiles["target"] / "skills" / "shared.md").read_text(encoding="utf-8") == "second version"
    assert target_edit.read_text(encoding="utf-8") == "target edit"
    assert (cloud / "skills" / "local.md").read_text(encoding="utf-8") == "target edit"


def test_cross_volume_replace_failure_preserves_both_versions_and_does_not_acknowledge(synthetic_machines):
    from codexsync import sync_engine

    configs, profiles, cloud, board = synthetic_machines
    source = profiles["source"] / "skills" / "shared.md"
    source.parent.mkdir()
    source.write_text("first version", encoding="utf-8")
    app_module.run_handoff(configs["source"])
    app_module.run_handoff(configs["target"])
    source.write_text("second version", encoding="utf-8")
    sent = app_module.run_handoff(configs["source"])
    destination = profiles["target"] / "skills" / "shared.md"
    replace_file = sync_engine.replace_with_retry

    def cross_device(source_path, target_path, **kwargs):
        if target_path == destination:
            raise OSError(errno.EXDEV, "different volumes")
        return replace_file(source_path, target_path, **kwargs)

    with mock.patch.object(sync_engine, "replace_with_retry", side_effect=cross_device):
        with pytest.raises(OSError):
            app_module.run_handoff(configs["target"])
    assert destination.read_text(encoding="utf-8") == "first version"
    assert (cloud / "skills" / "shared.md").read_text(encoding="utf-8") == "second version"
    assert read_board(board).pending("target")[0].handoff_id == sent.record.handoff_id


@pytest.mark.parametrize("fault", ["stage", "backup", "replace", "commit_journal"])
def test_disk_failure_at_each_phase_keeps_the_generation_unacknowledged(
    synthetic_machines, monkeypatch, fault,
):
    from codexsync.backup import BackupManager
    from codexsync.mutation_journal import JournalState, JournalStore
    from codexsync.sync_engine import SyncEngine
    from codexsync import sync_engine

    configs, profiles, cloud, board = synthetic_machines
    source = profiles["source"] / "skills" / "shared.md"
    source.parent.mkdir()
    source.write_bytes(b"old")
    app_module.run_handoff(configs["source"])
    app_module.run_handoff(configs["target"])
    source.write_bytes(b"new")
    sent = app_module.run_handoff(configs["source"])
    target = profiles["target"] / "skills" / "shared.md"
    hit = []

    def full():
        hit.append(fault)
        raise OSError(errno.ENOSPC, "synthetic disk full")

    if fault == "stage":
        original = SyncEngine._stage_verified
        def stage(src, *args, **kwargs):
            if not hit:
                full()
            return original(src, *args, **kwargs)
        monkeypatch.setattr(SyncEngine, "_stage_verified", staticmethod(stage))
    elif fault == "backup":
        original = BackupManager.backup_file
        def backup(manager, path, *args, **kwargs):
            if path == target and not hit:
                full()
            return original(manager, path, *args, **kwargs)
        monkeypatch.setattr(BackupManager, "backup_file", backup)
    elif fault == "replace":
        original = sync_engine.replace_with_retry
        def replace_file(src, dst, *args, **kwargs):
            if dst == target and not hit:
                full()
            return original(src, dst, *args, **kwargs)
        monkeypatch.setattr(sync_engine, "replace_with_retry", replace_file)
    else:
        original = JournalStore.transition
        def transition(store, journal, state, **kwargs):
            if journal.family == "sync" and state is JournalState.COMMITTED and not hit:
                full()
            return original(store, journal, state, **kwargs)
        monkeypatch.setattr(JournalStore, "transition", transition)

    with pytest.raises(OSError):
        app_module.run_handoff(configs["target"], wait_seconds=0)
    assert hit == [fault]
    assert read_board(board).pending("target")[0].handoff_id == sent.record.handoff_id
    assert source.read_bytes() == (cloud / "skills" / "shared.md").read_bytes() == b"new"
    assert target.read_bytes() == (b"new" if fault == "commit_journal" else b"old")
    if fault == "commit_journal":
        # A journal failure after replacement must leave the old copy backed up.
        backups = list((cloud.parent / "backups").rglob("shared.md"))
        assert any(path.read_bytes() == b"old" for path in backups)


@pytest.mark.parametrize("direction", ["bidirectional", "to_local", "to_cloud"])
def test_full_sync_direction_applies_to_project_metadata_and_handoff_records(synthetic_machines, direction):
    """A one-way run never writes to the forbidden side."""
    configs, profiles, _, board = synthetic_machines
    project = profiles["source"].parent / "work" / "atlas"
    project.mkdir(parents=True)
    state = _state([_project("atlas", "Atlas", str(project))])
    (profiles["source"] / ".codex-global-state.json").write_text(json.dumps(state), encoding="utf-8")
    marker = profiles["source"] / "skills" / "marker.md"
    marker.parent.mkdir()
    marker.write_text("handoff", encoding="utf-8")
    app_module.run_handoff(configs["source"])
    before_board = {path.name: path.read_bytes() for path in board.glob("*.json")}
    result = app_module.run_handoff(configs["target"], direction=direction, wait_seconds=0)
    local = json.loads((profiles["target"] / ".codex-global-state.json").read_text(encoding="utf-8"))
    if direction == "to_cloud":
        assert "atlas" not in local["local-projects"]
        assert result.deferred and read_board(board).pending("target")
    elif direction == "to_local":
        assert "atlas" in local["local-projects"]
        assert {path.name: path.read_bytes() for path in board.glob("*.json")} == before_board
    else:
        assert "atlas" in local["local-projects"]
        assert not result.deferred


def test_metadata_only_publication_is_announced_and_waited_for(synthetic_machines):
    configs, profiles, _, _ = synthetic_machines
    project = profiles["source"].parent / "work" / "atlas"
    project.mkdir(parents=True)
    state = _state([_project("atlas", "Atlas", str(project))])
    (profiles["source"] / ".codex-global-state.json").write_text(json.dumps(state), encoding="utf-8")
    result = app_module.run_handoff(configs["source"])
    assert result.handed_off
    assert "projects" in result.record.publications
    cfg = app_module.load_config(configs["source"])
    publication = app_module.projects_root(cfg) / "source.json"
    delayed = publication.with_suffix(".delayed")
    publication.rename(delayed)
    with pytest.raises(app_module.HandoffNotDelivered):
        app_module.run_handoff(configs["target"], wait_seconds=0)
    delayed.rename(publication)
    assert not app_module.run_handoff(configs["target"], wait_seconds=0).deferred


def test_local_only_merge_does_not_reapply_peer_order_over_a_later_local_edit(synthetic_machines):
    configs, profiles, _, board = synthetic_machines
    roots = [profiles["source"].parent / name for name in ("alpha", "beta")]
    for root in roots:
        root.mkdir()
    source = _state([_project(name, name, str(root)) for name, root in zip(("alpha", "beta"), roots)],
                    pinned=["alpha"])
    (profiles["source"] / ".codex-global-state.json").write_text(json.dumps(source), encoding="utf-8")
    app_module.run_handoff(configs["source"], wait_seconds=0)
    app_module.run_handoff(configs["target"], direction="to_local", wait_seconds=0)
    state_path = profiles["target"] / ".codex-global-state.json"
    local = json.loads(state_path.read_text(encoding="utf-8"))
    assert set(local["local-projects"]) == {"alpha", "beta"}
    local["project-order"] = ["beta", "alpha"]
    local["pinned-project-ids"] = ["beta"]
    state_path.write_text(json.dumps(local), encoding="utf-8")
    app_module.run_handoff(configs["target"], direction="to_local", wait_seconds=0)
    app_module.run_handoff(configs["target"], direction="bidirectional", wait_seconds=0)
    final = json.loads(state_path.read_text(encoding="utf-8"))
    assert final["project-order"] == ["beta", "alpha"]
    assert final["pinned-project-ids"] == ["beta"]
    assert not read_board(board).pending("target")


def test_interrupted_project_receipt_uses_only_a_verified_state(synthetic_machines):
    configs, profiles, _, _ = synthetic_machines
    cfg = app_module.load_config(configs["target"])
    source = profiles["target"] / ".codex-global-state.json"
    original = source.read_bytes()
    updated = json.dumps(_state([])).encode()
    publication = app_module.publication_from_state(_state([]), "target", accepted={"source": "version"})
    app_module._save_project_receipt(
        cfg, "target", None, before=app_module.hashlib.sha256(original).hexdigest(),
        after=app_module.hashlib.sha256(updated).hexdigest(), previous=None, next=publication.to_json(),
    )
    receipt_path = app_module._project_receipt_path(cfg, "target")
    intent = receipt_path.read_bytes()
    assert app_module._read_project_receipt(cfg, "target", source) is None
    source.write_bytes(updated)
    assert app_module._read_project_receipt(cfg, "target", source).accepted == {"source": "version"}
    assert receipt_path.read_bytes() == intent, "a preview must not modify the receipt"
    source.write_bytes(b"unexpected state")
    with pytest.raises(app_module.FailSafeError):
        app_module._read_project_receipt(cfg, "target", source)


def test_round_trip_retries_incomplete_delivery_and_keeps_chats_and_project_bindings(synthetic_machines):
    configs, profiles, cloud, board = synthetic_machines
    a, b, c = (profiles[machine] for machine in ("source", "target", "third"))
    selected = "11111111-1111-1111-1111-111111111111"
    omitted = "22222222-2222-2222-2222-222222222222"
    added_on_b = "33333333-3333-3333-3333-333333333333"
    already_on_c = "44444444-4444-4444-4444-444444444444"
    projects = {"alpha": "work", "beta": "lab"}

    def project_dir(profile, project):
        return profile.parent / projects[project] / "inner" / project

    def session(chat):
        return f"sessions/2026/10/01/rollout-{chat}.jsonl"

    def write_chat(profile, chat, cwd, *turns):
        records = [{"type": "session_meta", "payload": {"id": chat, "cwd": str(cwd)}}]
        records.extend({"type": "event_msg", "payload": {"type": "user_message", "message": turn}} for turn in turns)
        path = profile / session(chat)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        return path

    for machine, profile in profiles.items():
        project_dir(profile, "alpha").mkdir(parents=True)
        if profile != b:
            project_dir(profile, "beta").mkdir(parents=True)
        for peer, peer_profile in profiles.items():
            if peer == machine:
                continue
            for group in projects.values():
                change_path_mappings(configs[machine], add={
                    "rule_id": f"{peer}-{machine}-{group}", "source_machine": peer, "target_machine": machine,
                    "from": (peer_profile.parent / group).as_posix(), "to": (profile.parent / group).as_posix(),
                })

    (a / ".codex-global-state.json").write_text(json.dumps(_state([
        _project(project, project.title(), str(project_dir(a, project))) for project in projects
    ])), encoding="utf-8")
    source_chat = write_chat(a, selected, project_dir(a, "alpha") / "src", "from A")
    write_chat(a, omitted, project_dir(a, "beta") / "src", "unselected on B")
    write_chat(c, already_on_c, c.parent / "extra", "already on C")
    a_database = catalogue(a, {selected: (session(selected), 0), omitted: (session(omitted), 0)})
    with closing(sqlite3.connect(a_database)) as db, db:
        db.execute("UPDATE threads SET name = ? WHERE id = ?", ("Shared name", selected))

    app_module.write_working_set(
        configs["target"], SessionScope(chats=(selected,)), source_machine="source", target_machine="target",
    )
    a_skills = a / "skills"
    a_skills.mkdir()
    (a_skills / "arrived.md").write_text("already here", encoding="utf-8")
    (a_skills / "late.md").write_text("arrives later", encoding="utf-8")
    sent = app_module.run_handoff(configs["source"], wait_seconds=0)
    late = cloud / "skills" / "late.md"
    late_content = late.read_bytes()
    renamed = cloud.parent / "late.md.delivery-in-progress"
    local_edit = b / "skills" / "local.md"
    local_edit.parent.mkdir()
    local_edit.write_text("target edit", encoding="utf-8")
    build_chat_plan = app_module._full_sync_chat_plan

    def rename_before_planning(*args, **kwargs):
        late.rename(renamed)
        return build_chat_plan(*args, **kwargs)

    with mock.patch.object(app_module, "_full_sync_chat_plan", side_effect=rename_before_planning):
        with pytest.raises(app_module.HandoffNotDelivered):
            app_module.run_handoff(configs["target"], wait_seconds=0)
    assert read_board(board).pending("target")[0].handoff_id == sent.record.handoff_id
    assert not (cloud / "skills" / "local.md").exists()
    assert local_edit.read_text(encoding="utf-8") == "target edit"

    partial = app_module.run_handoff(configs["target"], wait_seconds=0, accept_undelivered=True)
    assert read_board(board).pending("target")[0].handoff_id == sent.record.handoff_id
    assert partial.deferred == ("source",) and partial.chats_held_back == 1
    assert (b / "skills" / "arrived.md").read_text(encoding="utf-8") == "already here"
    assert (b / session(selected)).read_bytes() == source_chat.read_bytes()
    assert not (b / session(omitted)).exists()

    project_dir(b, "beta").mkdir(parents=True)
    b_database = catalogue(b, {selected: (session(selected), 0)})
    renamed.rename(late)
    retried = app_module.run_handoff(configs["target"], wait_seconds=0)
    assert not retried.deferred and not read_board(board).pending("target")
    assert (b / "skills" / "late.md").read_bytes() == late_content
    with closing(sqlite3.connect(b_database)) as db:
        assert db.execute("SELECT name FROM threads WHERE id = ?", (selected,)).fetchone() == ("Shared name",)
    b_state = json.loads((b / ".codex-global-state.json").read_text(encoding="utf-8"))
    assert b_state["local-projects"]["beta"]["rootPaths"] == [str(project_dir(b, "beta"))]
    assert b_state["thread-project-assignments"][selected]["projectId"] == "alpha"

    continued = write_chat(b, selected, project_dir(a, "alpha") / "src", "from A", "continued on B").read_bytes()
    write_chat(b, added_on_b, project_dir(b, "alpha") / "src", "new on B")
    app_module.run_handoff(configs["target"], wait_seconds=0)
    assert not app_module.run_handoff(configs["third"], wait_seconds=0).deferred
    assert (c / session(selected)).read_bytes() == continued
    assert (c / session(omitted)).is_file() and (c / session(already_on_c)).is_file()

    assert not app_module.run_handoff(configs["source"], wait_seconds=0).deferred
    assert source_chat.read_bytes() == continued
    assert (a / session(added_on_b)).is_file() and (a / session(already_on_c)).is_file()
    assert (a / "skills" / "local.md").read_text(encoding="utf-8") == "target edit"
    repeated = app_module.run_handoff(configs["source"], wait_seconds=0)
    assert repeated.sync_actions == repeated.session_actions == repeated.project_changes == 0


def test_newer_rule_never_combines_a_diverged_chat_base_with_the_other_machines_page(synthetic_machines):
    configs, profiles, cloud, _ = synthetic_machines
    chat_id = "01a0dc5e-bb77-7a21-8e44-f5b4e27fc152"
    page_id = "01a10697-e26e-7921-b16b-2582c41a376c"
    base = f"sessions/2026/10/01/rollout-2026-10-01T10-00-00-{chat_id}.jsonl"
    page = f"sessions/2026/10/01/rollout-2026-10-01T14-00-00-{chat_id}_{page_id}.jsonl"
    metadata = {"id": chat_id, "cwd": "C:/work", "history_mode": "paginated"}

    def row(kind, ordinal, hour, payload):
        value = {"timestamp": f"2026-10-01T{hour:02d}:00:00Z", "type": kind,
                 "ordinal": ordinal, "payload": payload}
        return (json.dumps(value) + "\n").encode("utf-8")

    def turn(ordinal, hour, message):
        return row("event_msg", ordinal, hour, {"type": "user_message", "message": message})

    def put(profile, relative, content):
        path = profile / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    common = row("session_meta", 0, 10, metadata) + turn(1, 11, "common history")
    put(profiles["source"], base, common)
    app_module.run_handoff(configs["source"])
    app_module.run_handoff(configs["target"])
    assert (profiles["target"] / base).read_bytes() == common

    histories = []
    for machine, base_hour, page_hour in (("source", 14, 15), ("target", 13, 16)):
        base_content = common + turn(2, base_hour, f"{machine} base turn")
        page_metadata = dict(metadata, session_id=chat_id, history_base={
            "thread_id": chat_id, "end_ordinal_exclusive": 3, "end_byte_offset": len(base_content),
        })
        page_content = row("session_meta", 0, page_hour, page_metadata) + turn(3, page_hour, f"{machine} page turn")
        put(profiles[machine], base, base_content)
        put(profiles[machine], page, page_content)
        histories.append((base_content, page_content))

    app_module.run_handoff(configs["source"])
    try:
        app_module.run_handoff(configs["target"])
    except ConflictError:
        pass  # Refusing to combine two continuations is also safe.

    local_pair = tuple((profiles["target"] / path).read_bytes() for path in (base, page))
    assert local_pair in histories, "the target must retain a base and continuation from the same history"
    published_pair = []
    for path in (base, page):
        (mirrored,) = (cloud / path).parent.glob(f"{path.rsplit('/', 1)[-1]}*")
        with open_jsonl(mirrored) as content:
            published_pair.append(content.read())
    assert tuple(published_pair) in histories, "the mirror must not publish a mixed history"
