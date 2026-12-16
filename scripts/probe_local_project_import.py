"""Exercise the local project protocol using only synthetic profiles."""
import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from codexsync import native_registry as native
from codexsync.exceptions import FailSafeError
from codexsync.project_import import build_import_preview

root: Path
executable: Path
ids = ["01000000-0000-7000-8000-000000000001", "01000000-0000-7000-8000-000000000002"]


class ProtocolError(RuntimeError):
    pass


class Server:
    def __init__(self, profile, cwd, experimental=True):
        self.profile = profile
        self.cwd = cwd
        self.experimental = experimental

    def __enter__(self):
        home_env = self.profile.parent / "identity"
        identity = {k: str(home_env / k) for k in ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME")}
        for value in identity.values():
            Path(value).mkdir(parents=True, exist_ok=True)
        allowed = ("PATH", "SystemRoot", "WINDIR", "ComSpec", "PATHEXT", "SYSTEMDRIVE", "OS", "NUMBER_OF_PROCESSORS")
        env = {k: os.environ[k] for k in allowed if k in os.environ}
        env.update(identity, HOME=identity["USERPROFILE"], CODEX_HOME=str(self.profile))
        env["RUST_LOG"] = "warn"
        self.log = (self.profile.parent / "app-server.stderr").open("a", encoding="utf-8")
        self.proc = subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://"],
            cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.log, text=True, encoding="utf-8", bufsize=1,
        )
        self.responses = queue.Queue()
        def pump():
            for line in self.proc.stdout:
                self.responses.put(line)
            self.responses.put(None)
        threading.Thread(target=pump, daemon=True).start()
        self.id = 0
        try:
            self.identity = self.request("initialize", {
                "clientInfo": {"name": "codexsync_probe", "version": "0.1.0"},
                "capabilities": {"experimentalApi": self.experimental},
            })
            self.send({"method": "initialized"})
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise
        return self

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params):
        self.id += 1
        self.send({"id": self.id, "method": method, "params": params})
        deadline = time.monotonic() + 15
        try:
            while True:
                line = self.responses.get(timeout=max(0, deadline - time.monotonic()))
                if line is None:
                    raise ProtocolError(f"{method}: server ended ({self.proc.poll()})")
                message = json.loads(line)
                if message.get("id") != self.id:
                    continue
                if "error" in message:
                    error = message["error"]
                    raise ProtocolError(f"{method}: {error.get('code')} {error.get('message')}")
                return message["result"]
        except queue.Empty as exc:
            raise ProtocolError(f"{method}: server did not respond") from exc

    def __exit__(self, *exc):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        finally:
            self.log.close()


def setup(name):
    machine = root / name
    home = machine / "codex"
    home.mkdir(parents=True)
    (home / "config.toml").write_text(
        '''model = "probe-model"
model_provider = "probe"
[model_providers.probe]
name = "Offline probe"
base_url = "http://127.0.0.1:1/v1"
wire_api = "responses"
''', encoding="utf-8"
    )
    paths = [machine / f"project-root-{n}" for n in (1, 2)]
    for path in paths:
        path.mkdir()
    return home, paths


def synthetic_files(profile, cwd):
    day = profile / "sessions" / "2026" / "12" / "15"
    day.mkdir(parents=True)
    stamp = "2026-12-15T00:00:00.000Z"
    result = []
    for i, tid in enumerate(ids, 1):
        rollout = day / f"rollout-2026-12-15T00-00-0{i}-{tid}.jsonl"
        marker = f"synthetic-history-{i}"
        lines = [
            {"type": "session_meta", "payload": {
                "id": tid, "timestamp": stamp, "cwd": str(cwd), "originator": "codex_cli_rs",
                "cli_version": "0.177.4", "source": "cli", "model_provider": "probe"
            }},
            {"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": marker}]
            }},
            {"type": "event_msg", "payload": {"type": "user_message", "message": marker}},
        ]
        rollout.write_text("".join(json.dumps(dict(line, timestamp=stamp)) + "\n" for line in lines), encoding="utf-8")
        result.append(rollout)
    return result


def import_project(server, paths, name="Synthetic Project", threads=ids):
    return server.request("project/import", {
        "idempotencyKey": "codexsync-probe:" + name,
        "name": name, "roots": [{"path": str(path)} for path in paths], "threads": threads,
        "metadata": {"source": "codexsync-probe"},
    })["project"]


