from pathlib import Path
from unittest.mock import patch

from codexsync.app import PlaceStatus, _project_folder_status


def test_unreadable_folder_is_not_reported_as_missing():
    with patch.object(Path, "stat", side_effect=PermissionError):
        assert _project_folder_status(("some-folder",)) is PlaceStatus.UNAVAILABLE


def test_missing_folder_is_distinct_from_unreadable():
    with patch.object(Path, "stat", side_effect=FileNotFoundError):
        assert _project_folder_status(("some-folder",)) is PlaceStatus.MISSING_HERE


def test_one_existing_root_does_not_hide_an_unreadable_root(tmp_path):
    original = Path.stat

    def observe(path, *args, **kwargs):
        if path.name == "denied":
            raise PermissionError
        return original(path, *args, **kwargs)

    with patch.object(Path, "stat", observe):
        assert _project_folder_status(("denied", str(tmp_path))) is PlaceStatus.UNAVAILABLE


def test_one_existing_root_does_not_hide_a_missing_root(tmp_path):
    assert _project_folder_status((str(tmp_path), str(tmp_path / "missing"))) is PlaceStatus.MISSING_HERE
