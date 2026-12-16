<p align="center">
  <img src="assets/brand/brand-mark.png" width="96" alt="CodexSync">
</p>

<h1 align="center">codexSync</h1>

<p align="center">
  Move your Codex work safely between personal machines — chats, project lists,
  configuration and local state — with guarded handoff, conflict handling,
  verified backups and recovery.
</p>

<p align="center">
  <a href="https://github.com/kroxiksut/codexSync/actions/workflows/ci.yml"><img src="https://github.com/kroxiksut/codexSync/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/kroxiksut/codexSync/releases"><img src="https://img.shields.io/github/v/release/kroxiksut/codexSync?include_prereleases&sort=semver" alt="Release"></a>
  <a href="https://hub.xerj.org/contributors/kroxiksut"><img src="https://hub.xerj.org/contributors/kroxiksut/badge.svg" alt="XERJ Corpus Hub contributor"></a>
  <img src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white" alt="Python 3.11 | 3.12 | 3.13 | 3.14">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platform: Windows | macOS | Linux">
  <img src="https://img.shields.io/badge/runtime%20dependencies-0-brightgreen" alt="Runtime dependencies: 0">
  <img src="https://img.shields.io/badge/GUI-PySide6%2C%20optional-41CD52?logo=qt&logoColor=white" alt="GUI: PySide6, optional">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--or--later-blue" alt="License: GPL-3.0-or-later"></a>
</p>

<p align="center">
  <b>English</b> · <a href="./README.ru.md">Русский</a> · <a href="./README.zh.md">中文</a>
</p>

