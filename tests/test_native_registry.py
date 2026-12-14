"""Regression cases for a stale Electron JSON file next to the SQLite catalogue."""

import json
import sqlite3
from contextlib import closing

from codexsync.app import path_rules, run_handoff, scan_chats, sync_projects
from codexsync.config import load_config
from codexsync.exceptions import ConfigError, FailSafeError
from codexsync.path_mapping import apply_path_mapping
from codexsync.project_sync import read_board
from codexsync.runtime import _is_semantic_owned

try:
    from tests.test_handoff import _Workspace
except ImportError:
    from test_handoff import _Workspace

TID = "33333333-3333-3333-3333-333333333333"
KEY = "app-server-project-id-by-legacy-project-id-by-host"
HERE = r"C:\Data\Downloads\full-backup"
THERE = r"C:\Users\Example\Data\Downloads\full-backup"


class NativeTests(_Workspace):
    def pc(self, name, extra, assigned=True):
        cfg, root = self.machine(name, conflict_policy="manual_abort")
        roots = [
            r"C:\OneDrive\Thesis" + chr(92) + name
            for name in (
                "06 Project",
                "02 Guidelines",
                "07 Literature",
                "05 Thesis",
                "03 Additional rules",
            )
        ]
        roots.insert(2, extra)
        with closing(sqlite3.connect(root / ".codex-global-state.sqlite")) as db:
            db.execute(
                "CREATE TABLE settings(scope TEXT,key TEXT,value TEXT,PRIMARY KEY(scope,key)) WITHOUT ROWID"
            )
            db.execute(
                "INSERT INTO settings VALUES ('global',?,?)",
                (KEY, json.dumps({"local:" + str(root): {"shared": name}})),
            )
            db.execute("INSERT INTO settings VALUES ('global','local-projects','{}')")
            db.commit()
        self.write(root / ".codex-global-state.json", "{}")
        p = self.session(root, TID)
        with closing(sqlite3.connect(root / "state_5.sqlite")) as db:
            db.executescript("""CREATE TABLE projects(id TEXT PRIMARY KEY,name TEXT,position INTEGER);
                CREATE TABLE project_roots(project_id TEXT,path TEXT,position INTEGER);
                CREATE TABLE project_idempotency_keys(key TEXT PRIMARY KEY,project_id TEXT);
                CREATE TABLE threads(id TEXT PRIMARY KEY,rollout_path TEXT,archived INTEGER,project_id TEXT);""")
            db.execute("INSERT INTO projects VALUES (?,'06 Project',0)", (name,))
            db.executemany(
                "INSERT INTO project_roots VALUES (?,?,?)", [(name, r, i) for i, r in enumerate(roots)]
            )
            db.execute("INSERT INTO threads VALUES (?,?,0,?)", (TID, str(p), name if assigned else None))
            db.commit()
        return cfg, root

    def publish(self, cfg):
        plan = sync_projects(cfg).plan
        return sync_projects(cfg, confirm_plan=plan.plan_id)

    def test_sqlite_wins_over_stale_json_and_empty_legacy_map(self):
        cfg, root = self.pc("Desktop", HERE)
        d = scan_chats(cfg)
        self.assertIn("shared", d.projects)
        self.assertEqual(d.chats[0].project_id, "shared")
        self.assertIn(HERE, d.projects["shared"].roots)
        self.assertEqual((root / ".codex-global-state.json").read_bytes(), b"{}")

    def test_metadata_is_never_an_ordinary_sync_target(self):
        for suffix in ("", "-wal", "-shm", "-journal"):
            self.assertTrue(_is_semantic_owned(".codex-global-state.sqlite" + suffix))

    def test_bidirectional_and_no_blind_reassignment(self):
        a, pa = self.pc("Laptop", THERE)
        b, pb = self.pc("Desktop", HERE, False)
        files = [p for d in (pa, pb) for p in d.iterdir() if p.is_file()]
        before = {p: p.read_bytes() for p in files}
        self.publish(a)
        preview = sync_projects(b)
        self.assertIn(TID, str(preview.native_notes))
        self.assertFalse(preview.plan.writes)
        self.publish(b)
        for cfg, source, target, old, new in [
            (b, "Laptop", "Desktop", THERE, HERE),
            (a, "Desktop", "Laptop", HERE, THERE),
        ]:
            mapped = apply_path_mapping(
                old + r"\src",
                source_machine=source,
                target_machine=target,
                rules=path_rules(load_config(cfg)),
            )
            self.assertEqual(mapped.target_path, new + r"\src")
        self.assertEqual(before, {p: p.read_bytes() for p in files})
        self.assertEqual(read_board(preview.root).own("Laptop").bindings, {TID: "shared"})
        self.assertFalse(self.publish(b).published)

    def test_unknown_schema_cannot_fall_back_to_stale_json(self):
        cfg, root = self.pc("Desktop", HERE)
        with closing(sqlite3.connect(root / "state_5.sqlite")) as db:
            db.execute("DROP TABLE project_roots")
        with self.assertRaises(FailSafeError):
            self.publish(cfg)

    def test_changed_catalogue_invalidates_plan(self):
        cfg, root = self.pc("Desktop", HERE)
        plan = sync_projects(cfg).plan
        with closing(sqlite3.connect(root / "state_5.sqlite")) as db:
            db.execute("UPDATE projects SET name='Changed'")
            db.commit()
        with self.assertRaises(ConfigError):
            sync_projects(cfg, confirm_plan=plan.plan_id)

    def test_new_chat_and_return_continuation_keep_both_project_ids(self):
        a, pa = self.pc("Laptop", THERE)
        b, pb = self.pc("Desktop", HERE)
        new = "44444444-4444-4444-4444-444444444444"
        created = self.session(pa, new)
        run_handoff(a)
        run_handoff(b)
        self.assertEqual((pb / created.relative_to(pa)).read_bytes(), created.read_bytes())
        continued = self.session(pb, TID, records=3)
        run_handoff(b)
        run_handoff(a)
        self.assertEqual((pa / continued.relative_to(pb)).read_bytes(), continued.read_bytes())
        for d in (pa, pb):
            with closing(sqlite3.connect(d / "state_5.sqlite")) as db:
                self.assertEqual(
                    db.execute("SELECT project_id FROM threads WHERE id=?", (TID,)).fetchone()[0],
                    d.parent.name,
                )

    def test_import_key_fallback_and_foreign_host_do_not_override_local_id(self):
        cfg, root = self.pc("Desktop", HERE)
        with closing(sqlite3.connect(root / ".codex-global-state.sqlite")) as db:
            db.execute(
                "UPDATE settings SET value=? WHERE key=?",
                (json.dumps({"local:/elsewhere": {"other": "Desktop"}}), KEY),
            )
            db.commit()
        with closing(sqlite3.connect(root / "state_5.sqlite")) as db:
            db.execute("INSERT INTO project_idempotency_keys VALUES ('shared','Desktop')")
            db.commit()
        self.assertEqual(scan_chats(cfg).chats[0].project_id, "shared")

    def test_native_sqlite_is_read_even_when_json_is_gone_and_wal_is_live(self):
        cfg, root = self.pc("Desktop", HERE)
        (root / ".codex-global-state.json").unlink()
        with closing(sqlite3.connect(root / "state_5.sqlite")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE projects SET name='WAL only'")
            db.commit()
            self.assertEqual(scan_chats(cfg).projects["shared"].name, "WAL only")

    def test_missing_table_stops_full_handoff_before_mirror_changes(self):
        cfg, root = self.pc("Desktop", HERE)
        with closing(sqlite3.connect(root / "state_5.sqlite")) as db:
            db.execute("DROP TABLE projects")
        with self.assertRaises(FailSafeError):
            run_handoff(cfg)
        self.assertFalse(any(f.is_file() for f in self.cloud.rglob("*")))

    def test_no_legacy_repair_even_when_json_exists(self):
        from codexsync.app import scan_repair_projects

        cfg, _root = self.pc("Desktop", HERE)
        with self.assertRaises(FailSafeError):
            scan_repair_projects(cfg, source_machine="Laptop", target_machine="Desktop")

    def test_disagreeing_histories_remain_intact(self):
        from codexsync.exceptions import ChatDecisionsNeeded

        a, pa = self.pc("Laptop", THERE)
        b, pb = self.pc("Desktop", HERE)
        run_handoff(a)
        run_handoff(b)
        s = self.session(pa, TID, records=2)
        t = self.session(pb, TID, records=2)
        t.write_bytes(t.read_bytes().replace(b'"n": 1', b'"n": 8'))
        before = (s.read_bytes(), t.read_bytes())
        self.assertNotEqual(*before)
        run_handoff(a)
        with self.assertRaises(ChatDecisionsNeeded):
            run_handoff(b)
        self.assertEqual((s.read_bytes(), t.read_bytes()), before)

    def test_strict_profile_does_not_fall_back_to_json_if_marker_disappears(self):
        cfg, root = self.pc("Desktop", HERE)
        cfg.write_text(cfg.read_text().replace("[sync]", "[sync]\nrequire_sqlite_registry = true"))
        (root / ".codex-global-state.sqlite").unlink()
        with self.assertRaisesRegex(ConfigError, "require_sqlite_registry"):
            sync_projects(cfg)