def verify(server, project, thread_ids, *, archived=False):
    assigned = server.request("thread/list", {
        "projectId": project["id"], "currentAccountOnly": False,
        "useStateDbOnly": True, "archived": archived,
    })["data"]
    result = {(row["id"], row.get("projectId")) for row in assigned}
    print("listed assignments", sorted(result), flush=True)
    assert result == {(tid, project["id"]) for tid in thread_ids}, result


def run_transfer_probe():
    src, src_roots = setup("source")
    dst, dst_roots = setup("destination")
    files = synthetic_files(src, src_roots[0])
    print("fixture directory", root, flush=True)
    with Server(src, src_roots[0]) as server:
        print("initialized", server.identity.get("userAgent"), flush=True)
        for tid in ids:
            row = server.request("thread/read", {"threadId": tid, "includeTurns": True})["thread"]
            assert row["id"] == tid
        source_project = import_project(server, src_roots)
        verify(server, source_project, ids)
    for path in files:
        dest = dst / path.relative_to(src)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
    with Server(dst, dst_roots[0]) as server:
        assert server.request("project/list", {})["data"] == []
        project = import_project(server, dst_roots)
        print("imported target roots", project["roots"], flush=True)
        assert [x["path"] for x in project["roots"]] == list(map(str, dst_roots))
        assert source_project["id"] != project["id"]
        verify(server, project, ids)
        assert import_project(server, dst_roots)["id"] == project["id"]
        empty = import_project(server, dst_roots[1:], "Empty project", [])
        verify(server, empty, [])
        assert len(server.request("project/list", {})["data"]) == 2
        for i, tid in enumerate(ids, 1):
            row = server.request("thread/read", {"threadId": tid, "includeTurns": True})["thread"]
            assert row["id"] == tid
            assert f"synthetic-history-{i}" in json.dumps(row["turns"])
        print("history retained, idempotent retry, and empty project passed", flush=True)
    with Server(dst, dst_roots[0]) as server:
        verify(server, project, ids)
        verify(server, empty, [])
        print("persisted after restart", flush=True)



def run_confirmation_probe():
    destination, roots = setup("confirmation")
    targets = [roots[0], roots[1] / "missing" / "approved"]
    synthetic_files(destination, roots[0])
    published = native.View(
        {"test": {"id": "test", "name": "Confirmed project", "rootPaths": [str(p) for p in targets]}},
        dict.fromkeys(ids, "test"), set(ids), {},
    ).publication("Source")

    def preview(thread_ids):
        return build_import_preview(
            "Destination", native.View({}, {}, set(ids), {}), published,
            lambda peer, path: path, usable_histories=set(thread_ids),
            protected_roots=(destination,),
        )

    def apply(server, thread_ids, confirmation):
        plan = preview(thread_ids)
        if plan.plan_id != confirmation:
            return None
        item = plan.projects[0]
        if not item.ready:
            raise AssertionError("The synthetic plan is not ready")
        for entry in item.roots:
            path = Path(entry.destination)
            assert path.resolve().is_relative_to(destination.parent)
            if entry.status == "CREATE_DIRECTORY":
                path.mkdir(parents=True)
            else:
                assert entry.status == "EXISTS"
        return import_project(server, targets, item.name, thread_ids)

    with Server(destination, roots[0]) as server:
        expected = preview(ids)
        assert [entry.status for entry in expected.projects[0].roots] == ["EXISTS", "CREATE_DIRECTORY"]
        assert apply(server, ids, None) is None
        assert apply(server, ids[:1], expected.plan_id) is None
        assert not targets[1].exists()
        assert server.request("project/list", {})["data"] == []
        assert not server.request("thread/read", {"threadId": ids[0]})["thread"].get("projectId")
        print("Declined and changed plans left folders, projects and assignments untouched.")
        imported = apply(server, ids, expected.plan_id)
        assert targets[1].is_dir()
        verify(server, imported, ids)
        print("Confirmed plan created exactly the proposed directory and assigned both chats.")


