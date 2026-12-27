import pytest


def test_explicit_root_pairs_keep_nested_paths_and_refuse_collisions(tmp_path):
    from codexsync.app import place_project, places_root, projects_root
    from codexsync.config import load_config
    from codexsync.path_mapping import apply_path_mapping
    from codexsync.path_places import learned_rules, read_places
    from codexsync.project_sync import publication_from_state, write_publication
    try:
        from tests.test_handoff import _Workspace
    except ImportError:
        from test_handoff import _Workspace

    fixture = _Workspace()
    fixture.setUp()
    try:
        config, local = fixture.machine("laptop")
        (local / ".codex-global-state.json").write_text('{"local-projects":{}}', encoding="utf-8")
        cfg = load_config(config)
        state = {"local-projects": {"p": {"id": "p", "name": "Orion",
                                          "rootPaths": ["D:/one", "E:/two"]}}, "project-order": ["p"]}
        write_publication(projects_root(cfg), publication_from_state(state, "desktop"))
        first, second = str(tmp_path / "one"), str(tmp_path / "two")
        with pytest.raises(Exception, match="distinct"):
            place_project(config, "p", root_pairs=(("D:/one", first), ("E:/two", first)))
        place_project(config, "p", root_pairs=(("D:/one", first), ("E:/two", second)), whole_folder=False)
        rules = learned_rules(read_places(places_root(cfg)), "laptop")
        mapped = apply_path_mapping("E:/two/nested/file", source_machine="desktop",
                                    target_machine="laptop", rules=rules)
        assert mapped.target_path.replace("\\", "/") == second.replace("\\", "/") + "/nested/file"
    finally:
        fixture.doCleanups()
