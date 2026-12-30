"""A shared target directory and a failed scope read must not imply consent."""
from dataclasses import replace
import json

import pytest

from codexsync import app as app_module
from codexsync.chat_directory import ChatDirectory
from codexsync.config import load_config
from codexsync.config_edit import change_path_mappings
from codexsync.handoff import read_board
from codexsync.path_mapping import PathMappingError, PathMappingRule, apply_path_mapping
from codexsync.path_places import MachinePlaces, PlacesBoard, learn_place, learned_rules
from codexsync.project_sync import (
    ROOTS_COLLAPSE, MergeKind, build_project_merge, publication_from_state, read_board as read_project_board, root_key,
)
from codexsync.project_visibility import load_hidden_projects, set_project_hidden, visibility_path
from codexsync.session_catalog import SessionState
from codexsync.session_scope import (
    SCOPE_FORMAT, SessionScope, build_session_scope, read_target_scope, session_hash, target_scope_path,
)
from codexsync.thread_catalogue import PlacementStatus, ThreadPlacements

from test_acceptance_handoff import synthetic_machines
from test_project_sync import _project, _state
from test_session_scope import chat, directory


@pytest.mark.parametrize("earlier_publication", [False, True])
def test_different_projects_from_different_machines_cannot_converge_on_one_folder(earlier_publication):
    a = publication_from_state(
        _state([_project("a-id", "Orion", "D:/Work/team/Orion")], bindings={"a-chat": "a-id"}), "a",
    )
    c = publication_from_state(
        _state([_project("c-id", "Orion", "F:/Lab/study/Orion")], bindings={"c-chat": "c-id"}), "c",
    )
    local = _state([])
    if earlier_publication:
        local = _state([_project("a-id", "Orion", "E:/Shared/Orion")], bindings={"a-chat": "a-id"})

    def mapped(peer, _root):
        return "E:/Shared/Orion" if peer == "a" else "e:\\shared\\Orion"

    plan, merged = build_project_merge(
        json.dumps(local).encode(), [c] if earlier_publication else [a, c],
        machine="b", map_root=mapped, folder_exists=lambda _: True,
        taken_before=[a] if earlier_publication else [],
    )

    affected = {"c-id"} if earlier_publication else {"a-id", "c-id"}
    assert {item.peer_project_id for item in plan.items if item.kind is MergeKind.AMBIGUOUS} == affected
    assert {item.codes for item in plan.items if item.kind is MergeKind.AMBIGUOUS} == {(ROOTS_COLLAPSE,)}
    assert merged["local-projects"] == local["local-projects"]
    assert merged["thread-project-assignments"] == local["thread-project-assignments"]


def test_a_shared_parent_is_allowed_when_full_project_paths_stay_distinct():
    a = publication_from_state(_state([_project("a-id", "Orion", "D:/Work/team/Orion")]), "a")
    c = publication_from_state(_state([_project("c-id", "Orion", "F:/Lab/study/Orion")]), "c")
    rules = [
        PathMappingRule("a-work", "a", "b", "D:/Work", "E:/Shared"),
        PathMappingRule("c-lab", "c", "b", "F:/Lab", "E:/Shared"),
    ]

    def mapped(machine, root):
        return apply_path_mapping(root, source_machine=machine, target_machine="b", rules=rules).target_path

    plan, merged = build_project_merge(
        json.dumps(_state([])).encode(), [a, c],
        machine="b", map_root=mapped, folder_exists=lambda _: True,
    )

    assert len(plan.added) == 2
    assert merged["local-projects"]["a-id"]["rootPaths"] == [r"E:\Shared\team\Orion"]
    assert merged["local-projects"]["c-id"]["rootPaths"] == [r"E:\Shared\study\Orion"]


@pytest.mark.parametrize("path", [r"//SERVER/share/Orion", r"\\?\UNC\server\SHARE\Orion"])
def test_windows_spellings_of_the_same_unc_root_compare_equal(path):
    assert root_key(path) == root_key(r"\\server\share\orion")


@pytest.mark.parametrize("component", [r"nested\orion", "orion.", "orion ", "orion:metadata", "NUL"])
def test_a_posix_suffix_cannot_turn_into_a_different_windows_component(component):
    with pytest.raises(PathMappingError, match="Windows"):
        apply_path_mapping(
            f"/work/{component}", source_machine="a", target_machine="b",
            rules=[PathMappingRule("work", "a", "b", "/work", "D:/Work")],
        )


def test_an_individual_answer_wins_over_a_general_rule_for_the_same_prefix():
    current = learn_place(
        MachinePlaces("b", "windows"), peer="a", project_id="orion",
        there="/work/orion", here="E:/Special/Orion", whole_folder=False,
    )
    rules = [
        PathMappingRule("work", "a", "b", "/work/orion", "E:/General"),
        *learned_rules(PlacesBoard({"b": current}), "b"),
    ]

    result = apply_path_mapping("/work/orion/src", source_machine="a", target_machine="b", rules=rules)

    assert result.target_path == r"E:\Special\Orion\src"


@pytest.mark.parametrize("projects", [None, "orion", {"orion": True}, [None]])
def test_a_damaged_saved_selection_never_becomes_a_different_selection(tmp_path, projects):
    original = json.dumps({"format": SCOPE_FORMAT, "projects": projects, "chats": []})
    path = target_scope_path(tmp_path, "b")
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="working set"):
        read_target_scope(tmp_path, "a", "b")
    assert path.read_text(encoding="utf-8") == original