def run_archived_and_late_probe():
    destination, roots = setup("late-and-archived")
    _, late = synthetic_files(destination, roots[0])
    archived = destination / "archived_sessions"
    archived.mkdir()
    late_archived = archived / late.name
    staging = destination.parent / "waiting"
    late.rename(staging)

    with Server(destination, roots[0]) as server:
        try:
            import_project(server, roots, "Invalid import", ids)
        except ProtocolError as exc:
            assert "thread not found" in str(exc)
        else:
            raise AssertionError("A missing history did not block the fixture import")
        assert not server.request("project/list", {})["data"]
        row = server.request("thread/read", {"threadId": ids[0]})["thread"]
        assert not row.get("projectId")
        project = import_project(server, roots, "Late arrival", ids[:1])

    staging.rename(late_archived)
    original_bytes = late_archived.read_bytes()
    with Server(destination, roots[0]) as server:
        assert import_project(server, roots, "Late arrival", ids)["id"] == project["id"]
        row = server.request("thread/read", {"threadId": ids[1]})["thread"]
        assert not row.get("projectId")
        response = server.request("thread/metadata/update", {
            "threadId": ids[1], "projectId": project["id"],
        })
        assert response["thread"]["projectId"] == project["id"]
        verify(server, project, ids[:1])
        verify(server, project, ids[1:], archived=True)
    assert late_archived.read_bytes() == original_bytes
    print("A missing chat left no partial import. A late archived chat kept its history and archive status.")


def run_desktop_catalogue_probe():
    """Model the two catalogues of an existing strict profile."""
    destination, roots = setup("desktop-catalogue")
    with Server(destination, roots[0]) as server:
        assert server.request("project/list", {})["data"] == []

    # This database is a synthetic fixture. The installed desktop client
    # is the only supported way to change real desktop project records.
    db = sqlite3.connect(destination / native.GLOBAL)
    try:
        db.execute("CREATE TABLE settings (scope TEXT, key TEXT, value TEXT, PRIMARY KEY(scope,key))")
        db.executemany("INSERT INTO settings VALUES ('global',?,?)", [
            ("local-projects", "{}"), ("project-order", "[]"),
        ])
        db.commit()
    finally:
        db.close()
    assert not native.read(destination, strict=True).projects
    with Server(destination, roots[0]) as server:
        imported = import_project(server, roots, "API only", [])
        assert server.request("project/read", {"projectId": imported["id"]})["project"]["id"] == imported["id"]
    try:
        native.read(destination, strict=True)
    except FailSafeError as exc:
        assert "desktop local-projects differs" in str(exc)
        print("API-only import left the synthetic desktop catalogue out of sync.")
    else:
        raise AssertionError("The strict reader accepted a backend-only project")


def run_paired_import_probe():
    from uuid import uuid4
    from codexsync.desktop_import import commit
    from codexsync.project_import import ImportChat, ImportProject, ImportRoot

    home, roots = setup("paired-import")
    files = synthetic_files(home, roots[0])
    histories = [file.read_bytes() for file in files]
    with Server(home, roots[0]) as server:
        for tid in ids:
            server.request("thread/read", {"threadId": tid, "includeTurns": True})
    db = sqlite3.connect(home / native.GLOBAL)
    try:
        db.execute("CREATE TABLE settings(scope TEXT,key TEXT,value TEXT,PRIMARY KEY(scope,key)) WITHOUT ROWID")
        db.execute("INSERT INTO settings VALUES ('electron-owner-atoms:test','unified-sidebar-project-order-v1','[]')")
        db.commit()
    finally:
        db.close()
    items = [
        ImportProject(str(uuid4()), name, True, (ImportRoot(str(path), str(path), "EXISTS"),),
                      tuple(ImportChat(tid, "READY") for tid in chats), ())
        for name, path, chats in [("Populated", roots[0], ids), ("Empty", roots[1], [])]
    ]
    commit(home, items, lambda: None, native.stamp(home))
    view = native.read(home, strict=True)
    with Server(home, roots[0]) as server:
        projects = server.request("project/list", {})["data"]
        assert {p["name"] for p in projects} == {"Populated", "Empty"}
        for project in projects:
            verify(server, project, ids if project["name"] == "Populated" else [])
    assert native.read(home, strict=True) == view
    assert histories == [file.read_bytes() for file in files]
    print("Paired import survived App Server restart with original histories.")


def main():
    global root, executable
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path, help="Local Codex CLI executable (default: from PATH)")
    args = parser.parse_args()
    command = args.codex or shutil.which("codex")
    if not command:
        parser.error("Codex CLI not found")
    executable = Path(command).resolve(strict=True)
    scratch = REPO / ".tmp-tests"
    scratch.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(dir=scratch, prefix="app-server-probe-"))
    run_transfer_probe()
    run_confirmation_probe()
    run_archived_and_late_probe()
    run_desktop_catalogue_probe()
    run_paired_import_probe()


if __name__ == "__main__":
    main()
