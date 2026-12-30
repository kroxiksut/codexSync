from codexsync.chat_directory import Association, ChatDirectory, ChatEntry, ChatKind, ProjectView
from codexsync.session_catalog import SessionState
from codexsync.working_catalog import merge_working_directories


def entry(sid, project, parent=None):
    return ChatEntry(sid, f"sessions/{sid}.jsonl", SessionState.ACTIVE,
                     ChatKind.SUB_THREAD if parent else ChatKind.TOP_LEVEL,
                     Association.BOUND if project else Association.NONE, project, None, None, 1, parent)


def test_remote_only_projects_and_children_expand_on_a_clean_machine():
    from codexsync.session_scope import build_session_scope, session_hash

    local = ChatDirectory({}, (), "electron-v2")
    remote = ChatDirectory({"p": ProjectView("p", "Orion", ("/work",))},
                           (entry("parent", "p"), entry("child", None, "parent")), "electron-v2")
    merged = merge_working_directories(local, [remote])
    scope = build_session_scope(merged, projects=("p",))
    assert set(scope.session_hashes) == {session_hash("parent"), session_hash("child")}


def test_published_catalogue_can_read_titles_for_explicit_chat_selection(tmp_path):
    import json
    from codexsync.project_sync import publication_from_state
    from codexsync.session_catalog import scan_sessions
    from codexsync.working_catalog import published_directory

    sid = "11111111-1111-1111-1111-111111111111"
    path = tmp_path / "sessions" / f"rollout-{sid}.jsonl"
    path.parent.mkdir()
    rows = [
        {"type": "session_meta", "payload": {"id": sid, "cwd": "/work"}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "A useful title"}},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    publication = publication_from_state({"local-projects": {}}, "desktop")
    directory = published_directory(tmp_path, publication, scan_sessions(tmp_path), target="laptop",
                                    rules=[], max_line_bytes=1024 * 1024, with_titles=True)
    assert directory.chats[0].title == "A useful title"


def test_conflicting_remote_associations_do_not_select_an_arbitrary_project():
    local = ChatDirectory({}, (), "electron-v2")
    projects = {p: ProjectView(p, p, ()) for p in ("p1", "p2")}
    first = ChatDirectory(projects, (entry("chat", "p1"),), "electron-v2")
    second = ChatDirectory(projects, (entry("chat", "p2"),), "electron-v2")
    merged = merge_working_directories(local, [first, second])
    assert merged.chats[0].project_id is None
    assert "WORKING_CATALOG_ASSOCIATION_AMBIGUOUS" in merged.codes


def test_local_chat_association_is_authoritative():
    projects = {p: ProjectView(p, p, ()) for p in ("p1", "p2")}
    local = ChatDirectory(projects, (entry("chat", "p1"),), "electron-v2")
    remote = ChatDirectory(projects, (entry("chat", "p2"),), "electron-v2")
    assert merge_working_directories(local, [remote]).chats[0].project_id == "p1"


def test_ambiguous_chat_cannot_enter_a_project_scope():
    from dataclasses import replace
    from codexsync.session_scope import build_session_scope

    bad = replace(entry("chat", "p"), state=SessionState.AMBIGUOUS)
    directory = ChatDirectory({"p": ProjectView("p", "Orion", ())}, (bad,), "electron-v2")
    assert build_session_scope(directory, projects=("p",), chats=("chat",)).session_hashes == ()


def test_target_scope_survives_sender_change(tmp_path):
    from codexsync.session_scope import SessionScope, read_target_scope, save_target_scope

    save_target_scope(SessionScope(projects=("p",)), tmp_path, "laptop")
    assert read_target_scope(tmp_path, "desktop", "laptop").projects == ("p",)
    assert read_target_scope(tmp_path, "third", "laptop").projects == ("p",)
    assert read_target_scope(tmp_path, "third", "other").is_empty


def test_conflicting_legacy_scopes_are_never_combined(tmp_path):
    import pytest
    from codexsync.session_scope import SessionScope, read_target_scope, save_session_scope, scope_path_for

    save_session_scope(SessionScope(projects=("p1",)), scope_path_for(tmp_path, "a", "laptop"))
    save_session_scope(SessionScope(projects=("p2",)), scope_path_for(tmp_path, "b", "laptop"))
    with pytest.raises(ValueError, match="Different"):
        read_target_scope(tmp_path, "a", "laptop")


def test_clean_target_expands_published_project_from_mirror(tmp_path):
    import json
    from codexsync.app import build_working_set, projects_root, read_working_set, write_working_set
    from codexsync.config import load_config
    from codexsync.project_sync import publication_from_state, write_publication
    from codexsync.session_scope import session_hash
    try:
        from tests.test_handoff import _Workspace
    except ImportError:
        from test_handoff import _Workspace

    fixture = _Workspace()
    fixture.setUp()
    try:
        config, local = fixture.machine("laptop")
        (local / ".codex-global-state.json").write_text('{"local-projects":{}}', encoding="utf-8")
        parent = "11111111-1111-1111-1111-111111111111"
        child = "22222222-2222-2222-2222-222222222222"
        fixture.session(fixture.cloud, parent)
        path = fixture.session(fixture.cloud, child)
        rows = path.read_text(encoding="utf-8").splitlines()
        meta = json.loads(rows[0])
        meta["payload"]["parent_thread_id"] = parent
        path.write_text(json.dumps(meta) + "\n" + "\n".join(rows[1:]) + "\n", encoding="utf-8")
        state = {"local-projects": {"p": {"id": "p", "name": "Orion", "rootPaths": ["D:/work/Orion"]}},
                 "project-order": ["p"],
                 "thread-project-assignments": {parent: {"projectKind": "local", "projectId": "p"}}}
        write_publication(projects_root(load_config(config)), publication_from_state(state, "desktop"))
        scope = build_working_set(config, projects=("Orion",), source_machine="desktop", target_machine="laptop")
        assert set(scope.session_hashes) == {session_hash(parent), session_hash(child)}
        assert not (local / "sessions").exists()
        write_working_set(config, scope, source_machine="desktop", target_machine="laptop")
        saved = read_working_set(config, source_machine="third", target_machine="laptop")
        assert saved.projects == ("p",)
        new = "33333333-3333-3333-3333-333333333333"
        fixture.session(fixture.cloud, new)
        state["thread-project-assignments"][new] = {"projectKind": "local", "projectId": "p"}
        write_publication(projects_root(load_config(config)), publication_from_state(state, "third"))
        expanded = build_working_set(config, projects=saved.projects, source_machine="third", target_machine="laptop")
        assert set(expanded.session_hashes) == {session_hash(parent), session_hash(child), session_hash(new)}
    finally:
        fixture.doCleanups()


def test_missing_local_state_directory_is_not_treated_as_a_clean_install():
    import pytest
    from codexsync.app import build_working_directory
    from codexsync.exceptions import ConfigError
    try:
        from tests.test_handoff import _Workspace
    except ImportError:
        from test_handoff import _Workspace

    fixture = _Workspace()
    fixture.setUp()
    try:
        config, local = fixture.machine("laptop")
        local.rmdir()
        with pytest.raises(ConfigError):
            build_working_directory(config, source_machine="desktop", target_machine="laptop")
    finally:
        fixture.doCleanups()
