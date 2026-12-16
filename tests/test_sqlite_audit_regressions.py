"""Failures observed during the two-PC SQLite preview audit."""

import contextlib
from pathlib import Path
import json
import sqlite3
from unittest.mock import patch
import zipfile

from codexsync import app, native_registry as reg, project_sync, preflight, state_backup
from codexsync.config import load_config
from codexsync.exceptions import ConfigError, FailSafeError
from codexsync.project_sync import read_board
import test_native_registry as fixtures

def change(path, sql, args=()):
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute(sql, args)
        db.commit()


class AuditTests(fixtures._Workspace):
    pc = fixtures.NativeTests.pc
    publish = fixtures.NativeTests.publish

    def machine_with_catalog(self, machine="Desktop", assigned=True):
        cfg, home = self.pc(machine, fixtures.HERE if machine=="Desktop" else fixtures.THERE, assigned)
        db = home / "state_5.sqlite"
        change(db, "INSERT INTO project_idempotency_keys VALUES ('shared',?)", (machine,))
        change(db, "ALTER TABLE threads ADD COLUMN name TEXT")
        change(db, "ALTER TABLE threads ADD COLUMN archived_at INTEGER")
        self.desktop(home)
        cfg.write_text(cfg.read_text().replace("[sync]", "[sync]\nrequire_sqlite_registry = true") +
                       '\n[state_backup]\nroot_dir = "' + (self.root / "copies").as_posix() + '"\n')
        return cfg, home

    def desktop(self, home):
        view = reg.read(home)
        for key,value in (("local-projects",view.projects),("project-order",list(view.projects))):
            change(home / reg.GLOBAL, "INSERT OR REPLACE INTO settings VALUES ('global',?,?)",
                   (key,json.dumps(value)))

    def test_dry_run_omits_assignment_warning_when_chat_is_visible_by_folder(self):
        source, _ = self.machine_with_catalog("Laptop")
        target, home = self.machine_with_catalog(assigned=False)
        self.publish(source)
        project = reg.read(home, strict=True).projects["shared"]
        db = home / "state_5.sqlite"
        path = self.session(home, fixtures.TID)
        history = path.rename(path.with_name(f"rollout-2026-09-27T10-00-00-{fixtures.TID}.jsonl"))
        change(db, "ALTER TABLE threads ADD COLUMN cwd TEXT")
        change(db, "UPDATE threads SET rollout_path=?,cwd=?", (str(history), project["rootPaths"][0]))
        before = reg.stamp(home)
        result = app.summarize_full_sync(app.preview_full_sync(target))
        self.assertFalse(any("ASSIGN_IN_CODEX" in item for item in result.project_review))
        self.assertEqual(before, reg.stamp(home))
        self.assertNotIn(fixtures.TID, reg.read(home, strict=True).bindings)
        change(db, "UPDATE threads SET cwd=?", (str(self.root / "unrelated"),))
        result = app.summarize_full_sync(app.preview_full_sync(target))
        self.assertTrue(any("ASSIGN_IN_CODEX" in item for item in result.project_review))

    def paired_import(self, *, shared_import_root=False):
        source, origin = self.machine_with_catalog()
        target, home = self.machine_with_catalog("Laptop", assigned=False)
        shared = self.root / "shared-root"
        shared.mkdir()
        for directory in (origin, home):
            change(directory / "state_5.sqlite", "DELETE FROM project_roots WHERE position > 0")
            change(directory / "state_5.sqlite", "UPDATE project_roots SET path=?", (str(shared),))
            self.desktop(directory)
        keys = ["10000000-0000-4000-8000-000000000001", "10000000-0000-4000-8000-000000000002"]
        mapping = {"shared": "Desktop"}
        for index, key in enumerate(keys):
            mapping[key] = key
            change(origin / "state_5.sqlite", "INSERT INTO projects VALUES (?,?,?)", (key, f"New {index}", index+1))
            change(origin / "state_5.sqlite", "INSERT INTO project_roots VALUES (?,?,0)",
                   (key, str(self.root / f"destination-{index}")))
            if shared_import_root:
                change(origin / "state_5.sqlite", "INSERT INTO project_roots VALUES (?,?,1)",
                       (key, str(self.root / "shared-incoming")))
                change(origin / "state_5.sqlite", "INSERT INTO project_roots VALUES (?,?,2)",
                       (key, str(shared)))
        change(origin / "state_5.sqlite", "UPDATE threads SET project_id=?", (keys[0],))
        second = "44444444-4444-4444-8444-444444444444"
        for directory in (origin, home):
            db = directory / "state_5.sqlite"
            for tid in (fixtures.TID, second):
                path = self.session(directory, tid)
                history = path.rename(path.with_name(f"rollout-2026-09-27T10-00-00-{tid}.jsonl"))
                change(db, "INSERT OR REPLACE INTO threads(id,rollout_path,archived,project_id) VALUES(?,?,0,?)",
                       (tid, str(history), keys[0] if directory == origin else None))
        change(origin / reg.GLOBAL, "UPDATE settings SET value=? WHERE key=?",
               (json.dumps({"local:" + str(origin): mapping}), reg.HOST_MAP))
        self.desktop(origin)
        self.publish(source)
        db = home / "state_5.sqlite"
        for table, field in (("projects","created_at_ms"), ("projects","updated_at_ms"),
                             ("project_idempotency_keys","created_at_ms")):
            change(db, f"ALTER TABLE {table} ADD COLUMN {field} INTEGER")
        change(db, "PRAGMA journal_mode=WAL")
        change(home / reg.GLOBAL, """INSERT INTO settings VALUES
               ('electron-owner-atoms:test','unified-sidebar-project-order-v1','["codex:project:shared"]')""")
        plan = app.preview_project_import(target)
        self.assertEqual([item.project_key for item in plan.projects if item.ready], keys)
        return target, home, plan, keys, second

    def test_import_registers_declared_shared_folders_on_all_projects(self):
        target, home, plan, keys, second = self.paired_import(shared_import_root=True)
        app.apply_project_import(target, plan.source, plan.plan_id)
        view = reg.read(home, strict=True)
        shared_incoming = self.root / "shared-incoming"
        self.assertTrue(shared_incoming.is_dir())
        for key in keys:
            self.assertIn(str(shared_incoming), view.projects[key]["rootPaths"])
            self.assertIn(str(self.root / "shared-root"), view.projects[key]["rootPaths"])
        self.assertEqual(view.bindings[second], keys[0])

    def test_confirmed_import_cancel_and_dry_run_leave_the_profile_untouched(self):
        from codexsync import cli
        target, home, plan, _, _ = self.paired_import()
        before = reg.stamp(home)
        args = ["-c", str(target), "projects", "import", "--source-machine", plan.source]
        with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True), \
                patch("builtins.input", return_value="n") as prompt:
            self.assertEqual(cli.main(args + ["--dry-run"]), 0)
            prompt.assert_not_called()
            self.assertEqual(cli.main(args), 0)
            prompt.assert_called_once()
        self.assertEqual(reg.stamp(home), before)
        self.assertFalse((self.root / "destination-0").exists())

    def test_confirmed_import_rolls_back_both_catalogues_on_final_check_failure(self):
        from codexsync.desktop_import import commit
        from unittest.mock import Mock
        _, home, plan, _, _ = self.paired_import()
        before = reg.read(home, strict=True)
        check = Mock(side_effect=[None, None, FailSafeError("Codex started")])
        with self.assertRaisesRegex(FailSafeError, "Codex started"):
            commit(home, plan.projects, check, reg.stamp(home))
        self.assertEqual(reg.read(home, strict=True), before)
        with contextlib.closing(sqlite3.connect(home / "state_5.sqlite")) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertFalse((self.root / "destination-0").exists())

    def test_confirmed_import_registers_empty_and_populated_projects_in_both_catalogues(self):
        target, home, plan, keys, second = self.paired_import()
        with self.assertRaises(FailSafeError):
            app.apply_project_import(target, plan.source, "stale")
        self.assertFalse((self.root / "destination-0").exists())
        backup = app.apply_project_import(target, plan.source, plan.plan_id)
        self.assertTrue(zipfile.is_zipfile(backup))
        view = reg.read(home, strict=True)
        self.assertEqual(set(view.projects), {"shared", *keys})
        self.assertEqual(view.bindings[fixtures.TID], keys[0])
        self.assertEqual(view.bindings[second], keys[0])
        self.assertTrue((self.root / "destination-1").is_dir())
        with reg.reader(home / reg.GLOBAL) as settings:
            values = dict(settings.execute("SELECT key,value FROM settings"))
            self.assertEqual(json.loads(values["thread-project-assignments"])[fixtures.TID]["projectId"], keys[0])
            self.assertEqual(json.loads(values["unified-sidebar-project-order-v1"]),
                             ["codex:project:" + key for key in ["shared", *keys]])
        self.assertFalse(any(item.project_key in keys for item in app.preview_project_import(target).projects))

    def test_gui_import_is_limited_to_selected_projects_and_rejects_replayed_selection(self):
        from codexsync.gui.controller import Controller
        target, home, plan, keys, _ = self.paired_import()
        controller = Controller(target)
        self.assertEqual(controller.project_imports().value, (plan,))
        for invalid in ((), ("unknown",), (keys[0], keys[0])):
            self.assertFalse(controller.import_projects(plan.source, plan.plan_id, invalid).ok)
        result = controller.import_projects(plan.source, plan.plan_id, (keys[1],))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(set(reg.read(home, strict=True).projects), {"shared", keys[1]})
        self.assertFalse((self.root / "destination-0").exists())
        self.assertFalse(controller.import_projects(plan.source, plan.plan_id, (keys[0],)).ok)

    def test_import_succeeded_but_sidebar_is_still_empty(self):
        cfg,home = self.machine_with_catalog()
        change(home / reg.GLOBAL,"DELETE FROM settings")
        change(home / reg.GLOBAL,"INSERT INTO settings VALUES ('global','local-projects','{}')")
        with patch.object(preflight,"_make_safety_gate",return_value=self.gate):
            report = preflight.run_preflight(cfg)
        self.assertIn("project_registry",[c.name for c in report.failures])
        for operation in (app.preview_full_sync,app.run_handoff,app.sync_projects):
            with self.assertRaises(FailSafeError):
                operation(cfg)
        self.assertFalse(any(self.cloud.rglob("*")))

    def test_well_formed_but_stale_desktop_roots_are_not_healthy(self):
        cfg,home = self.machine_with_catalog()
        change(home / reg.GLOBAL, "UPDATE settings SET value='{}' WHERE key='local-projects'")
        with self.assertRaises(FailSafeError):
            app.check_codex(cfg)

    def test_unknown_import_key_cannot_override_a_conflicting_host(self):
        cfg,home = self.machine_with_catalog()
        change(home / "state_5.sqlite","UPDATE project_idempotency_keys SET project_id='orphan'")
        with self.assertRaises(FailSafeError):
            app.sync_projects(cfg)

    def test_removed_empty_project_leaves_import_metadata_but_does_not_block_a_dry_run(self):
        cfg, home = self.machine_with_catalog()
        db = home / "state_5.sqlite"
        change(db, "INSERT INTO project_idempotency_keys VALUES ('removed', 'old-id')")
        mapping = {"local:" + str(home): {"shared": "Desktop", "removed": "old-id"}}
        change(home / reg.GLOBAL, "UPDATE settings SET value=? WHERE key=?", (json.dumps(mapping), reg.HOST_MAP))
        before = reg.stamp(home)
        for strict in (True, False):
            view = reg.read(home, strict=strict)
            self.assertEqual(set(view.projects), {"shared"})
            self.assertEqual(view.removed_import_keys, {"removed"})
        app.preview_full_sync(cfg)
        self.assertEqual(before, reg.stamp(home))
        change(db, "UPDATE threads SET project_id='old-id'")
        with self.assertRaisesRegex(FailSafeError, "orphan chat binding"):
            reg.read(home, strict=True)

    def test_apply_stops_before_chats_when_onedrive_delivers_half_a_list(self):
        cfg,_ = self.machine_with_catalog()
        board = app.projects_root(load_config(cfg))
        board.mkdir()
        (board/"Laptop.json").write_bytes(b'{"format":')
        with self.assertRaises(FailSafeError):
            app.preview_full_sync(cfg)
        with self.assertRaises(FailSafeError):
            app.run_handoff(cfg)
        self.assertFalse(any(f.is_file() for f in self.cloud.rglob("*")))
        self.assertFalse((self.workspace/"manifest.json").exists())

    def test_publication_failing_after_chats_never_announces_a_finished_handoff(self):
        cfg,_ = self.machine_with_catalog()
        with patch.object(reg, "publish", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(FailSafeError,"[Pp]artial"):
                app.run_handoff(cfg)
        self.assertFalse((self.handoff_root/"Desktop.json").exists())
        self.assertTrue(app.run_handoff(cfg).handed_off)

    def test_case_twin_must_not_lose_its_only_copy(self):
        cfg,home = self.machine_with_catalog()
        root = app.projects_root(load_config(cfg))
        target = project_sync.write_publication(root,reg.read(home).publication("DESKTOP"))
        before = target.read_bytes()
        with self.assertRaises((ConfigError,FailSafeError)):
            self.publish(cfg)
        self.assertEqual(target.read_bytes(),before)

    def test_own_publication_arriving_after_preview_invalidates_confirmation(self):
        cfg,home = self.machine_with_catalog()
        result = app.sync_projects(cfg)
        revised = reg.read(home).publication("Desktop")
        revised.projects["shared"]["name"]="Changed"
        target = project_sync.write_publication(result.root,revised)
        before = target.read_bytes()
        with self.assertRaises((ConfigError,FailSafeError)):
            app.sync_projects(cfg,confirm_plan=result.plan.plan_id)
        self.assertEqual(target.read_bytes(),before)

    def test_publishing_a_change_preserves_original_and_refuses_a_gap(self):
        cfg,home = self.machine_with_catalog()
        root = self.publish(cfg).root
        first = root/"Desktop.json"
        original = first.read_bytes()
        change(home/"state_5.sqlite","UPDATE threads SET project_id=NULL")
        self.assertTrue(self.publish(cfg).published)
        self.assertEqual(first.read_bytes(),original)
        self.assertFalse(self.publish(cfg).published)
        first.unlink()
        with self.assertRaises(FailSafeError):
            self.publish(cfg)

    def test_same_chat_returns_with_its_appended_messages_and_assignment_review(self):
        a,pa = self.machine_with_catalog("Laptop")
        b,pb = self.machine_with_catalog()
        tid = "44444444-4444-4444-4444-444444444444"
        created = self.session(pa,tid)
        created.write_bytes(created.read_bytes().replace(b'"C:/work"',json.dumps(fixtures.THERE).encode()))
        change(pa/"state_5.sqlite","INSERT INTO threads(id,rollout_path,archived,project_id) VALUES (?,?,0,'Laptop')",
               (tid,str(created)))
        app.run_handoff(a)
        summary = app.summarize_full_sync(app.preview_full_sync(b))
        self.assertIn("NOT_INDEXED_HERE",str(summary.project_review))
        self.assertIn("NOT_INDEXED_HERE",str(app.run_handoff(b).project_review))
        dest = pb / created.relative_to(pa)
        self.assertEqual(created.read_bytes(),dest.read_bytes())
        change(pb/"state_5.sqlite","INSERT INTO threads(id,rollout_path,archived) VALUES (?,?,0)",(tid,str(dest)))
        self.assertIn("ASSIGN_IN_CODEX",str(app.sync_projects(b).native_notes))
        chat = next(c for c in app.scan_chats(b).chats if c.session_id==tid)
        self.assertEqual(chat.association.value,"DERIVED_VIA_MAPPING")
        change(pb/"state_5.sqlite","UPDATE threads SET project_id='Desktop' WHERE id=?",(tid,))
        with dest.open("ab") as stream:
            stream.write(b'{"type": "event", "n": 2}\n')
        app.run_handoff(b)
        app.run_handoff(a)
        self.assertEqual(created.read_bytes(),dest.read_bytes())
        self.assertFalse(app.sync_projects(a).native_notes)
        self.assertEqual(reg.read(pa).ids,{"Laptop":"shared"})
        self.assertEqual(reg.read(pb).ids,{"Desktop":"shared"})

    def test_root_mismatch_and_unassigned_chat_survive_the_full_summary(self):
        a,_ = self.machine_with_catalog("Laptop")
        b,pb = self.machine_with_catalog(assigned=False)
        change(pb/"state_5.sqlite","UPDATE project_roots SET path='D:/other' WHERE position=4")
        self.desktop(pb)
        self.publish(a)
        report = app.summarize_full_sync(app.preview_full_sync(b))
        self.assertIn("LOCAL_ROOTS_DIFFER",str(report.project_review))
        self.assertIn("ASSIGN_IN_CODEX",str(report.project_review))

    def test_all_roots_are_checked_even_when_the_first_exists(self):
        a,_ = self.machine_with_catalog("Laptop")
        b,pb = self.machine_with_catalog()
        self.publish(a)
        app.check_project_files(a,publish=True)
        with patch.object(app,"read_files_state",wraps=app.read_files_state) as check:
            result = app.check_project_files(b)
        self.assertEqual(len(result.items),6)
        self.assertEqual({str(c.args[0]) for c in check.call_args_list},
                         set(reg.read(pb).projects["shared"]["rootPaths"]))
        with patch.object(app,"_folder_exists",side_effect=lambda p:p!=fixtures.HERE):
            self.assertEqual(app.project_places(b).projects[0].status, app.PlaceStatus.MISSING_HERE)

    def test_backup_covers_both_databases_and_excludes_nested_secret_names(self):
        cfg,home = self.machine_with_catalog()
        self.write(home/"sessions"/"sub"/"AUTH.JSON","synthetic")
        result = state_backup.create_state_backup(load_config(cfg),gate=self.gate)
        with zipfile.ZipFile(result.path) as z:
            self.assertIn(reg.GLOBAL,z.namelist())
            self.assertNotIn("sessions/sub/AUTH.JSON",z.namelist())
            copy = self.root/"restore"
            for name in (reg.GLOBAL,"state_5.sqlite"):
                z.extract(name,copy)
            with contextlib.closing(sqlite3.connect(copy/reg.GLOBAL)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(),("ok",))
            self.assertEqual(reg.read(copy).bindings,reg.read(home).bindings)

    def test_incoming_file_between_stage_and_install_survives(self):
        cfg,home = self.machine_with_catalog()
        incoming = reg.read(home).publication("Desktop")
        incoming.projects["shared"]["name"]="Concurrent change"
        result = app.sync_projects(cfg)
        install = reg._install
        def race(staged, destination):
            destination.write_text(json.dumps(incoming.to_json()),encoding="utf-8")
            install(staged,destination)
        with patch.object(reg, "_install",side_effect=race):
            with self.assertRaises(FailSafeError):
                self.publish(cfg)
        self.assertEqual(read_board(result.root).own("Desktop").content,incoming.content)

    def test_rejected_native_backup_does_not_prune_the_last_valid_copy(self):
        cfg,home = self.machine_with_catalog()
        (home/reg.GLOBAL).write_bytes(b"partial database")
        with self.assertRaises(FailSafeError):
            state_backup.create_state_backup(load_config(cfg),gate=self.gate)
        self.assertFalse(list((self.root/"copies").glob("*.zip")))

    def test_cli_and_window_show_assignment_even_with_zero_project_writes(self):
        import io
        from codexsync import cli
        from unittest.mock import Mock
        a,_ = self.machine_with_catalog("Laptop")
        b,_ = self.machine_with_catalog(assigned=False)
        self.publish(a)
        preview = app.summarize_full_sync(app.preview_full_sync(b))
        result = app.run_handoff(b)
        for func in (lambda:cli._print_full_preview(preview,b,title="test"),
                     lambda:cli._print_handoff_result(result)):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                func()
            self.assertIn("ASSIGN_IN_CODEX",output.getvalue())
        try:
            from codexsync.gui.screens.sync import full_preview_text,full_sync_result
        except ModuleNotFoundError as e:
            if e.name!="PySide6":
                raise
            self.skipTest("PySide6 is optional")
        screen = Mock()
        screen.t.side_effect=lambda key,**kwargs:key
        screen.p.return_value=""
        screen.join.return_value=""
        for text in (full_preview_text(screen,preview), full_sync_result(screen,result)):
            self.assertIn("ASSIGN_IN_CODEX",text)

    def test_issue_report_does_not_count_stale_json_as_the_active_registry(self):
        from codexsync.issue_report import _global_state
        _,home = self.machine_with_catalog()
        report = _global_state(home,100000)
        self.assertEqual(report["projects"],1)
        self.assertEqual(report["bindings"],1)

    def test_desktop_binding_disagrees_with_index(self):
        cfg,home = self.machine_with_catalog(assigned=False)
        change(home/reg.GLOBAL, "INSERT INTO settings VALUES ('global','thread-project-assignments',?)",
               (json.dumps({fixtures.TID: {"projectId":"shared","projectKind":"local"}}),))
        with self.assertRaises(FailSafeError):
            app.sync_projects(cfg)

    def test_native_compatibility_cannot_claim_a_broken_desktop_is_supported(self):
        from codexsync.codex_compat import check_codex_compat, GLOBAL_STATE
        _,home = self.machine_with_catalog()
        change(home/reg.GLOBAL,"DELETE FROM settings WHERE key='project-order'")
        report = check_codex_compat(home,None,max_state_bytes=100000)
        self.assertIn(GLOBAL_STATE,[item.part for item in report.unknown])

    def test_preview_identifies_missing_sixth_folder_and_scope(self):
        cfg,home = self.machine_with_catalog()
        missing = reg.read(home).projects["shared"]["rootPaths"][-1]
        with patch.object(app,"_folder_exists",side_effect=lambda p:p!=missing):
            summary = app.summarize_full_sync(app.preview_full_sync(cfg))
        self.assertIn(missing," ".join(summary.project_review))
        self.assertIn("MISSING_FOLDER",str(summary.project_review))

    def test_strict_profile_missing_home_cannot_switch_to_another_user_directory(self):
        from codexsync.state_locator import locate_local_state_dir
        cfg,home = self.machine_with_catalog()
        cfg.write_text(cfg.read_text().replace(home.as_posix(),(self.root/"missing").as_posix()))
        with patch("codexsync.state_locator.codex_state_homes",return_value=[home]):
            with self.assertRaises(ConfigError):
                locate_local_state_dir(load_config(cfg))

    def test_delivery_waits_for_the_source_list_even_if_the_chat_arrived_first(self):
        a,_ = self.machine_with_catalog("Laptop")
        b,_ = self.machine_with_catalog()
        sent = app.run_handoff(a)
        self.assertTrue(sent.handed_off)
        path = app.projects_root(load_config(a))/"Laptop.json"
        original = path.read_bytes()
        path.unlink()
        with self.assertRaises(app.HandoffNotDelivered):
            app.run_handoff(b,wait_seconds=0)
        path.write_bytes(original)
        self.assertIn("Laptop",app.run_handoff(b,wait_seconds=0).taken)

    def test_assignment_only_change_is_delivered_after_the_initial_chat(self):
        a,home = self.machine_with_catalog("Laptop")
        app.run_handoff(a)
        change(home/"state_5.sqlite","UPDATE threads SET project_id=NULL")
        self.assertTrue(app.run_handoff(a).handed_off)
        self.assertFalse(app.run_handoff(a).handed_off)

    def test_repeated_content_with_frozen_clock_never_reuses_a_revision_slot(self):
        cfg,home = self.machine_with_catalog()
        with patch.object(reg,"now_utc",return_value="2026-12-14T12:00:00Z"):
            self.publish(cfg)
            for pid in (None,"Desktop",None):
                change(home/"state_5.sqlite","UPDATE threads SET project_id=?",(pid,))
                self.assertTrue(self.publish(cfg).published)
            self.assertFalse(self.publish(cfg).published)

    def test_unsupported_desktop_binding_kind_is_rejected(self):
        cfg,home = self.machine_with_catalog()
        change(home/reg.GLOBAL, "INSERT INTO settings VALUES ('global','thread-project-assignments',?)",
               (json.dumps({fixtures.TID: {"projectId":"shared","projectKind":"future"}}),))
        with self.assertRaises(FailSafeError):
            app.sync_projects(cfg)

    def test_strict_cli_preview_has_no_cloud_log_or_manifest_and_identifies_scope(self):
        from codexsync import cli
        import io
        cfg,_ = self.machine_with_catalog()
        logs = self.workspace/"logs"
        cfg.write_text(cfg.read_text().replace('["sessions", "skills"]','["sessions"]')+
                       '\n[logging]\nfile = "'+(logs/"records.log").as_posix()+'"\n')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["-c",str(cfg),"sync","--dry-run"]),0)
        self.assertIn("all chats",output.getvalue().lower())
        self.assertIn("settings files excluded",output.getvalue().lower())
        self.assertFalse(logs.exists())
        self.assertFalse((self.workspace/"manifest.json").exists())

    def test_strict_cannot_back_up_the_catalogues_to_the_synced_workspace(self):
        cfg,_ = self.machine_with_catalog()
        cfg.write_text(cfg.read_text().replace((self.root/"copies").as_posix(),
                                              (self.workspace/"copies").as_posix()))
        with self.assertRaises((ConfigError,FailSafeError)):
            state_backup.create_state_backup(load_config(cfg),gate=self.gate)
        self.assertFalse((self.workspace/"copies").exists())

    def test_old_safety_profile_does_not_publish_when_source_host_map_disappears(self):
        cfg,home = self.machine_with_catalog()
        cfg.write_text(cfg.read_text().replace("require_sqlite_registry = true",""))
        change(home/reg.GLOBAL,"DELETE FROM settings")
        with self.assertRaises(FailSafeError):
            app.run_handoff(cfg)
        self.assertFalse(any(f.is_file() for f in self.cloud.rglob("*")))

    def test_project_inventory_never_opens_a_nested_auth_file_in_hash_mode(self):
        from codexsync.project_files import read_files_state, SecretRule
        directory = self.root/"extra-folder"
        self.write(directory/"nested"/"AUTH.JSON","synthetic")
        with patch("codexsync.project_files._hash", side_effect=AssertionError("opened auth file")):
            result = read_files_state(directory, secrets=SecretRule("hash"))
        self.assertNotIn("nested/AUTH.JSON",result.entries)

    def test_interrupted_assignment_publication_is_announced_on_retry(self):
        cfg, home = self.machine_with_catalog()
        app.run_handoff(cfg)
        change(home / "state_5.sqlite", "UPDATE threads SET project_id=NULL")
        install = reg._install

        def interrupted(staged, destination):
            install(staged, destination)
            raise KeyboardInterrupt

        with patch.object(reg, "_install", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                app.run_handoff(cfg)
        self.assertTrue(app.run_handoff(cfg).handed_off)
        self.assertFalse(app.run_handoff(cfg).handed_off)

    def test_backup_cannot_replace_a_copy_arriving_during_the_final_check(self):
        cfg, _ = self.machine_with_catalog()
        folder = self.root / "copies"
        check = self.gate.require
        saved = []

        def concurrent_copy(operation, *, final=False):
            if final:
                partial = next(folder.glob("*" + state_backup.PARTIAL_SUFFIX))
                other = partial.with_name(partial.name.removesuffix(state_backup.PARTIAL_SUFFIX))
                other.write_bytes(b"existing backup")
                saved.append(other)
            return check(operation, final=final)

        with patch.object(self.gate, "require", side_effect=concurrent_copy):
            with self.assertRaises(FailSafeError):
                state_backup.create_state_backup(load_config(cfg), gate=self.gate)
        self.assertEqual(saved[0].read_bytes(), b"existing backup")

    def test_backup_reopens_uncheckpointed_catalogues_in_isolation(self):
        cfg, home = self.machine_with_catalog()
        with contextlib.ExitStack() as stack:
            for name in (reg.GLOBAL, "state_5.sqlite"):
                db = stack.enter_context(contextlib.closing(sqlite3.connect(home / name)))
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA user_version=9")
                db.commit()
            original = reg.stamp(home)
            backup = state_backup.create_state_backup(load_config(cfg), gate=self.gate)
            self.assertEqual(original, reg.stamp(home))
            restored = self.root / "isolated"
            with zipfile.ZipFile(backup.path) as archive:
                archive.extractall(restored)
            self.assertEqual(reg.read(restored, strict=True, host_root=home), reg.read(home, strict=True))
            for name in (reg.GLOBAL, "state_5.sqlite"):
                with reg.reader(restored / name) as copy:
                    self.assertEqual(copy.execute("PRAGMA user_version").fetchone()[0], 9)

    def test_explicitly_pending_local_assignment_survives_in_the_project_view(self):
        _, home = self.machine_with_catalog(assigned=False)
        assignment = {fixtures.TID: {"projectId": "shared", "projectKind": "local"}}
        pending = {
            "local:" + str(home): {
                "version": 1,
                "projectsMigrated": True,
                "threadAssignmentsMigrated": False,
                "pendingThreadAssignmentIds": [fixtures.TID],
            }
        }
        for key, value in (
            ("thread-project-assignments", assignment),
            ("electron-owner-value:app-server-projects-migration-by-host:test-owner", pending),
        ):
            change(home / reg.GLOBAL, "INSERT INTO settings VALUES ('global',?,?)",
                   (key, json.dumps(value)))
        view = reg.read(home, strict=True)
        self.assertEqual(view.publication("Desktop").bindings, {fixtures.TID: "shared"})
        with contextlib.closing(sqlite3.connect(home / "state_5.sqlite")) as db:
            self.assertEqual(db.execute("SELECT project_id FROM threads").fetchone(), (None,))

    def test_explicitly_pending_unindexed_chat_does_not_invent_a_binding(self):
        _, home = self.machine_with_catalog(assigned=False)
        change(home / "state_5.sqlite", "DELETE FROM threads WHERE id=?", (fixtures.TID,))
        assignment = {fixtures.TID: {"projectId": "shared", "projectKind": "local"}}
        pending = {
            "local:" + str(home): {
                "version": 1,
                "projectsMigrated": True,
                "threadAssignmentsMigrated": False,
                "pendingThreadAssignmentIds": [fixtures.TID],
            }
        }
        for key, value in (
            ("thread-project-assignments", assignment),
            ("electron-owner-value:app-server-projects-migration-by-host:test-owner", pending),
        ):
            change(home / reg.GLOBAL, "INSERT INTO settings VALUES ('global',?,?)",
                   (key, json.dumps(value)))
        view = reg.read(home, strict=True)
        self.assertNotIn(fixtures.TID, view.seen)
        self.assertNotIn(fixtures.TID, view.publication("Desktop").bindings)
        self.assertEqual(view.pending_unindexed, {fixtures.TID})
        change(home / reg.GLOBAL, "DELETE FROM settings WHERE key LIKE 'electron-owner-value:%'")
        with self.assertRaises(FailSafeError):
            reg.read(home, strict=True)

    def test_preview_and_plan_rebuild_never_open_live_wal_shared_index(self):
        import os
        from codexsync import sqlite_audit

        cfg, home = self.machine_with_catalog("Laptop")
        database = home / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(database)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("UPDATE threads SET name = 'Committed in WAL'")
            writer.commit()
            contents = {
                suffix: database.with_name(database.name + suffix).read_bytes()
                for suffix in ("", "-wal", "-shm")
            }
        for suffix, payload in contents.items():
            database.with_name(database.name + suffix).write_bytes(payload)

        shared_index = database.with_name(database.name + "-shm")
        original = shared_index.stat()
        real_connect = sqlite_audit._read_only_connect

        def connect(path, timeout):
            if path.resolve() == database.resolve():
                # SQLite may update a live shared index during a read-only open.
                os.utime(shared_index, ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000))
            return real_connect(path, timeout)

        with patch.object(sqlite_audit, "_read_only_connect", side_effect=connect):
            plan = app.scan_session_transfer(cfg, source_machine="Laptop", target_machine="Desktop")
            fresh, _, _ = app._rebuild_transfer_plan(load_config(cfg), home, self.cloud, plan, None)
        self.assertFalse(plan.volatile)
        self.assertEqual(fresh.plan_id, plan.plan_id)
        self.assertEqual(shared_index.read_bytes(), contents["-shm"])
        self.assertEqual(shared_index.stat().st_mtime_ns, original.st_mtime_ns)

    def test_import_preview_cli_shows_empty_projects_and_does_not_create_folders(self):
        import io
        from codexsync import cli

        source_cfg, source_home = self.machine_with_catalog("Desktop")
        target_cfg, target_home = self.machine_with_catalog("Laptop", assigned=False)
        destination = self.root / "incoming-empty-project"
        change(source_home / "state_5.sqlite", "INSERT INTO projects VALUES ('empty', 'Empty', 1)")
        change(source_home / "state_5.sqlite", "INSERT INTO project_roots VALUES ('empty', ?, 0)",
               (str(destination),))
        global_db = source_home / reg.GLOBAL
        change(global_db, "INSERT OR REPLACE INTO settings VALUES ('global',?,?)",
               (reg.HOST_MAP, json.dumps({"local:" + str(source_home): {"shared": "Desktop", "empty": "empty"}})))
        self.desktop(source_home)
        self.publish(source_cfg)
        before = reg.stamp(target_home)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = cli.main(["-c", str(target_cfg), "projects", "import-preview",
                               "--source-machine", "Desktop", "--json"])
        self.assertEqual(status, 0)
        result = json.loads(output.getvalue())
        empty = next(item for item in result["projects"] if item["project_key"] == "empty")
        self.assertTrue(empty["create_project"])
        self.assertEqual(empty["roots"][0]["status"], "CREATE_DIRECTORY")
        self.assertFalse(destination.exists())
        self.assertEqual(before, reg.stamp(target_home))
