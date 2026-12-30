"""A slow or failed metadata stage must leave verified chat copies usable."""
from threading import Event, get_ident

import pytest

from codexsync import app, semantic_store
from codexsync.work_scheduler import WorkScheduler
from scripts.experiments.benchmark_handoff import SyntheticStoppedGate, generate, make_profile


@pytest.mark.parametrize("truncate", [False, True])
def test_slow_manifest_stage_overlaps_and_failed_entries_retry(tmp_path, monkeypatch, truncate):
    config = make_profile(tmp_path, "a")
    local = config.parent / "codex"
    generate(local, 4, 2)
    keys = [
        semantic_store.session_hash_for(path.stem.removeprefix("rollout-2026-01-01T00-00-00-"))
        for path in sorted(local.rglob("*.jsonl"))
    ]
    root = tmp_path / "workspace" / "semantic"
    directory = root / "manifest" / "a"
    store = semantic_store.SemanticStore(root, "a")
    monkeypatch.setattr(app, "_make_safety_gate", lambda _: SyntheticStoppedGate())
    monkeypatch.setattr(app, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(app, "_project_hash_cache_root", lambda: tmp_path / "hash-cache")

    next_stage_started = Event()
    original_write = semantic_store._write_json
    original_replace = semantic_store.replace_with_retry
    published = []
    caller_thread = get_ident()
    inject_failures = True

    def write(path, payload):
        if inject_failures and path.parent == directory:
            key = payload["session_hash"]
            if key == keys[0] and not next_stage_started.wait(3):
                raise OSError("the next manifest stage could not start while the first was blocked")
            if key == keys[1]:
                next_stage_started.set()
            if key == keys[2]:
                if truncate:
                    original_write(path, payload)
                    path.write_text("{", encoding="utf-8")
                    return
                payload = {**payload, "record_count": -1}
        original_write(path, payload)

    def replace(src, dst):
        if dst.parent == directory:
            if inject_failures and dst.stem == keys[3]:
                raise OSError("destination locked")
            published.append((dst.stem, get_ident()))
        original_replace(src, dst)

    monkeypatch.setattr(semantic_store, "_write_json", write)
    monkeypatch.setattr(semantic_store, "replace_with_retry", replace)
    result = app.run_handoff(config, close_codex=False, wait_seconds=0)

    assert result.session_actions == 4
    assert not result.steps_not_done
    assert store.confirmed_bases() == set(keys[:2])
    assert published == [(key, caller_thread) for key in keys[:2]]
    assert not list(directory.glob("*.tmp"))
    assert len(list((tmp_path / "workspace" / "sync").rglob("rollout-*"))) == 4

    inject_failures = False
    repeated = app.run_handoff(config, close_codex=False, wait_seconds=0)

    assert repeated.session_actions == 0
    assert not repeated.steps_not_done
    assert store.confirmed_bases() == set(keys)
    assert published == [(key, caller_thread) for key in keys]
    assert not list(directory.glob("*.tmp"))


def test_batch_records_repeated_branch_in_input_order(tmp_path):
    store = semantic_store.SemanticStore(tmp_path, "a")
    first = semantic_store.SemanticRecord("repeated", "ACTIVE", "a" * 64, 1, 21, agreed=True)
    second = semantic_store.SemanticRecord("repeated", "ARCHIVED", "b" * 64, 2, 42, agreed=True)
    key = semantic_store.session_hash_for("repeated")

    with WorkScheduler(io_workers=2) as scheduler:
        assert store.record_batch([first, second], scheduler) == 2
        assert store.record_batch([second], scheduler) == 1

    current = store.own_entry(key)
    assert current.generation == 2
    assert current.sha256 == second.sha256
    assert current.state == "ARCHIVED"
    assert current.base_record_count == 2
    assert not list(tmp_path.rglob("*.tmp"))


def test_staged_entry_does_not_replace_an_observation_written_during_preparation(tmp_path, monkeypatch):
    store = semantic_store.SemanticStore(tmp_path, "a")
    key = semantic_store.session_hash_for("shared")
    store.record("shared", state="ACTIVE", sha256="a" * 64, record_count=1, byte_count=12)
    original_write = semantic_store._write_json

    def write(path, payload):
        original_write(path, payload)
        if payload["sha256"] == "b" * 64:
            store.record("shared", state="ACTIVE", sha256="c" * 64, record_count=3, byte_count=36, agreed=True)

    monkeypatch.setattr(semantic_store, "_write_json", write)
    prepared = semantic_store.SemanticRecord("shared", "ACTIVE", "b" * 64, 2, 24, agreed=True)
    independent = semantic_store.SemanticRecord("other", "ACTIVE", "d" * 64, 1, 21, agreed=True)
    with WorkScheduler(io_workers=2) as scheduler:
        assert store.record_batch([prepared, independent], scheduler) == 1

    current = store.own_entry(key)
    assert current.generation == 2
    assert current.sha256 == "c" * 64
    assert current.base_record_count == 3
    assert store.own_entry(semantic_store.session_hash_for("other")).has_base
    assert not list(tmp_path.rglob("*.tmp"))
