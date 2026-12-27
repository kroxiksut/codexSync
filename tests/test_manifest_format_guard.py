import json

import pytest

from codexsync.exceptions import ConfigError
from codexsync.manifest import load_manifest


def test_unknown_manifest_format_is_not_used_as_a_baseline(tmp_path):
    path = tmp_path / "manifest.json"
    original = json.dumps({"format": "codexsync-sync-manifest-v99", "data_version": 1, "machines": {}})
    path.write_text(original, encoding="utf-8")
    with pytest.raises(ConfigError, match="format"):
        load_manifest(path, 1, machine_id="a")
    assert path.read_text(encoding="utf-8") == original


def test_unversioned_legacy_manifest_still_loads_conservatively(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"data_version": 1, "files": {"old": {}}}), encoding="utf-8")
    assert not load_manifest(path, 1, machine_id="a").files
