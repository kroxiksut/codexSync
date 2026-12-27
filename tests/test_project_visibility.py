import json

import pytest

from codexsync.project_visibility import (
    ProjectVisibilityError, load_hidden_projects, set_project_hidden, visibility_path,
)


def test_hidden_projects_are_local_and_reversible(tmp_path):
    first = visibility_path(tmp_path / "local", tmp_path / "first.toml")
    second = visibility_path(tmp_path / "local", tmp_path / "second.toml")
    assert load_hidden_projects(first) == frozenset()
    set_project_hidden(first, "project-1", hidden=True)
    assert load_hidden_projects(first) == {"project-1"}
    assert load_hidden_projects(second) == frozenset()
    set_project_hidden(first, "project-1", hidden=False)
    assert load_hidden_projects(first) == frozenset()


def test_corrupt_visibility_is_not_overwritten(tmp_path):
    path = tmp_path / "visibility.json"
    path.write_text('{"broken": true}', encoding="utf-8")
    with pytest.raises(ProjectVisibilityError):
        set_project_hidden(path, "project-1", hidden=True)
    assert json.loads(path.read_text(encoding="utf-8")) == {"broken": True}