def test_a_directory_in_place_of_the_saved_selection_does_not_load_everything(tmp_path):
    target_scope_path(tmp_path, "b").mkdir()

    with pytest.raises(ValueError, match="working set"):
        read_target_scope(tmp_path, "a", "b")


def test_previewing_all_chats_scans_once_without_resolving_each_id(monkeypatch):
    entries = directory(
        replace(chat("active", None), byte_count=10),
        replace(chat("archived", None), state=SessionState.ARCHIVED, byte_count=10),
        replace(chat("unreadable", None), state=SessionState.INVALID),
    )
    placements = ThreadPlacements(PlacementStatus.AVAILABLE, {"active": "sessions/active.jsonl"}, frozenset())

    def unexpected_lookup(*_):
        pytest.fail("the all-chats preview does not need to look up each chat again")

    monkeypatch.setattr(ChatDirectory, "find", unexpected_lookup)
    scope = build_session_scope(entries, placements=placements, include_all=True)

    assert scope.is_empty
    assert scope.chat_count == 2
    assert scope.total_bytes == 20
    assert set(scope.session_hashes) == {session_hash("active"), session_hash("archived")}
    assert scope.not_in_catalog == ("archived",)


def _write_chat(profile, chat_id, cwd):
    rows = (
        {"type": "session_meta", "payload": {"id": chat_id, "cwd": str(cwd)}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Synthetic turn"}},
    )
    relative = f"sessions/2026/10/01/rollout-{chat_id}.jsonl"
    path = profile / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return relative


@pytest.mark.parametrize(
    ("direction", "loads", "sends"),
    [("bidirectional", True, True), ("to_local", True, False), ("to_cloud", False, True)],
)
def test_incoming_working_set_keeps_local_chats_and_obeys_direction(synthetic_machines, direction, loads, sends):
    configs, profiles, mirror, board = synthetic_machines
    source, target = profiles["source"], profiles["target"]
    selected = "11111111-1111-1111-1111-111111111111"
    chosen_path = _write_chat(source, selected, source.parent)
    omitted_path = _write_chat(source, "22222222-2222-2222-2222-222222222222", source.parent)
    outbound_path = _write_chat(target, "33333333-3333-3333-3333-333333333333", target.parent)
    original = (target / outbound_path).read_bytes()
    app_module.write_working_set(
        configs["target"], SessionScope(chats=(selected,)), source_machine="source", target_machine="target",
    )
    sent = app_module.run_handoff(configs["source"], wait_seconds=0)

    received = app_module.run_handoff(configs["target"], wait_seconds=0, direction=direction)

    assert (target / chosen_path).is_file() is loads
    assert not (target / omitted_path).exists()
    assert (target / outbound_path).read_bytes() == original
    assert bool(list((mirror / outbound_path).parent.glob(f"{(mirror / outbound_path).name}*"))) is sends
    acknowledged = loads and sends
    assert (received.record.accepted.get("source") == sent.record.handoff_id) is acknowledged
    assert bool(read_board(board).pending("target")) is not acknowledged


def test_hidden_project_keeps_its_working_set_and_returns_when_its_folder_appears(synthetic_machines):
    configs, profiles, _, _ = synthetic_machines
    source, target = profiles["source"], profiles["target"]
    source_root = source.parent / "work" / "team" / "orion"
    source_root.mkdir(parents=True)
    target_root = target.parent / "work" / "team" / "orion"
    chat_id = "11111111-1111-1111-1111-111111111111"
    _write_chat(source, chat_id, source_root)
    (source / ".codex-global-state.json").write_text(json.dumps(_state(
        [_project("orion", "Orion", str(source_root))], order=["orion"],
        pinned=["orion"], bindings={chat_id: "orion"},
    )), encoding="utf-8")
    change_path_mappings(configs["target"], add={
        "rule_id": "work", "source_machine": "source", "target_machine": "target",
        "from": (source.parent / "work").as_posix(), "to": (target.parent / "work").as_posix(),
    })
    app_module.run_handoff(configs["source"], wait_seconds=0)
    app_module.run_handoff(configs["target"], wait_seconds=0)
    carried_state = target / ".codex-global-state.json"
    before = carried_state.read_bytes()
    assert json.loads(before)["thread-project-assignments"][chat_id]["projectId"] == "orion"
    assert app_module.project_places(configs["target"]).projects[0].status is app_module.PlaceStatus.MISSING_HERE
    assert not target_root.exists()

    prefs = visibility_path(target.parent / "preferences", configs["target"])
    set_project_hidden(prefs, "orion", hidden=True)
    app_module.run_handoff(configs["target"], wait_seconds=0)
    scope = app_module.build_working_set(configs["target"], projects=("orion",))
    assert scope.session_hashes == (session_hash(chat_id),)
    assert load_hidden_projects(prefs) == {"orion"}
    assert carried_state.read_bytes() == before

    target_root.mkdir(parents=True)
    assert app_module.project_places(configs["target"]).projects[0].status is app_module.PlaceStatus.HERE
    set_project_hidden(prefs, "orion", hidden=False)
    assert carried_state.read_bytes() == before
    assert load_hidden_projects(prefs) == set()
    board = read_project_board(app_module.projects_root(load_config(configs["target"])))
    assert "orion" in board.publications["source"].projects
    assert not board.publications["target"].removed
