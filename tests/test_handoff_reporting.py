"""A transferred file is not proof that Codex shows its complete chat."""
import io
from dataclasses import replace
import unittest
from contextlib import redirect_stdout

from codexsync.app import HandoffResult
from codexsync.cli import _print_handoff_result
from codexsync.handoff import HandoffRecord, STATE_HANDED_OFF
from codexsync.thread_catalogue import RefreshStatus
from codexsync.preflight import SessionVisibility
from codexsync.sqlite_audit import PlacementStatus
try:
    from codexsync.gui.screens.sync import full_sync_result
except ImportError:  # GUI is an optional dependency.
    full_sync_result = None


class Screen:
    def t(self, key, **values):
        return key

    def p(self, key, count):
        return f"{key}={count}"

    def join(self, values):
        return ", ".join(values)


class HandoffReportingTests(unittest.TestCase):
    def test_deferred_generation_is_reported_as_unconfirmed(self):
        result = replace(self.result(RefreshStatus.NOT_NEEDED), deferred=("desktop",))
        self.assertTrue(result.needs_attention)
        with redirect_stdout(io.StringIO()) as output:
            _print_handoff_result(result)
        self.assertIn("not acknowledged", output.getvalue())
        if full_sync_result is not None:
            self.assertIn("sync.note.handoff_deferred", full_sync_result(Screen(), result))

    def result(self, status):
        return HandoffResult("laptop", ("desktop",), 0, 1, False,
                             HandoffRecord("laptop", STATE_HANDED_OFF, "t"),
                             catalogue_status=status)

    def test_absent_or_unavailable_catalogue_is_not_a_zero_missing_count(self):
        for status in (RefreshStatus.NO_CATALOGUE, RefreshStatus.UNAVAILABLE, None):
            with self.subTest(status=status):
                result = self.result(status)
                with redirect_stdout(io.StringIO()) as output:
                    _print_handoff_result(result)
                self.assertIn("visibility not checked", output.getvalue().lower())
                if full_sync_result is not None:
                    self.assertIn("sync.note.visibility_unchecked", full_sync_result(Screen(), result))

    def test_catalogue_presence_does_not_prove_the_latest_page_is_shown(self):
        result = replace(self.result(RefreshStatus.NOT_NEEDED),
                         visibility=SessionVisibility(PlacementStatus.AVAILABLE))
        with redirect_stdout(io.StringIO()) as output:
            _print_handoff_result(result)
        self.assertIn("latest", output.getvalue().lower())
        if full_sync_result is not None:
            self.assertIn("sync.note.visibility_limited", full_sync_result(Screen(), result))
