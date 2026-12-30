"""A failed project-file publication must remain visible and retryable."""
from unittest import mock

try:
    from tests.test_handoff import _Workspace
except ImportError:
    from test_handoff import _Workspace

from codexsync.app import run_handoff
from codexsync.exceptions import ConfigError


class ProjectFilesFailureTests(_Workspace):
    def test_failed_project_file_check_does_not_acknowledge_incoming_generation(self):
        desktop, local = self.machine("desktop")
        laptop, target = self.machine("laptop")
        for root in (local, target):
            self.write(root / ".codex-global-state.json", '{"local-projects":{}}')
        self.session(local, "11111111-1111-1111-1111-111111111111")
        run_handoff(desktop)
        with mock.patch("codexsync.app.check_project_files", side_effect=ConfigError("unreadable")):
            result = run_handoff(laptop, wait_seconds=0)
        self.assertIn("project_files", result.steps_not_done)
        self.assertEqual(result.deferred, ("desktop",))
        self.assertTrue(result.needs_attention)