> [!IMPORTANT]
> Validated in practice Windows → Windows only. Linux and macOS are
> experimental. On Linux, process detection has been watched against a live
> Codex and writes are open, but no handoff to or from Linux has been tried yet
> (Codex's own Linux app is a preview too). On macOS reads, diagnostics and
> plans work, and writes stay closed until the same has been done on a Mac —
> [a two-minute check helps](#have-a-mac).

<p align="center">
  <a href="docs/en/GUI.md"><img src="docs/screenshots/en/02-overview.png" width="85%" alt="The CodexSync window: overview"></a>
</p>

Codex keeps important working state on your machine. Putting `.codex` into
Dropbox, OneDrive or Syncthing is not enough: Codex may still be writing to it,
the same chat may be continued differently on two machines, and an interrupted
overwrite can destroy the very copy you needed. codexSync treats moving that
state as a guarded handoff, not as ordinary file synchronisation.

## What it does

- **Hands your work over between machines** — one click, or on its own when
  Codex closes: settings, chats and the project list go to the cloud folder, the next
  machine loads them, and each knows what the other handed off.
  → [Synchronisation](docs/en/SYNC.md#handing-work-over)
- **Carries chats and projects** — chat history, chat names and project
  bindings arrive where Codex looks for them, even when a project folder has
  another path on the other machine. A project's own files are not copied: a
  full sync compares the folders and says what is missing.
  SQLite projects and their chat assignments can be imported after review
  and confirmation on the receiving machine.
  → [Import projects](docs/en/PROJECTS.md#import-projects-with-the-sqlite-registry)
- **Never merges two histories** — every session branch is classified; a chat
  continued on both machines keeps one whole copy, by your rule or your choice,
  and the other is saved. → [Sessions](docs/en/SESSIONS.md)
- **Backs up before every overwrite** and recovers from an interrupted write —
  lock, journal, verified backup. → [Backups and recovery](docs/en/RECOVERY.md)
- **Checks Codex and puts it right** — when Codex does not start or does not
  show your chats, `codex check` says why and `codex repair` fixes what it can,
  whoever caused it. → [When Codex does not start](docs/en/RECOVERY.md#when-codex-does-not-start)
- **Guards the global state** with verified snapshots taken *while Codex runs*,
  written only outside `.codex`. → [Guardian](docs/en/GUARDIAN.md)
- **Can run on its own** — the handoff watcher, copies of `.codex` and periodic
  snapshots are ordinary tasks of your OS. → [Automation](docs/en/CONFIGURATION.md#automation)

Not a Codex client and not a real-time sync. It never terminates Codex by
force. A confirmed SQLite project import backs up the local Codex state
before registering projects and assigning chats.
See [the SQLite write rules](docs/en/README.md#what-it-does-not-do).

## Privacy and safety

- **Local-first.** codexSync has no service of its own: shared state goes only
  through the folder you choose.
- **Your sign-in never travels.** `auth.json` and other credential files are
  never copied, at any depth.
- **Your code travels by git, not by codexSync.** A project's files are never
  copied and a secret file in one is never opened; chats of the Codex extension
  in your IDE are in `~/.codex` and travel with the rest.
  → [Project folders](docs/en/PROJECTS.md#project-folders)
- **Writes only while Codex is closed.** When that cannot be determined, nothing
  is written. If you allow it, a sync asks Codex to quit first — never forcibly.
- **Nothing is replaced without a verified backup.** Ordinary sync writes
  use a recovery journal. Confirmed SQLite project imports update both
  catalogues in a single transaction.

Found a security or data-safety problem? See [SECURITY.md](./SECURITY.md).

## Install

**Windows, no Python needed:** download `codexsync-gui-…-windows-amd64.zip`
(or `…-arm64.zip`) from [Releases](https://github.com/kroxiksut/codexSync/releases),
unpack it and run `codexsync-gui.exe`. The same executable can also run CLI
subcommands. Windows 10 (1809) or later.
For local changes, [build the Windows executable from this checkout](docs/en/README.md#build-the-windows-executable).

**With Node.js**, on Windows or Linux:
`npm install -g @kroxut/codexsync` ([installing with npm](docs/en/README.md#install)).

**With Python 3.11+**, on Windows, macOS or Linux, use `--pre` to install the
0.2 alpha and `--upgrade` to replace an earlier installation. On macOS every
read and plan works, but writes are refused until the process detector is
proven there. On Linux it has been proven
([platforms](docs/en/README.md#platforms)). On Linux the system Python refuses
`pip install` (PEP 668): use `pipx` or a virtual environment — both, with
updating and removing, in [installing on Linux](docs/en/README.md#on-linux).

```powershell
python -m pip install --upgrade --pre "codexsync[gui]"    # the window and the command line
codexsync-gui                                       # on first launch, the window helps you create or open config.toml

python -m pip install --upgrade --pre codexsync           # the command line only, no dependencies
codexsync init-config --output config.toml
codexsync -c config.toml doctor
```

For the stable 0.1 CLI, use `python -m pip install --upgrade "codexsync<0.2"`.

From source, and the first run step by step:
[installing and getting started](docs/en/README.md#install).

## Documentation

| | |
|---|---|
| [Overview](docs/en/README.md) | How it works, install, first run, design principles, platforms |
| [The window](docs/en/GUI.md) | All thirteen screens with screenshots |
| [Command line](docs/en/CLI.md) | Every command, global options, exit codes |
| [Configuration](docs/en/CONFIGURATION.md) | `config.toml` section by section, automation |
| [Synchronisation](docs/en/SYNC.md) | `plan` and `sync`: comparison, conflicts, direction, deletions |
| [Guardian](docs/en/GUARDIAN.md) | Snapshots of the global state, quarantine, restore, a new baseline |
| [Sessions](docs/en/SESSIONS.md) | Session branches across machines, working set, mirror, index |
| [Projects and chats](docs/en/PROJECTS.md) | Chat bindings, repair after a handoff, moving a project |
| [Backups and recovery](docs/en/RECOVERY.md) | Backups, restore, interrupted mutations, when Codex does not start |

Every page in one place: [docs/](docs/README.md). For contributors:
[developer documents](docs/dev/README.md). Release notes:
[CHANGELOG.md](./CHANGELOG.md). What comes next: [ROADMAP.md](./ROADMAP.md).

## Status

**0.2.0a2** is the version of this checkout. It includes confirmed
SQLite project import in the window and CLI. The upstream 0.2 alpha introduced
the window and packages for Linux and npm. If you use Codex on
two or more machines, please [tell us](https://github.com/kroxiksut/codexSync/issues/new/choose)
what happened. Data the 0.2 alpha wrote stays readable.

### Have a Mac?

Writes stay closed on macOS until someone has watched the process check work
against a real Codex on a Mac. That is the first thing we need, and it is small:
one Terminal command that only reads the list of running programs. It needs no
config, does not touch `~/.codex`, writes nothing — not even a log file — and
prints no path or command line, so its output can be pasted as it is:

```sh
codexsync codex processes
```

It shows what the safety check would act on: each matching program by process
id, parent id and short name, and which rule matched it — a name, or the
`ChatGPT.app/Contents/MacOS/` marker for the desktop app. On a Mac the check
reads `UNKNOWN` until it is proven; the line under it says what it would read
if it were trusted. This needs codexSync 0.2.0 or later. Without installing
anything, this shows the raw list instead (paths may contain your user name):

```sh
ps -A -o pid=,ppid=,comm= | grep -i -E 'codex|chatgpt'
```

Please run it:

1. with Codex fully quit (⌘Q, not only the window closed);
2. with Codex open;
3. while a chat is running a command (ask it to run `sleep 60`);
4. right after quitting Codex while that command still runs, and again
   10 seconds later.

Do this with each Codex client you use — the desktop app (now named ChatGPT),
the `codex` command line, the extension in VS Code or Cursor — and
[send the output](https://github.com/kroxiksut/codexSync/issues/new?template=macos_process_check.yml)
with your macOS version and the app or CLI version. A full handoff between a Mac and another
machine is the next step, once writes are open there.

**Upgrading from 0.1.** codexSync 0.2 recognises configurations created by 0.1
and upgrades them in place, from the window or with `config check` and
`config upgrade`: a few 0.1 values are refused by every command that writes,
and the upgrade shows each change before making it. Existing state is kept, and
the previous configuration is preserved in `config-history/`.
→ [Upgrading a config](docs/en/CONFIGURATION.md#upgrading-a-config-from-an-earlier-version)

A few runtime behaviours are deliberately left unused
until a controlled experiment records them — see
[what is not proven yet](docs/en/README.md#what-is-not-proven-yet).

## License

Open source under `GPL-3.0-or-later` ([LICENSE](./LICENSE)). Contributions are
accepted under the same licence, with nothing extra to sign; see
[CONTRIBUTING.md](./CONTRIBUTING.md).
