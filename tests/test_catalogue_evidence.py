"""A path match cannot stand in for proof that the latest turn opens."""
from dataclasses import replace
import json

import pytest

from scripts.experiments import catalogue_evidence as experiment


def test_complete_catalogue_keeps_pointing_to_the_old_file_after_a_delta(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rows = {row["case"]: row for row in experiment.series(5)}
    assert rows["empty"]["unlisted"] == 5
    for case in ("populated", "repeat"):
        row = rows[case]
        assert row["files"] == row["chats"] == row["rows"] == row["names"] == 5
        assert row["archived"] == row["children"] == row["projected"] == 1
        assert row["older_pages"] == row["unlisted"] == 0
    for case in ("delta", "retry"):
        row = rows[case]
        assert row["files"] == 6 and row["rows"] == row["chats"] == 5
        assert row["older_pages"] == row["elsewhere"] == 1
        assert row["unlisted"] == 0 and row["backfill"] == "complete"
        assert row["projected"] == 1
    assert all(row["latest_turn_opened"] is None for row in rows.values())
    assert str(tmp_path) not in json.dumps(rows)
    assert not list(tmp_path.iterdir())


def test_a_catalogue_that_cannot_be_checked_has_no_count_of_missing_chats(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rows = {row["case"]: row for row in experiment.controls()}
    for case in ("absent", "unknown_schema", "wal_without_shm"):
        assert rows[case]["status"] == ("ABSENT" if case == "absent" else "INDETERMINATE")
        assert rows[case]["unlisted"] is None
        assert rows[case]["older_pages"] is None
    assert rows["wal"]["rows"] == 4 and rows["wal"]["backfill"] == "complete"
    assert rows["target_only"]["rows"] == rows["target_only"]["names"] == 1
    assert rows["target_only"]["unlisted"] == 3
    assert rows["latest"]["elsewhere"] == rows["latest"]["unresolved_files"] == 0
    assert rows["latest"]["latest_turn_opened"] is None
    assert rows["foreign_path"]["unknown_paths"] == 1
    assert rows["wrong_path"]["elsewhere"] == 1 and rows["wrong_path"]["older_pages"] == 0
    assert rows["duplicate"]["unresolved_files"] == 2
    assert rows["orphan"]["unresolved_files"] == 1
    assert not list(tmp_path.iterdir())


def test_a_changed_profile_invalidates_the_result_and_only_its_own_scratch_is_removed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    kept = tmp_path / "existing"
    kept.write_bytes(b"untouched")
    observe = experiment.observe_sqlite

    def changed(root):
        result = observe(root)
        (root / "state_5.sqlite-wal").write_bytes(b"changed while reading")
        return result

    monkeypatch.setattr(experiment, "observe_sqlite", changed)
    with pytest.raises(RuntimeError, match="changed"):
        experiment.series(4)
    assert list(tmp_path.iterdir()) == [kept] and kept.read_bytes() == b"untouched"


def test_equal_counts_hide_a_projection_belonging_to_the_wrong_chat(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    observe = experiment.observe_sqlite

    def misplaced(root):
        result = observe(root)
        if result.placements.projected:
            wrong = replace(result.placements, projected=frozenset({"other"}))
            return replace(result, placements=wrong)
        return result

    monkeypatch.setattr(experiment, "observe_sqlite", misplaced)
    with pytest.raises(RuntimeError, match="identit"):
        experiment.series(4)
    assert not list(tmp_path.iterdir())
