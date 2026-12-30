import json
from pathlib import Path

import pytest

from codexsync.app import FullSyncSummary
from codexsync.cli import _print_full_preview
from codexsync.handoff import SourceSnapshot


def _summary():
    return FullSyncSummary(
        machine="target", source="source", files=0, file_conflicts=0,
        chats_to_cloud=0, chats_to_codex=0, chats_to_decide=0,
        projects_to_add=0, project_changes=0, waiting_for=(), volatile=False,
        source_snapshots=(SourceSnapshot("source", "2026-12-01T10:00:00Z", True, None, None),),
        unreadable_sources=("other.json",),
    )


def test_preview_reports_unknown_delivery_and_unreadable_sources(capsys):
    _print_full_preview(_summary(), Path("config.toml"), title="Preview")
    output = capsys.readouterr().out
    assert "2026-12-01T10:00:00Z" in output
    assert "last reported working=True, delivery not checked" in output
    assert "other.json" in output


def test_gui_preview_reports_unknown_delivery_and_unreadable_sources():
    pytest.importorskip("PySide6")
    from codexsync.gui.screens.sync import full_preview_text

    class Screen:
        def __init__(self, catalog):
            self.catalog = catalog

        def t(self, key, **values):
            return self.catalog[key].format(**values)

        def p(self, key, count):
            value = self.catalog[key]
            if isinstance(value, dict):
                value = value.get("one") if count == 1 and "one" in value else value.get("other", value.get("many"))
            return value.format(count=count)

        def join(self, parts):
            return " ".join(part for part in parts if part)

    locale_dir = Path(__file__).resolve().parents[1] / "src/codexsync/gui/locale"
    for language in ("en", "ru", "zh"):
        catalog = json.loads((locale_dir / f"{language}.json").read_text(encoding="utf-8"))
        rendered = full_preview_text(Screen(catalog), _summary())
        assert "source" in rendered and "2026-12-01T10:00:00Z" in rendered
        assert catalog["dry_run.full.source_unreadable"].format(count=1) in rendered
