"""Import previews must stay honest about each path and chat."""

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from codexsync import native_registry as native
from codexsync.project_import import build_import_preview, usable_indexed_histories


class ProjectImportPreviewTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(dir=Path.cwd(), prefix="project-import-test-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.present = self.root / "existing"
        self.present.mkdir()
        self.missing = self.root / "new" / "project"
        self.state = self.root / ".codex"
        self.state.mkdir()
        self.local = native.View(
            projects={"existing": {"id": "existing", "name": "Existing", "rootPaths": [str(self.present)]}},
            bindings={"conflict": "existing", "bound": "existing"},
            seen={"ready", "conflict", "bound", "no-history"},
            ids={"local-existing": "existing"},
        )
        self.peer = native.View(
            projects={
                "incoming": {"id": "incoming", "name": "Incoming", "rootPaths": [str(self.missing)]},
                "empty": {"id": "empty", "name": "Empty", "rootPaths": [str(self.root / "empty")]},
                "existing": {"id": "existing", "name": "Existing", "rootPaths": [str(self.present)]},
            },
            bindings={
                "ready": "incoming", "conflict": "incoming", "unindexed": "incoming",
                "no-history": "incoming", "bound": "existing",
            },
            seen=set(),
            ids={},
        ).publication("Desktop")

    def preview(self):
        return build_import_preview(
            "Laptop", self.local, self.peer, lambda peer, root: root,
            usable_histories={"ready", "conflict", "bound"}, protected_roots=(self.state,),
        )

    def test_preview_keeps_empty_project_and_distinguishes_blocked_chats(self):
        plan = self.preview()
        items = {item.project_key: item for item in plan.projects}
        self.assertNotIn("existing", items)
        self.assertEqual(items["empty"].chats, ())
        incoming = items["incoming"]
        self.assertTrue(incoming.create_project)
        self.assertEqual(incoming.roots[0].status, "CREATE_DIRECTORY")
        self.assertEqual({chat.thread_id: chat.status for chat in incoming.chats}, {
            "ready": "READY", "conflict": "DIFFERENT_PROJECT",
            "unindexed": "WAITING_FOR_INDEX", "no-history": "MISSING_HISTORY",
        })
        self.assertFalse(self.missing.exists())

    def test_preview_never_proposes_a_private_or_other_projects_root(self):
        self.peer.projects["incoming"]["rootPaths"] = [str(self.state / "sensitive")]
        self.peer.projects["empty"]["rootPaths"] = [str(self.missing)]
        plan = build_import_preview(
            "Laptop", self.local, self.peer,
            lambda peer, root: str(self.present) if root == str(self.missing) else root,
            usable_histories={"bound"}, protected_roots=(self.state,),
        )
        items = {item.project_key: item for item in plan.projects}
        self.assertEqual(items["incoming"].roots[0].status, "UNSAFE_DESTINATION")
        self.assertIn("LOCAL_PROJECT_COLLISION", items["empty"].codes)
        self.assertIn("SHARED_DESTINATION", items["empty"].codes)

    def test_import_preserves_a_folder_shared_by_projects_on_the_source(self):
        self.peer.projects["empty"]["rootPaths"] = [str(self.present)]
        item = next(item for item in self.preview().projects if item.project_key == "empty")
        self.assertTrue(item.ready, item.codes)

    def test_shared_source_folder_is_allowed_for_two_new_projects(self):
        self.peer.projects["empty"]["rootPaths"] = [str(self.missing)]
        self.peer.bindings.clear()
        self.peer.bindings["bound"] = "existing"
        items = {item.project_key: item for item in self.preview().projects}
        self.assertTrue(items["empty"].ready, items["empty"].codes)
        self.assertTrue(items["incoming"].ready, items["incoming"].codes)

    def test_changed_folder_state_changes_the_plan_id(self):
        preview = self.preview()
        self.missing.mkdir(parents=True)
        self.assertNotEqual(self.preview().plan_id, preview.plan_id)

    def test_existing_project_with_visible_chats_and_shared_secondary_root_is_not_offered(self):
        project = self.local.projects["existing"]
        second = self.root / "shared"
        second.mkdir()
        project["rootPaths"].append(str(second))
        self.peer.projects["existing"]["rootPaths"] = list(project["rootPaths"])
        self.local.projects["other"] = {"name": "Other", "rootPaths": [str(second)]}
        self.local.seen.add("visible")
        self.peer.bindings["visible"] = "existing"
        plan = build_import_preview(
            "Laptop", self.local, self.peer, lambda peer, root: root,
            usable_histories={"bound", "visible"}, protected_roots=(self.state,),
            indexed_folders={"visible": str(self.present)},
        )
        self.assertNotIn("existing", {item.project_key for item in plan.projects})

    def test_existing_project_with_same_name_but_different_identity_needs_review(self):
        self.peer.projects["incoming"]["name"] = "existing"
        item = next(item for item in self.preview().projects if item.project_key == "incoming")
        self.assertIn("LOCAL_NAME_COLLISION", item.codes)

    def test_incoming_projects_with_the_same_name_cannot_be_silently_duplicated(self):
        self.peer.projects["incoming"]["name"] = "empty"
        items = {item.project_key: item for item in self.preview().projects}
        self.assertIn("PEER_NAME_COLLISION", items["incoming"].codes)
        self.assertIn("PEER_NAME_COLLISION", items["empty"].codes)
        self.assertFalse(items["empty"].ready)

    def test_already_assigned_chat_without_history_still_needs_review(self):
        preview = build_import_preview(
            "Laptop", self.local, self.peer, lambda peer, root: root,
            usable_histories=set(), protected_roots=(self.state,),
        )
        item = next(item for item in preview.projects if item.project_key == "existing")
        self.assertEqual(item.chats[0].status, "MISSING_HISTORY")
        self.assertFalse(item.ready)

    def test_replaced_directory_invalidates_a_preview_even_if_it_still_exists(self):
        self.missing.mkdir(parents=True)
        before = self.preview()
        self.missing.rename(self.missing.with_name("old"))
        self.missing.mkdir()
        self.assertNotEqual(self.preview().plan_id, before.plan_id)

    def test_duplicate_chat_encodings_do_not_supply_a_ready_history(self):
        tid = "01000000-0000-7000-8000-000000000001"
        archive = self.state / "archived_sessions"
        archive.mkdir()
        path = archive / f"rollout-2026-12-15T00-00-00-{tid}.jsonl"
        compressed = path.with_suffix(".jsonl.zst")
        compressed.write_bytes(b"fixture")
        with sqlite3.connect(self.state / "state_5.sqlite") as db:
            db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT)")
            db.execute("INSERT INTO threads VALUES (?,?)", (tid, str(path)))
        db.close()
        self.assertEqual(usable_indexed_histories(self.state, {tid}), {tid})
        path.write_bytes(b"different fixture")
        self.assertEqual(usable_indexed_histories(self.state, {tid}), set())

    def test_history_behind_link_is_not_ready_even_when_it_points_inside_state(self):
        tid = "01000000-0000-7000-8000-000000000002"
        real = self.state / "archived_sessions"
        real.mkdir()
        name = f"rollout-2026-12-15T00-00-00-{tid}.jsonl"
        (real / name).write_bytes(b"fixture")
        alias = self.state / "sessions"
        try:
            alias.symlink_to(real, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks are unavailable")
        with sqlite3.connect(self.state / "state_5.sqlite") as db:
            db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT)")
            db.execute("INSERT INTO threads VALUES (?,?)", (tid, str(alias / name)))
        db.close()
        self.assertEqual(usable_indexed_histories(self.state, {tid}), set())
