from datetime import date
import tomllib

import pytest

from codexsync.version import display_version
from scripts.stamp_version import stamp


def test_stamps_are_ordered_and_display_as_dated_development_builds(tmp_path):
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname = "codexsync"\nversion = "0.2.0a2"\n', encoding="utf-8")
    assert stamp(project, date(2026, 12, 30)) == "0.2.0.dev2026123001"
    assert stamp(project, date(2026, 12, 30)) == "0.2.0.dev2026123002"
    assert stamp(project, date(2026, 12, 31)) == "0.2.0.dev2026123101"
    version = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
    assert display_version(version) == "0.2.0-dev-311226-1"
    assert display_version("0.2.0a2") == "0.2.0a2"


def test_a_clock_rollback_never_replaces_a_newer_stamp(tmp_path):
    project = tmp_path / "pyproject.toml"
    original = '[project]\nversion = "0.2.0.dev2026123001"\n'
    project.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="earlier"):
        stamp(project, date(2026, 12, 29))
    assert project.read_text(encoding="utf-8") == original
