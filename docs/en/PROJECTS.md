# Projects and chats

**English** · [Русский](../ru/PROJECTS.md) · [中文](../zh/PROJECTS.md)

[← Documentation](README.md)

A Codex project is a folder (its *root*) plus the chats that belong to it. After a
machine handoff or a folder move, the paths no longer agree and chats silently
stop appearing under their project. This page covers finding them, pinning them,
repairing a handoff and moving a project's files. In the window these are the
[Chat bindings](GUI.md#chat-bindings) and [Projects](GUI.md#projects) screens.

> [!NOTE]
> With the strict SQLite registry profile, new projects and chat assignments
> require a [confirmed import](#import-projects-with-the-sqlite-registry).
> Ordinary sync publishes and compares the SQLite project catalogues.

## Chats

`chats tree` prints the projects with their chats underneath, and the chats that
belong to no project at the end. `chats list` is the same information, filtered.
Both read only and run while Codex is open.

```powershell
codexsync -c config.toml chats tree
codexsync -c config.toml chats list --text "parser" --limit 20
codexsync -c config.toml chats list --project none
```

`chats list` also takes `--association`, `--since`/`--until`, `--sub-threads`
(threads agents spawned are hidden by default) and `--json`.

Each row says *why* the chat sits where it does, and the three reasons behave
differently:

| Marker | Association | Meaning |
|---|---|---|
| `pinned` | `BOUND` | An explicit `thread-project-assignments` entry. Follows the project if its path changes. |
| `by path` | `DERIVED` | No entry; the chat's recorded folder falls under the project root. Moving the project leaves it behind. |
| `by rule!` | `DERIVED_VIA_MAPPING` | The folder names *another machine's* path, and only a `[[path_mappings]]` rule connects it to a project here. Codex does not read those rules, so it shows this chat under no project at all. |

The last one is what a machine handoff produces: the project lives under `C:` on
the laptop while every chat that came from the desktop still records `D:`. List
exactly those:

```powershell
codexsync -c config.toml chats list --source-machine desktop --target-machine laptop --association DERIVED_VIA_MAPPING
```

## Moving chats to a project

Moving is a preview first. `chats move` writes nothing until you repeat it with
the plan id it printed, and Codex must be closed for the write:

```powershell
codexsync -c config.toml chats move --chat 3f9c2e71 --to Atlas
codexsync -c config.toml chats move --chat 3f9c2e71 --to Atlas --confirm <plan-id>
```

- There is no plan file: the id covers the decisions *and* the exact bytes of the
  state they were read from, so it stops matching the moment anything changes.
- The write is one binding per chat, in the shape the detected schema uses,
  behind the same envelope as every other write: verified full backup first,
  process re-checked immediately before the replace, and a verified rollback if
  anything afterwards fails.
- `--dry-run` runs every check and writes nothing.

## Import projects with the SQLite registry

Use the [strict SQLite settings and a local state backup folder](CONFIGURATION.md#sqlite-project-import).

1. Close Codex Desktop on the source computer and select **Synchronise**.
   Wait for the shared folder to finish syncing.
2. With Codex Desktop closed on the receiving computer, select **Synchronise**
   in CodexSync. Open **Import projects** from the sync result or the **Projects**
   page. Choose the source computer and review the local destination paths.
3. If a chat shows **Waiting for Codex to index**, select **Codex's chat list**.
   Choose **Prepare a chat-list rebuild**, then **Ask Codex to rebuild**.
   Start Codex Desktop and wait for the chats to appear.
4. Close Codex Desktop, return to **Projects → Import projects** and select
   **Refresh**. Select the ready projects and choose **Import selected**.
   CodexSync verifies a local backup before writing. It creates any approved
   missing folders as empty directories.
5. Open Codex Desktop and check the projects and chats in its sidebar.
   The import also supports empty projects. Use **Later** to defer a project
   and reopen the proposal from **Projects** when you are ready.

The terminal CLI offers the same workflow through `projects import --source-machine <peer>`.
Use `--dry-run` to review it. If a chat is waiting for indexing, run
`sessions catalogue` with Codex closed and follow its confirmation instructions.
Start Codex to rebuild the list, then close it and run the import again.
Projects already removed locally stay blocked in the SQLite import preview.
Projects may share a source folder. The preview flags ambiguous mappings
that send different source folders to one destination.

## Projects between machines

The following workflow applies to the JSON registry.

Codex's sidebar — the projects, their order, which are pinned, and which chats
an explicit binding puts under a project — is part of `.codex-global-state.json`.
That file also holds things that belong to one machine (window position,
remote-control ids, migration markers), so it is never copied whole. Instead
each full sync carries the **project part** of it:

- every machine publishes its project list into the `projects` folder beside
  `state.manifest_file` (one self-verifying file per machine, written only by
  that machine);
- the next machine **merges** it in: a project is matched by id, then by its
  folder (through [`[[path_mappings]]`](CONFIGURATION.md#path_mappings)); one
  this machine lacks is added exactly as Codex wrote it on the other machine;
- **a merge removes nothing** — a project only this machine has stays where it was
  (a project removed in Codex is the one exception, [below](#a-project-removed-in-codex));
- for projects both machines have, the other machine's pins, order and chat
  bindings win, but only from a list this machine has not taken yet, so an
  unchanged list is never applied again over a change made here since;
- a project whose folder does not exist on this machine is still added, with
  its chats (`D-034`, below);
- the sidebar's **sections** travel the same way: a section, its name, the
  projects and single chats in it and their order; an item the other machine
  put into a section leaves any other section here, and a section is never
  removed (`D-036`).

It runs as part of `handoff sync` and of **Synchronise** in the window. By hand:

```powershell
codexsync -c config.toml projects sync                        # preview: what would be added, plan id
codexsync -c config.toml projects sync --confirm-plan <id>    # Codex closed: merge, then publish this machine's list
```

The write goes through the same envelope as every other change to the global
state: Codex closed, a verified backup first, and a rollback through
[`recover`](RECOVERY.md#interrupted-mutations) if anything fails. This
workflow applies to the JSON registry.

### A project removed in Codex

A project you remove from Codex's list on one machine is not brought back by
the next sync (`D-039`). What happens next is the setting
[`[sync] removed_projects`](CONFIGURATION.md#sections) (Settings → Sync):

- `ask` (default) — the project stays removed here and is kept on the other
  machines. The sync says so, and you answer once: **on purpose** — the other
  machines remove it too on their next sync; **by mistake** — the next sync
  here puts it back from them;
- `remove` — every removal here is on purpose, without a question;
- `bring_back` — every removal here is a mistake: the next sync puts it back.

```powershell
codexsync -c config.toml projects removed                        # removals here (waiting) and elsewhere
codexsync -c config.toml projects removed --everywhere <project> # on purpose: removed on the other machines too
codexsync -c config.toml projects removed --bring-back <project> # by mistake: the next sync puts it back
```

In the window this is **Projects → Projects removed in Codex**. A machine
that follows a removal takes the project out of Codex's list with its chat
bindings, pins and sidebar entries, once: a project you make again later for
that folder stays, and travels like any new one. Folders and chats are never
deleted. Guardian sees the removal as a drop on each machine, so
[accept it there](GUARDIAN.md) as you would any drop you made yourself.

### On another operating system

A project's folder is rarely at the same path on Windows, Linux and macOS
(`D:\Projects\atlas`, `/opt/atlas`, `/Users/you/code/atlas`). codexSync asks
once where it is and remembers the answer (`D-033`). Until then the project
still comes along (`D-034`):

- a project with no folder here is carried **with its chats**, which can be
  read; nothing warns about it, since a project you do not work on here is
  the usual case. If its folder is written the other system's way and no rule
  places it, it keeps that machine's path as it is (Codex shows such a
  project and opens its chats);
- to work on its files — or to continue one of its chats — here, give it a
  folder; the next synchronisation moves the project there. Until then Codex
  opens its chats to read, but a chat continued there would run in a folder
  that does not exist. Answer in the window (**Projects → Other machines' projects on this one →
  Choose its folder here…**) or in the console:

```powershell
codexsync -c config.toml projects places                                  # projects without a folder here, with suggestions
codexsync -c config.toml projects place atlas --path /opt/atlas           # it is here
codexsync -c config.toml projects place old-tool --skip                   # do not carry it here
codexsync -c config.toml projects place atlas --forget                    # forget the answer
```

- the answer is kept in the `path-places` folder beside `state.manifest_file`,
  not in `config.toml`, and serves **every direction and every machine**: the
  other machine reads it backwards, and two machines that each placed the same
  folder of a third map onto each other. When both ends end in the project's
  folder name, the folder above is learned too (`D:\Projects` is `/opt`), so
  the other projects from that folder need no question (`--only-this` turns
  that off). A project both machines hold under different folders is such a
  pair by itself;
- the next sync adds the project there, and moves a project carried earlier
  with a folder that does not exist here, once its new folder does; a folder
  chosen here is never moved;
- chats follow: Codex puts most chats under a project by their folder alone,
  so a chat with no binding is bound to the project whose folder held it on
  the machine it came from. A chat with a binding is never touched, and
  neither is one Codex shows without a project on either machine: it stays a
  plain chat until you put it in a project, even when its folder is the
  project's folder;
- two different folders of one machine that the rules send to **one** folder
  here are left alone, both of them, and so are their chats — merging them
  would put the chats of one project into the other.

Suggestions — a folder of the same name beside a project already placed — are
offered, never chosen. Whether paths differ by case follows the machine: macOS
writes paths like Linux but ignores case, as Windows does.

### Project folders

Chats and the project list travel; the project's own files do not — they are in
git, in a cloud folder, or only on one disk. A chat continued against an older
copy of the code works on the wrong files, so every full sync also compares the
project folders (`D-026`). Each machine publishes what its folders hold into
`project-files` beside the manifest: for a git folder the commit, the branch and
whether changes were left uncommitted; for any other folder every file with
its size and SHA-256 (tool folders such as `node_modules` or `.venv` left out;
files over 100 MB by size and time). Only files whose size or time moved are
read again — the hashes are cached on each machine, outside the workspace. With
each project goes the last time one of its chats changed there. The next
machine compares every project — anything may change a folder — and says,
projects whose chats went on elsewhere first:

- the last commit from the other machine is not here — pull it;
- both machines committed different work — merge it;
- the other machine left changes uncommitted that are not here;
- a plain folder has files that changed later on the other machine, files only
  it has, or files it deleted that are still here — `projects files` lists them;
- the folder does not exist here, or exists here and not there.

Folders and files come and go at any time, so nothing is taken from an earlier
check: every check reads the folders afresh and publishes this machine's side —
a full sync, `projects files`, and the window on **every start**, which is how a
machine that has not synced yet still tells the others what it holds. A file
deleted on a machine is remembered in its publication for 90 days, so the next
machine can tell "deleted there" from "added here".

Files that look like secrets — `.env` and `.env.*`, `*.pem`, `*.key`, `*.p12`,
`*.pfx`, SSH private keys and the credential files codexSync never copies — are
listed **without their SHA-256** by default: name, size and change time, and the
file is never opened (`D-038`). A short secret can be found from its hash by
guessing, and `project-files` sits in your cloud folder.
[`[project_files] secret_files`](CONFIGURATION.md#sections) chooses: `no_hash`
(the default), `presence` (the name alone — "changed later there" is then not
said for that file) or `hash` (like every other file); `secret_patterns` adds
your own patterns. Two machines with different choices compare by what both
published. A git folder publishes no file's contents and is not affected. In the
window: **Settings → Synchronisation**. A list published before this setting
existed is replaced at the next check, and the cached hashes go with it.

Nothing is copied, pulled or blocked, and work that exists only here says
nothing. Git is used when it is installed, and only to read: it never touches
the index. In the window, **Projects → Project folders** lists each project
that did not fully come along with the files under it, and a full sync's result
has a button there. `codexsync -c config.toml projects files` prints the same
list, every file included — run it after pulling to see the warning go
(`--all` lists every project).

## Repair after a machine handoff

When a project folder moves — renamed, put on another drive, or opened on a second
machine under a different root — Codex loses it. Declare where the old prefix
lives now with a [`[[path_mappings]]`](CONFIGURATION.md#path_mappings) rule, then
scan:

```powershell
codexsync -c config.toml repair-projects scan --source-machine desktop --target-machine laptop --save-plan repair-plan.json
codexsync -c config.toml repair-projects apply --plan repair-plan.json --confirm-plan <plan-id> --dry-run
codexsync -c config.toml repair-projects apply --plan repair-plan.json --confirm-plan <plan-id>
```

The plan is built from what the sessions actually record, run through the mapping
rules. The dry run performs every refusal the real apply performs, including the
process check.

- **`REMAP_ROOT`.** If an existing project's *recorded* root, run through the same
  mapping, lands on the folder the sessions now point at, the plan remaps that
  project instead of creating a second one. Only that one path value is rewritten,
  so the project keeps its id and name.
- **A remap never travels alone.** Chats created before the move recorded the old
  folder, and moving the root away from it would make them disappear. So every
  session still under the old root is also pinned to the project. If any such chat
  would be left uncovered, the plan reports `REMAP_ORPHANS_SESSIONS` and the apply
  refuses. A chat under the old root that already belongs to *another* project
  (a nested project, or one you moved it to) is not taken over: the plan reports
  `REMAP_SESSION_BOUND_ELSEWHERE` and refuses until you decide where it belongs.
- **A project inside another project's folder** (a package of a monorepo with no
  `.git` of its own) keeps its chats: a chat goes to the deepest project whose
  folder holds it. A remap that would move the outer project while the inner one
  stays at the old folder is reported as `REMAP_CONTAINS_PROJECT`, and the apply
  refuses until the inner project moves too.
- **A chat whose folder is no project here** is listed as `SKIP_NO_PROJECT` and
  left alone. The desktop build's project entries carry fields codexSync does not
  invent, so it never creates a project there: create it in Codex and scan again.
  Such a chat no longer blocks the rest of the plan.
- **Two candidates** that both map onto the same new root are reported as
  `AMBIGUOUS_PROJECT`, and nothing is applied.
- **Nothing inside a session file is ever edited.** A record's raw bytes are its
  identity for branch comparison, so rewriting a `cwd` there would make the same
  history on two machines permanently divergent.

## Moving a project's files

`project-move` does the move itself, on one machine:

```powershell
codexsync -c config.toml project-move scan --project Atlas --to D:/Work/atlas --save-plan move.json
codexsync -c config.toml project-move apply --plan move.json --confirm-plan <plan-id> --dry-run
codexsync -c config.toml project-move apply --plan move.json --confirm-plan <plan-id>
```

1. The project is copied into a folder that does not exist yet.
2. Every copied file is re-hashed against the plan.
3. The verified copy is renamed into place.
4. Only then the project root is remapped and the chats that reached the project
   by path are pinned.

**The old folder is never modified or deleted** — removing it is your decision
once you have checked the copy.

The scan refuses a target that exists, lies inside the project (or the project
inside it), overlaps `.codex`, the mirror, backups, temp or the snapshot stores, or
belongs to another project, and a project containing symlinks, junctions or
unreadable files. Cloud placeholders (Yandex.Disk's, for example) are ordinary
files, not links. If the state commit fails after the copy, the verified copy
stays and a new scan recognises it (`copy_complete`), so a rerun only updates
Codex.

The copy is not held to Windows' 260-character path limit, so a deep `.git`
moves even where long paths are switched off. The scan still names the longest
path the new folder will hold when it reaches that limit on such a machine,
because a program that is not long-path aware may fail to open it there. A copy
left by an earlier, failed attempt at the same move is reported by the scan and
removed before the next copy starts.
