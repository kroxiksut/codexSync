# Decisions

## D-001: Sync strategy
We use cold sync only.
Sync happens only when Codex is fully closed.

## D-002: Legal/safety boundary
The project only works with user-local files.
No token handling, no network interception, no reverse engineering.

## D-003: Scope
The project is a utility, not a Codex plugin.

## D-004: Storage
Cloud folder can be OneDrive, Dropbox, Syncthing, Google Drive mirror, etc, or a network folder.

## D-005: Conflict policy
Single-writer assumption.
User should not actively work in Codex on two machines at the same time.

## D-006: Initial platform
Windows first.

## D-007: Operational handoff contract
The expected workflow is strict and manual:
close Codex on machine A, wait for cloud propagation, then sync on machine B.

## D-008: Responsibility boundary for cloud environment
The utility does not verify cloud client process status or free space in cloud/network storage.
These checks are out of scope and owned by the user.

## D-009: CI target matrix for MVP
CI runs on Windows and macOS runners (`windows-latest`, `macos-latest`).
Linux CI is intentionally disabled for MVP until Linux runtime support is explicitly in scope.

Amendment (D-031, 2026-10-09): Linux is in scope as experimental; `ubuntu-latest`
runs every job with `continue-on-error`, and Python 3.14 joins the matrix.

## D-010: Preflight diagnostics mode
The CLI provides `doctor` and `preflight` commands (equivalent behavior).
These checks are read-only and validate runtime readiness before sync:
- config/runtime path readiness
- local/cloud/backup/temp readability and directory shape
- Codex process precondition
- manifest data-version compatibility
- session catalog audit (invalid/ambiguous sessions, graph codes)
- read-only SQLite audit
- orphan temp file detection

If any preflight check fails, the command exits with code `5` (`fail-safe`).

Amendment (0.2): the original list promised write-access probes and a
local/cloud mtime-drift probe. Both wrote probe files, one of them inside the
Codex state directory. `OperationKind.DOCTOR` is declared `side_effect_free`,
so the drift probe was dropped and the path checks were reduced to readability
checks. Drift detection may return later, but only in a form that writes
nothing into state.

## D-011: Bounded retry on a locked destination
`os.replace` is the commit step of every mutation. Destinations live in
directories a cloud client, search indexer or antivirus may open at any moment,
which on Windows surfaces as `WinError 5`/`32`/`33` for as long as that handle
lives — usually milliseconds.

Treating this as a hard failure aborted the run and left a `RECOVERY_REQUIRED`
journal for a condition that had already cleared, which is a worse outcome than
waiting. The engine therefore retries a *transient lock* up to five times with
exponential backoff (~1.5s total) before giving up.

This does not weaken `fail-safe`:
- every attempt is the same atomic `os.replace`, so a destination is never
  partially written;
- the destination hash is still verified after the replace;
- the process-safety check is re-proved before each further attempt, so Codex
  starting during the wait still stops the commit;
- errors that are not a transient lock (for example `EXDEV`) are raised on the
  first attempt, unretried.

Retry counts are constants, not configuration: they are a property of the
filesystem behaviour, not a user preference.

## D-012: One-way sync directions are configurable
`sync.direction` accepts `bidirectional` (the default), `to_cloud` and
`to_local`. The one-way modes exist because a machine is often only a source or
only a destination during a handoff, and copying the other way at that moment
is exactly what a person wants to prevent.

Nothing about the cold-sync model changes: a one-way run still needs Codex
stopped, still backs up before overwriting and still refuses on uncertainty.
Two properties keep it honest:

- **A skipped action is never recorded as synchronised.** The manifest holds a
  two-sided fingerprint so that a one-sided change can be told from a conflict.
  Writing the skipped side's current fingerprint would make the next
  bidirectional run believe both sides had agreed, and it would then take the
  older file for the newer one. For every path the direction skipped, the
  previous manifest entry is carried over unchanged.
- **A conflict stays a conflict.** When both sides changed, a one-way run does
  not quietly overwrite the other side; `conflict.policy` decides, exactly as
  in a bidirectional run.

`validate`, `doctor` and the run report state the direction, so a run that
copied nothing in one direction says why.

Amendment (CS-288): "the manifest" is one baseline per machine. The file lives
in the shared workspace, and a single two-sided entry made machine B take
machine A's last sync for its own and copy its older file over A's newer one.
Each machine now reads and writes only its own pair (local and cloud as *it*
saw them); a skipped path carries this machine's previous entry. An entry from
the unkeyed pre-0.2 format is attributed to nobody, which makes the first run
after the upgrade a first sync. Any conflict left in a plan stops the run,
whatever `conflict.policy` is (CS-295).

## D-013: Deletions may be propagated, but only against proof
`sync.delete_policy` accepts `never` (the default) and `propagate`.

Under `propagate`, a file missing on one side is deleted on the other **only
when the previous manifest proves that both sides held it and the surviving
side has not changed since**. Anything else — no manifest, an unknown path, a
side that changed after the recorded fingerprint — is a conflict, not a
deletion. The first run after enabling it therefore deletes nothing, because
there is no proof yet.

The safety rules are unchanged and apply in full (`AI_RULES` 3 and 6):

- a verified backup of the file is created before it is removed, and the
  removal is logged as its own dangerous action;
- the deletion runs inside the same mutation envelope as every other write —
  operation lock, journal, gate re-checked before each step — so `recover` can
  roll it back from that backup;
- a dry run deletes nothing;
- semantic-owned paths (`sessions/`, `archived_sessions/`, the session index,
  the global state, SQLite) are never deleted by `sync`. Moving a session to
  the archive is a separate question (`ARCHIVE_TRANSITION`) and this setting
  does not open it.

Amendment (CS-288, CS-324): the proof is this machine's own baseline, never
another machine's, so an entry the other machine wrote cannot delete a file
here. And a deletion out of an include root that holds no file at all on the
side it went missing from is a conflict: an empty or missing root is far more
likely a folder being re-downloaded or a disconnected drive than a person
deleting each file. Paths that differ only in letter case are a conflict too.

## D-014: A person may accept a suspicious shrink as Guardian's new baseline
Guardian quarantines a state whose project or binding count fell sharply
(`guardian_shrink`), and nothing suspicious becomes `latest-good` on its own.
That rule stays. What it did not cover is a drop that is real: the comparison is
always against `latest-good`, so after one every later state is suspicious too
and `latest-good` never moves again. Observed on 2026-09-13, when the desktop
build re-created all 16 projects under new ids and the 6 bindings naming the old
ids disappeared; the store stayed on the 2026-09-05 snapshot.

`guardian accept` is the sanctioned way out, and its limits are the decision:

- Only `SUSPICIOUS` with a shrink code can be accepted. `INVALID` and
  `INDETERMINATE` cannot, whatever is confirmed: acceptance overrides a
  judgement about counts, never an integrity check.
- The preview explains the drop in counts only (projects replaced — gone while
  a project with the same roots exists under a new id — removed and added; lost
  bindings attributed to each). Names, roots and thread ids stay in core, as
  everywhere else in Guardian.
- The plan id covers the baseline (id and hash), the counts, the shrink codes
  and a digest of which bindings and projects went and why, but not the state's
  own hash. Codex rewrites the file every few minutes; an id that followed the
  bytes could not be confirmed while Codex runs, which is when Guardian works. A
  different drop is a different id.
- The acceptance runs the watcher's pipeline under the runner lock (stable
  reads, validation, shrink assessment) and commits through the ordinary store
  path. The manifest is `PASS_WITH_WARNING` with the shrink codes plus
  `SHRINK_ACCEPTED`, and names the overridden baseline as its predecessor.
- Retention never prunes an accepted snapshot or the baseline it overrode.
- It writes only into the Guardian root, so it is allowed while Codex is open.
  `doctor` warns when shrink quarantines are newer than `latest-good`.

Amendment (2026-10-26, CS-487, CS-532, CS-533): a state with no project and no
binding has no schema of its own. The legacy adapter claims
`{"local-projects": {}, "project-order": []}` only because nothing Electron is
left in it, so comparing schema ids made the loss of every project read as a
format change: no shrink, an accept offered as `BASELINE_SCHEMA_CHANGED`, and a
restore refused as `SCHEMA_CHANGED`. Where either side holds no projects
(`guardian_models.holds_no_projects`), the shrink assessment, `guardian
restore` and a global-state rollback compare counts, not schema ids; the
adapters themselves are unchanged, so no state is claimed by two. The accept
preview resolves the baseline the way the writer does — a pointer naming a
snapshot proven gone gives way to the newest verified committed one, without
rewriting the pointer — so a preview and the accept after it agree. `doctor`
also warns when states held back for their format are newer than `latest-good`.

## D-015: A record-format rewrite by Codex is a conflict decided in bulk
The session model assumed a history only grows: a branch changes at its end or
not at all, which is what makes a prefix a fast-forward and anything else a
divergence. The September 2026 desktop build broke that itself. It rewrote every
existing session file into numbered records (`ordinal` on each record, messages
moved into `item` payloads, `session_meta` carrying `session_id` and
`history_mode`), kept each file's mtime, and dropped records on the way: turns
the person had rolled back, repeated `session_meta` records, injected
instructions and most of the guardian sub-agent reviews. Observed on 2026-09-19:
all 277 local sessions rewritten, the mirror written on 2026-09-05 still holding
242 of them in the old format, and every one of those a
`DIVERGED_NO_COMMON_RECORDS` that refused `sessions apply` as a whole.

What was decided:

- It stays a conflict. The two copies are not the same history, and proving
  "same history, re-encoded" would mean trusting a projection of one format onto
  the other that the dropped records already contradict. The catalogue records
  each branch's record format (`legacy`, `ordinal`, `mixed`) and the latest
  record time; a conflict between two formats is labelled `FORMAT_MIGRATION`
  with the newer side, and nothing else about it changes — not its conflict id,
  not the fact that it blocks.
- One explicit decision covers all of them. `sessions resolve
  --format-migrations` writes an ordinary pinned resolution keeping the newer
  side for each. It never decides a conflict whose older copy has a record later
  than anything in the newer one (`OLDER_FORMAT_HAS_LATER_RECORDS`): that copy
  may hold work done elsewhere before the upgrade.
- The loser is kept, alone and compressed. A conflict bundle stores both raw
  branches; here the winner is what the destination is about to hold, and both
  copies of 242 sessions would have been about two gigabytes written into a
  folder the config allows to be in the cloud. `superseded/<branch sha256>/`
  holds the old branch in the mirror's container, verified by decompressing it
  before the directory is committed. It is the only surviving copy of what the
  rewrite dropped, and nothing prunes it.
- `doctor` reports both sides' formats from each file's first record
  (`session_format`), so a rewrite that reached one side is a known step rather
  than two hundred unexplained conflicts.

## D-016: One settings sync may run unattended, once, after sign-in
CS-232 made every scheduled job read-only: a task runs while nobody watches,
and each mutation has its own plan and an explicit confirmation. On the owner's
machine Codex stays open until shutdown, so the only cold window is right after
sign-in, and asking for a manual sync then is asking for it to be forgotten.

What was decided (2026-09-23, by the owner):

- It is opt-in: `[scheduler] sync_at_login`, a checkbox, off by default and
  independent of the periodic job.
- It is one job and it runs once: `sync --apply --unattended` on a sign-in
  trigger in a task of its own (`LOGIN_SYNC_SLOT`), never repeated, never a
  periodic mode, so switching it off removes exactly that task.
- It is the plain settings sync only, because that is the one mutation that
  needs no plan id — its envelope (gate, lock, journal, verified backup) does
  not depend on a person. Sessions, restore, repair and moves keep their
  confirmation and are never scheduled.
- `--unattended` forces `manual_abort` on conflicts before planning, whatever
  `conflict.policy` says: nobody is there to decide one. (Amended by D-027:
  the configured rule is a decision made in advance and applies here too.)
- The process gate is not relaxed. A Codex that starts with the session makes
  the run a refusal (exit 3) rather than a race, and the window reports the
  task's last result in words.
- Installing it must not run it: the Windows logon trigger and systemd's
  `OnStartupSec` do not fire at install, and the LaunchAgent is written but not
  bootstrapped, since loading it would fire `RunAtLoad`.

## D-017: A copy of `.codex` may be taken on a schedule, and it waits for Codex
Asked for on 2026-09-24 as "automation of backups", and specified by the owner
on 2026-09-25: a copy of the Codex state at sign-in and/or on a timer, which
waits when Codex is open rather than copying it while it runs.

What was decided:

- It is a new, separate job (`state-backup create --wait`) in a task of its own
  (`STATE_BACKUP_SLOT`), not a periodic `[scheduler]` mode and not a variant of
  the pre-overwrite backups, which exist only inside a write.
- It reads `.codex` and writes only into `[state_backup] root_dir`, which the
  user chooses; nothing proposes a location (a cloud folder would upload every
  copy). Empty means off, and a schedule without a folder is a config error.
- What is copied is the valuable part — sessions, archive, global state and its
  `.bak`, the SQLite catalogues with `-wal`/`-shm`, the session index,
  `config.toml`, `AGENTS.md`, rules, skills, memories, automations. Secrets are
  refused by name at any depth (`sync_candidates.SECRET_NAMES`); caches, logs,
  the sandbox and temporaries are left out.
- It goes through the safety gate as `OperationKind.STATE_BACKUP`, which needs
  Codex stopped without being a mutation: a copy of files being written is a
  copy of no moment. The task waits (30 s polls, up to 23 h, under a 24 h OS
  limit); the window and `create` without `--wait` refuse instead. A file whose
  size or mtime moves while it is read fails the copy, and the gate is asked
  again before the copy is committed.
- One verified zip per copy, written as `.partial` and renamed only after every
  entry reads back with the hash it was written with. Only this machine's copies
  beyond `keep` (zip, keep 5 by default) are removed, only by the exact name
  pattern, and only after the new copy is committed.
- Restoring from a copy is by hand. A restore into `.codex` would be a mutation
  with its own plan and confirmation, and none was asked for.

Amendment (2026-09-27, review CS-301): Codex's own `config.toml` stays in the
copy, by the owner's decision. It can hold MCP server tokens (`env` tables,
bearer headers), which `SECRET_NAMES` cannot see because it works by file name;
leaving it out would lose the one file that says how Codex was set up, and
filtering its keys would be a guess about a format codexSync does not own. The
risk is accepted and written in the user documentation: the copy folder must
be private. Links (symlinks and junctions) are not followed, and a folder that
cannot be listed fails the copy rather than leaving a hole in it.

## D-018: Handing work between machines, including chats, with nobody watching
Asked for by the owner on 2026-09-27: the cold-sync protocol of `AI_RULES.md`
§2 (close Codex, let the cloud deliver, sync, then start Codex elsewhere) as
something codexSync does rather than something the user remembers, plus a
record in the synced folder of who synced last. Decided with the owner: a
background task rather than a tray window, operating-system notifications,
and a 15-minute wait for delivery.

What was decided:

- **One file per machine** in `[handoff] root_dir`, inside the synced
  workspace. Only its machine writes it, so a cloud client never has two
  writers for one file. It is one self-verifying JSON document (like a
  `semantic_store` entry): state (`working` / `handed_off`), the id of the last
  handoff, a fingerprint of the cloud copy as that handoff left it (size and
  SHA-256 per file, keyed by the SHA-256 of the path), and the id of every
  other machine's handoff already loaded here.
- **Ids, not clocks.** "Have I loaded A's work" compares ids. Two machines'
  clocks are never compared (`AI_RULES` §6); times are recorded for people.
- **Delivery is checked from files only.** Another machine's handoff counts as
  arrived when every file its fingerprint names is in the cloud copy with that
  size and hash. The cloud client is never asked (`AI_RULES` §1). A load waits
  up to `delivery_wait_minutes` and then refuses; `--accept-undelivered` is
  the explicit way past a handoff that will never fully arrive.
- **Amendment to D-016: chats may be transferred unattended**, under one
  condition that replaces the plan-id confirmation: the transfer plan has no
  conflict, no target collision and no archive transition. The plan is built,
  saved and applied by its own id in one process, so the freshness check that
  `--confirm-plan` gives is kept. Anything that needs a person stops the whole
  handoff before its first write — the chat plan is checked before the
  settings sync runs. (Amended by D-027: a conflict the configured rule
  decides no longer needs a person.) Recorded resolutions and the working set for the pair of
  machines are used, because each is already a decision the person made.
- **The handoff record is written only after both halves finished.** A new id
  and fingerprint only when this machine wrote to the cloud copy; a run that
  only loaded keeps its previous handoff, so other machines are not made to
  wait for a "delivery" of what they already hold.
- **The watcher** (`handoff watch`, `HANDOFF_SLOT`, no OS time limit) starts at
  sign-in: it loads while Codex is closed, marks the machine `working` when
  Codex starts (and warns when another machine is working or its handoff is not
  loaded here), and hands off when Codex closes. Only a `RUNNING`/`STOPPED`
  the process check is sure of counts; `UNKNOWN` is neither. It replaces the
  sign-in sync (`scheduler.sync_at_login` together with `handoff.enabled` is a
  config error). The process gate is not relaxed anywhere: every write inside a
  handoff goes through the same gate, lock, journal and backup as `sync` and
  `sessions apply`.
- **Amendment (CS-506, 2026-10-26): the watcher is never ended from outside.**
  Removing its task used to end the running watcher (`schtasks /End`,
  `systemctl --user stop`, `launchctl bootout`, CS-448), which cut a full sync
  half way and left `RECOVERY_REQUIRED`. The removal (and `apply` with
  `handoff.enabled = false`) now leaves a new token in
  `<temp_dir>/handoff-watch/stop-request` of the config the task ran with
  (`watcher_stop`); the watcher compares it with the token it found at start
  once per poll and ends between runs. A wait for the cloud is not a write, so
  a stop ends it. On POSIX a `SIGTERM` is taken the same way. The sign-in sync
  is not ended either (`NEVER_ENDED_SLOTS`); the read-only job and the copy of
  `.codex` still are. One set of tasks per account: `apply`/`remove` from a
  config other than the existing one the tasks run with refuses
  (`AUTOMATION_OTHER_CONFIG`) unless `--replace-other-config` (CS-545).
- **Chats not placed in `.codex` are counted, not hidden.** While
  `PROVEN_LAYOUTS` is empty a chat this machine has never held is not written
  into `.codex`, so a load reports how many newer chats stayed in the cloud
  copy only instead of calling the work loaded. (Amended by D-019: a chat this
  machine already holds is written in place.)

**Amendment (2026-10-26, CS-501..504).** What "taken" and "delivered" mean,
made exact after the second review:

- A run that loads nothing takes nothing. A full sync with `sync.direction =
  to_cloud` records no other machine's handoff as accepted, so that work stays
  "not loaded here" and the watcher never says "you can start Codex" for it.
  Chats a working set or a one-way direction kept out of `.codex` are counted
  as held back, beside the chats that stayed in the cloud copy for other
  reasons.
- Delivery is checked against the whole cloud copy, without this machine's
  `include_roots` or `exclude_globs` (only staging files and secrets are left
  out): the handing machine's own roots and filters decide what its fingerprint
  names, and a checker with narrower ones could otherwise never see it
  delivered.
- This machine's own handoff file is never rewritten from nothing because it
  could not be read for a moment: it is read again, and a file that stays
  unreadable refuses the write (remove it to start a new record).
- The "handoff owed" mark is set before the first write to the cloud copy and
  cleared only after the record is written, so a run that fails after writing
  is announced by the next one.

## D-019: A continued chat is written over its own file without a proven layout
Asked for by the owner on 2026-09-27 ("chats must sync, otherwise what is the
point of syncing"), CS-330a. `PROVEN_LAYOUTS` gates every write into `.codex`
because where the runtime looks for a session file cannot be learned from the
files. For a chat this machine already holds that question is already
answered: the runtime's thread catalogue (`threads.rollout_path`) names the
file, and the file is there.

What was decided:

- **In place, and only in place.** A branch bound for `.codex` whose session
  this machine already holds is written over that file (`IN_PLACE`, in the
  item's codes and therefore in the plan id). No path is rendered, so no
  layout is assumed. A session this machine has never held stays
  `BLOCKED_UNPROVEN_LAYOUT` until the layout experiment settles it (CS-330b).
- **The catalogue must name exactly that file for exactly that thread.** A
  missing catalogue refuses here (`IN_PLACE_CATALOG_ABSENT`), unlike under a
  proven layout where `ABSENT` constrains nothing: without a row nothing shows
  that the runtime finds the chat by that file. Unreadable, unknown thread,
  another path, a row without a path: refused, with the existing codes.
- **No move hides inside it.** The two copies must both be active or both
  archived, and the catalogue's archive flag must agree with the folder
  (`IN_PLACE_STATE_CHANGES`, `IN_PLACE_ARCHIVE_FLAG_DIFFERS`); a move needs a
  delete and `delete_policy` is `never`. A local branch in a compressed
  container is refused (`IN_PLACE_CONTAINER`): the write produces plain JSONL.
- **Nothing else changes.** A divergence is still a conflict; the old file is
  in a verified backup before the replace; the process gate, lock and journal
  are the `sessions apply` envelope. As for every session transfer,
  `recover rollback` does not write the old bytes back (it would bypass the
  catalogue and prefix checks); the old file stays in the backup snapshot, and
  a branch displaced by a resolution also in its conflict bundle or
  `superseded/`.

Checked against the real state it was built on: the catalogue was readable
(283 rows), and every one of 282 readable sessions satisfied the rule for its
own file (path and archive flag agree); the one refused is a session id kept in
two files, blocked as before.

Residual risk, accepted and written in the user documentation: the catalogue
also caches each chat's title, preview and time, and codexSync never writes
it, so the chat list may show the old values until Codex refreshes them. The
conversation is read from the file. Whether Codex rewrites a file merely
because it was opened (CS-251) is asked by the same experiment as CS-330b.

Amendment (2026-10-19, CS-426 on the test laptop, Codex 26.1013 with codex
0.163.0-alpha.10.2, through Codex's own app-server, no model request):
opening a chat (`thread/resume`) writes to it -- a compressed chat is written
back as plain `.jsonl` (the `.zst` gone) and an `event_msg`
`thread_settings_applied` record is appended (CS-251 answered: yes). Opening
also builds a projection in `thread_history_1.sqlite` holding the byte offset
and ordinal read up to. An append afterwards was shown and the offset moved
to the new end. A *replaced* content was not: the old four turns stayed on
screen from the projection, whose offset then pointed past the new file. So an
in-place write that replaces content -- a resolution choosing the other
machine's branch -- is refused for a projected chat
(`IN_PLACE_PROJECTED_REWRITE`), and for any chat when that store cannot be
read (`IN_PLACE_HISTORY_UNKNOWN`); an extension stays allowed. Also seen: with
a plain `x.jsonl` beside `x.jsonl.zst` Codex read the plain file (its
projection ordinal was the plain file's record count), and a plain file alone
was listed and opened -- which would let a chat Codex compressed be continued
here as plain JSONL; that is a separate decision, not taken yet.

Amendment (2026-10-20, CS-430, the owner's decision of 2026-10-19: enable). A
chat Codex keeps as `x.jsonl.zst` here and the other machine continued is
written as the plain `x.jsonl` its catalogue row names, and the `.zst` goes
through `SyncPlan.deletions` -- backed up and verified before the removal, in
the same envelope, exactly as an archive move removes its old file (D-023);
code `IN_PLACE_DECOMPRESSED`. Limits: only `.zst` (the container Codex makes;
`.gz`/`.xz` in `.codex` stay `IN_PLACE_CONTAINER`), only an extension (a
resolved conflict replaces content and stays `IN_PLACE_CONTAINER`, as the
history store may hold the old turns), every catalogue check as before against
the plain path, and nothing may sit at that plain path already
(`DESTINATION_OCCUPIED`). The catalogue is compared with the plain path for
any `.zst` branch, which also lets an archive move of a compressed chat
through; before, it read as `CATALOG_PLACES_ELSEWHERE`. Not yet seen end to end
on the test laptop (`sessions apply`, then `thread/resume` showing the new
turn); that run is still owed.

## D-020: A new chat may be written at its source path, on request
Asked for by the owner on 2026-09-29 ("the point is to sync everything; in 0.1
everything synced"), after D-019 had brought only chats both machines held. In
0.1 `sessions/` was copied wholesale and the owner saw chats started on one
machine appear in Codex on the other. That is evidence from an older Codex, not
the controlled run `PROVEN_LAYOUTS` asks for, and the state it was checked
against now argues for caution: `state_5.sqlite` has a `backfill_state` row
marked `complete` since 2026-03-09, i.e. Codex filled its thread catalogue from
the files once and may not look at the folder again.

What was decided:

- **A setting, not a gate entry.** `[semantic] new_chats = keep_in_cloud |
  same_path`, default `keep_in_cloud` (unchanged behaviour). `same_path` builds
  the plan under `SAME_PATH_LAYOUT_ID` (`{state}/{source_dir}/{file_name}`,
  relative to `.codex`, so user name and drive do not matter). `PROVEN_LAYOUTS`
  stays empty. Console, handoff and window read the same setting.
- **Only for a chat this machine never held.** A chat it holds is still written
  in place (D-019); the rendered path is never used for it.
- **The one relaxed check is the missing catalogue row**
  (`SESSION_NOT_IN_CATALOG`), because that row is exactly what Codex would have
  to add. A catalogue that places the thread elsewhere or cannot be read still
  refuses (`BLOCKED_UNSUPPORTED_BACKEND`); a file already at the target is
  `DESTINATION_OCCUPIED`; no catalogue at all constrains nothing, as under a
  proven layout. Every such item carries `NEW_CHAT_SAME_PATH`, which is in the
  plan id.
- **Visibility is measured, not assumed.** `doctor` gained `session_visibility`:
  chat files on disk whose id the thread catalogue does not list, and ones it
  lists at another path. On the state it was built on: 282 chats,
  `not_listed=0`. A handoff reports how many new chats it wrote.
- **Nothing is written into SQLite.** If Codex does not take the files up, the
  next step is a decision about writing its catalogue, which stays the owner's.

When the layout experiment (CS-330b) confirms the behaviour, the template moves
into `PROVEN_LAYOUTS` with the Codex version it was observed on.

**Amended 2026-10-03: `same_path` is the default.** The first full sync on the
second machine left 192 chats started on the other one in the cloud copy,
because that machine's config had no `new_chats` line and the default was
`keep_in_cloud`. The owner: carrying new chats is the purpose of the tool, the
way 0.1 did it, and a sync that needs a manual switch for every new chat is not
one. The loader, both templates and the window now default to `same_path`;
`keep_in_cloud` stays available for a machine that should not receive them.
Every other rule above is unchanged: a missing catalogue row is still the only
waived check, and `doctor`'s `session_visibility` is still what shows whether
Codex lists the chats.

## D-021: Compiled programs are never synced or copied
Asked for by the owner on 2026-09-29, after `plugins/.plugin-appserver/`
turned out to have carried `codex.exe`, `codex-command-runner.exe`, the sandbox
setup and the code-mode host (416 MB) into the cloud copy: "there is no point
copying binaries: they go out of date, a new install restores them, and
programs update all the time".

What was decided:

- **A rule in code, not a glob.** `native_programs.is_native_program` reads a
  file's header: Windows PE (`MZ` and the `PE` signature it points to, so a text
  file starting with "MZ" is not caught), ELF, Mach-O in every byte order and
  universal binaries. `runtime._build_indexes` drops such files from both sides
  and `state_backup.select_state_files` leaves them out of a `.codex` copy,
  whatever `include_roots`/`exclude_globs` say, like `SECRET_NAMES`.
- **By header, not by name**, because a program on macOS and Linux usually has
  no extension, and a Mac is exactly where a Windows `.exe` is useless.
- **The Codex folders are also excluded by glob** (`CODEX_BINARY_GLOBS`,
  `MISSING_EXCLUDE_CODEX_BINARIES` in `config check`), so the staging folder's
  non-program files stay out too and a person reading the config sees why.

Checked on the machine it was built on: 14 of 1334 files in the include roots
are programs (4 Windows executables in `.plugin-appserver`, 10 prebuilt Node
modules for Android, Linux and macOS in the plugin cache); none elsewhere.

## D-022: The project list travels by merge, and one button syncs everything
Asked for by the owner on 2026-10-01, after a sync on the laptop left its
sidebar showing the laptop's own projects: "I want to open the laptop after a
sync and carry on working; in 0.1 that worked". It worked because the 0.1
config copied `.codex-global-state.json` whole (the cloud copy still holds that
file from March). 0.2 made the file semantic-owned and carried nothing in its
place, and the window's *Synchronise* ran only the settings sync, so neither
chats nor projects moved.

What was decided:

- **Only the project part travels, by merge** (`project_sync.py`). The file
  also holds one machine's window bounds, remote-control ids and per-host
  migration markers, so copying it whole is wrong on the other machine. Each
  machine publishes `local-projects` entries as Codex wrote them, the order,
  the pins and the bindings (as legacy ids, which every machine shares; an
  app-server id is per host) into `<manifest folder>/projects/<machine>.json`,
  self-verifying like a handoff record. The receiver matches by id, then by
  root through `[[path_mappings]]`, adds what it lacks as the peer's own entry
  (nothing invented, which is why `supports_project_creation` does not apply),
  and **never removes** a project (owner's choice: merge, not mirror).
- **The peer's view wins for shared projects, once.** Pins, order and bindings
  of projects both machines have follow the peer's publication, taken only
  when its content id differs from the one recorded as accepted, so an
  unchanged peer list is never re-applied over a local change.
- **A missing folder does not stop the project** (owner's choice): it is added
  with `FOLDER_MISSING_HERE` and the result says so.
- **An empty project list commits to no shape.** The legacy adapter claims a
  state with no projects and no bindings because there is nothing for the
  Electron adapter to see; such a state takes the Electron shape every
  observed machine writes, and the merged result is validated before commit.
- **SQLite is not written.** On the reference machine `state_5.sqlite` holds
  49 project rows (the same names three or four times from repeated
  migrations) and every `threads.project_id` is NULL, while the sidebar follows
  the JSON order and pins exactly. Whether a project *added* to the JSON after
  `projectsMigrated: true` shows up has to be confirmed on the laptop; if it
  does not, this meets `PROVEN_PROJECT_REGISTRY` (CS-238).
  *Observed 2026-10-09 (Linux, Codex 26.1002):* it does. 17 projects added to
  the JSON of a Codex with `projectsMigrated: true` and an empty `projects`
  table were all shown, and on its next start Codex wrote them into
  `projects`/`project_roots` itself and recorded their app-server ids in the
  JSON. SQLite is still never written by codexSync.
- **Synchronise is the full sync.** The window's button runs what
  `handoff sync` runs — settings, chats, projects, one confirmation, stages
  reported as progress — and the handoff folder defaults to `handoff` beside
  `state.manifest_file` ("we synced with the cloud — there is your folder"),
  so there is nothing extra to choose.

Checked against the real global state, in memory: the publication carries 19
projects, 17 ordered, 2 pinned, 4 of 4 bindings; merging it into itself
writes nothing; into a simulated laptop with 3 of them under other ids plus
one of its own it adds 16, matches 3 by folder, and the result validates.

*Amended 2026-10-26 (D-039):* "never removes" still holds for a merge -- a
peer that lacks a project never removes it here. A project a person removed
in Codex is now told apart and handled by `[sync] removed_projects`.

## D-023: An archive move follows the other machine
Asked for by the owner on 2026-10-02 ("archived chats go to the archive too"),
after the laptop's first full sync stopped for good on 11 chats the desktop
had archived. The sync said a person had to decide them on the Sessions page;
that page listed them as transferable and offered no choice, so nothing could
ever unblock it. Until then an `ARCHIVE_TRANSITION` was classified and refused
at apply, because the move needs a delete. This amends D-019 ("no move hides
inside it") and the `delete_policy` note under D-013: the move is applied by
`sessions apply` and the full sync, never by plain `sync`.

What was decided:

- **Which side moved is read, never guessed from clocks.** This machine's own
  semantic manifest entry records the state both sides last agreed on; the
  side that still holds it did not move (`ARCHIVE_FOLLOWS_REMOTE` /
  `ARCHIVE_FOLLOWS_LOCAL`). With no entry of its own, as on a laptop that had
  never transferred a chat, this machine follows the mirror, whose state
  another machine's agreement vouches for (the base `ARCHIVE_TRANSITION`
  already requires).
- **A move is a whole-branch copy plus a delete, in the sync envelope.** The
  branch is written where the followed side keeps it (the other machine's
  relative path, as `new_chats = same_path` places a chat), the old file is
  backed up and the backup verified before anything is replaced, and it is
  removed only after every copy is in place (`MOVES_BRANCH`). The mirror
  keeps its container. A resolved conflict whose kept branch sits in the
  other state folder moves the same way.
- **The catalogue still has to name the file that moves.** Into `.codex` a
  move needs `threads.rollout_path` to name exactly the local file and its
  archive flag to agree with the folder (`IN_PLACE_CATALOG_ABSENT`,
  `CATALOG_PLACES_ELSEWHERE`, `IN_PLACE_ARCHIVE_FLAG_DIFFERS` refuse). The
  new path must be free (`DESTINATION_OCCUPIED`).
- **Archived on one machine and continued on the other is a decision.** When
  the side that did not move holds records the moved side lacks,
  `ARCHIVED_AND_CONTINUED` makes it an ordinary conflict: keeping either
  branch keeps its state.
- **SQLite is still not written.** After a move the catalogue row names the
  old path and the old archive flag until Codex rewrites it; `doctor`'s
  `session_visibility` counts such chats. If Codex does not follow, the file is
  in `archived_sessions/` (or back in `sessions/`) and the old one is in the
  backup snapshot.

At the same time (CS-348): one session id in two files on this machine is
settled by the catalogue when it names exactly one of them. Observed on the
reference machine: `rollout-…T11-06-11-<id>.jsonl` and
`rollout-…T16-26-54-<id>_<other id>.jsonl`, both opening with the same
`session_meta`, the catalogue naming the second — Codex carried the thread on
in a new file and left the old one. The named copy is the branch; the other
is marked `STALE_DUPLICATE_BY_CATALOG`, never transferred, never touched. No
catalogue, or one naming neither copy, leaves the duplicate blocked as before.

Checked against the laptop's plan of 2026-10-02: the 11 transitions carry no
own entry, so all follow the mirror into `archived_sessions/`, and 10 of them
are byte-identical.

Amendment (2026-10-26, review CS-519): "the mirror keeps its container" holds
only for a container codexSync writes. A mirror copy kept as `.jsonl.zst`
(Codex's container, read on Python 3.14 and never written) planned a zstd
write that `transcode` refuses, so every apply failed on it. Such a copy is
rewritten in the configured `semantic.mirror_compression` beside it and the
`.zst` removed through the same verified-backup deletion a move uses
(`MIRROR_CONTAINER_REPLACED`); it is a rename of one branch, never a second
file for one session id.

## D-024: Codex is asked to rebuild its chat list; one SQLite row is written
Amended by D-032 (2026-10-09): a sync no longer asks; the request is a person's, and a stuck rebuild is put back to `complete` by `codex repair`.

The worry recorded in D-020 came true on 2026-10-04. A full sync on the laptop
wrote 197 chats into `.codex`, every project in Codex said "no chats", and
`doctor` reported `not_listed=197 listed_at_another_path=11` with Codex
running. Codex lists a chat from `threads` in `state_5.sqlite`, fills that
table from the files only while `backfill_state.status` is not `complete`, and
had marked it complete on 2026-03-09. The 11 are the D-023 archive moves: the
row still names the old file.

Read from Codex's own binary (desktop 26.930.3930.0, `codex.exe`): the
migration inserts `backfill_state` as `(1, 'pending', NULL, NULL, now)`;
startup runs the backfill while the status is anything but `complete` and
waits for it; the backfill upserts each rollout file into `threads`
(`archived` and the path included); and Codex's own diagnostic advises
starting with no state database so that the backfill rebuilds it.

What was decided (owner, 2026-10-04: "let's write the code right away"):

- **codexSync writes one row, never a thread.** `thread_catalogue.reset_backfill`
  puts `backfill_state` back to the row the migration creates — `pending`,
  watermark and last success cleared — in one transaction that re-reads the
  status under a write lock and refuses unless it is still `complete`. Codex
  then writes every thread row itself, by its own rules. Writing rows was
  rejected: some forty columns whose meaning only Codex knows.
- **Only when a chat file is not reachable through the catalogue**: an id the
  catalogue lacks, or a catalogued file that is gone (a moved chat). Codex's
  own leftover copy of a catalogued thread does not count. The check lists file
  names only (the id is in `rollout-<time>-<id>.jsonl`), so it costs no scan.
- **Not repeated for the same files.** A digest of what was asked for is kept
  in `temp_dir/thread-catalogue/<machine>.json`; the same set again is
  `ALREADY_ASKED`, reported as files Codex does not list, never re-asked on
  every sync.
- **The usual envelope.** Plan id over the catalogue's bytes, the files and the
  status; Codex closed (`SESSION_APPLY`, the gate the transfer already uses);
  operation lock; journal family `thread-catalogue`; a verified backup of the
  database and its sidecars; the plan rebuilt right before the write. Rollback
  through `recover` is not offered: the write is one SQLite transaction, and
  the database is in the snapshot.
- Part of every full sync (`run_handoff`, after projects) and
  `codexsync sessions catalogue` on its own. The first Codex start after it
  takes longer.

This amends "codexSync never writes SQLite" for exactly this one row. Thread
rows, `session_index.jsonl` and the project registry stay unwritten and gated.

## D-025: Chat names travel; `threads.name` is set only where it is unset
Right after D-024 made the carried chats appear on the laptop (2026-10-04),
each showed its first message instead of its name. The name lives only in
`threads.name` (286 of 289 rows on the reference machine; `title` is the first
message), never in the chat file, so a row Codex builds from the file has
none. `session_index.jsonl` mirrors 164 of them and is not proven to feed the
list (`PROVEN_CONTRACTS` is still empty), so it is not used.

Decided (owner, 2026-10-04): each machine publishes the names it shows —
never the first-message fallback — in `chat-names/<machine>.json` beside the
manifest (`peer_board`, self-verifying, written only by its machine). A full
sync sets a peer's name on a chat whose name here is unset (`NULL`, empty, or
equal to its title) with the statement Codex itself uses to rename a thread
(`UPDATE threads SET name = ? WHERE id = ?`, from `codex.exe` 26.930), guarded
by the value the plan saw, in one transaction, in the catalogue envelope of
D-024 (journal family `chat-names`). A name given here is never replaced
(`kept`); two peers disagreeing leave the chat alone (`ambiguous`); a chat
Codex has no row for yet waits for the next sync (`waiting`). This is the
second, and last, SQLite write; thread rows are still never created.

## D-026: Project folders are compared, never carried
Owner, 2026-10-04: chats travel, so a chat can continue on a machine whose
copy of the code is older. On the reference machine 8 of 19 project folders
are outside the cloud folder and 4 are not git repositories. Each full sync
publishes, per project, what the folder holds (`project-files/<machine>.json`):
for git the commit, branch, and a digest of uncommitted changes; otherwise
every file with its size, SHA-256 and change time (owner: "a list of files with
hashes"), tool folders excluded, files over 100 MB by size and time, hashes
cached locally per machine (`HashCache`, `config_locations.cache_dir()`) so
only moved files are read. With each project goes the last time one of its
chats changed there (`threads.cwd`/`updated_at`); owner: chats show where work
happened, but every project is compared because anything may change a folder,
so chat activity only orders and labels the warnings. The receiving machine
warns on a missing commit, a divergence, changes left uncommitted there, plain
files changed later there or only there (listed), or a missing folder. The
publication is rewritten only when its content changes.

Amended the same day (owner): "run the check on first launch, on the other
machine too; folders and files appear and disappear at any time; mark in the
window which files and projects did not come along, the same in the console".
So every check reads afresh and publishes — a full sync, `projects files`, and
the window on every start (a machine that never synced still publishes); a
plain folder's publication carries the files it lost since its previous one
(`removed`, kept 90 days), so "deleted there, still here" is told apart from
"added here"; a folder present here and absent there is `MISSING_THERE`; the
window lists projects and their files in Projects → Project folders, and the
console prints every file. Nothing is
copied or blocked. Git is optional and only read (`GIT_OPTIONAL_LOCKS=0`, so a
status never rewrites the index); a folder an enclosing repository ignores is
read as plain files. A failed check is logged and never fails the sync.
`projects files` re-checks without syncing.

## D-027: A conflict is decided by the configured rule; a chat continued in pages is one chat
On 2026-10-05 a full sync on the reference machine stopped on "1 chat
continued differently on the two machines", and the Sessions page offered no
visible way to decide it. Two things were wrong.

The conflict was not real (CS-356). Codex 0.160 carries a long chat on in a
second file, `rollout-<time>-<id>_<other id>.jsonl`, whose `session_meta` has
the same id and `history_base = {thread_id, end_ordinal_exclusive,
end_byte_offset}`. CS-348 had read this as "Codex moved the chat and abandoned
the old file", kept the file the catalogue names (the page) and compared it
with the first file in the mirror: no common records. The first file here had
in fact only grown (its first 7448 lines were byte-identical to the mirror's),
and a second chat, paged in August, had never had its first 1203 records
mirrored at all. Decided: a page is a branch of its own, keyed `<id>#page-<first
ordinal>` (`SessionDescriptor.branch_key`); the first file keeps the session's
own hash, so earlier plans, manifest entries and resolutions still apply. The
catalogue's row places the whole chain, since Codex reaches the other files
through `history_base`; readers that count chats (`chats`, `repair-projects`,
project moves) take one file per chat, and `doctor` counts a chat whose row
names an earlier part as listed elsewhere. A `history_base` in another shape is
reported (`UNREADABLE_HISTORY_BASE`) and the duplicate rule applies as before.

And a real conflict could only be decided by hand (CS-357…360). Owner: "if a
newer version is clear, let it win; put the rules in the settings so the
console works the same without the window". Decided:

- **One rule for files and chats**: `[conflict] policy`, now
  `prefer_newer_mtime` by default (was `manual_abort`). For a chat "newer" is
  the time of its last record, parsed as a moment, never the file's mtime,
  which Codex kept through its September rewrite. Two chats that end at the
  same moment, or one without a time, still ask (`RULE_CANNOT_DECIDE`), except
  a pure format rewrite, where the newer format is kept. `prefer_local` /
  `prefer_cloud` always decide; `manual_abort` blocks as before.
- **The loser is never lost**: a chat decided by the rule goes through the same
  path as one decided by a person — the losing branch whole into the conflict
  bundle before anything is replaced (`RESOLVED_BY_RULE`, `RULE_<NAME>`) — and
  a file goes into the verified backup first, as every overwrite always did.
- **A person's choice outranks the rule**: a recorded resolution about exactly
  these bytes, `DEFER` included, is applied as before.
- **A one-way `sync.direction` decides too**: `to_cloud` keeps this machine's
  copy and never writes `.codex`, `to_local` the reverse; a write the direction
  does not go is `HELD_BY_DIRECTION`, which blocks nothing.
- **The rule is frozen into the plan** (`TransferPlan.conflict_rule`,
  `direction`, left out of the id material at their defaults) and an apply
  rebuilds under it, like the mirror codec: the id the user confirmed decides.
- **It applies in every run.** Amends D-016: `--unattended` no longer forces
  `manual_abort`; the configured rule is the person's decision made in
  advance. Amends D-018: a handoff stops only on what the rule leaves open.
- **One-run override**: `--conflict-policy` on `sync`, `handoff sync` and
  `sessions scan`; in the window, a stopped sync offers *Keep the newer
  copies* / *this machine's* / *the cloud's* where it stopped, with *Always
  decide this way* writing `[conflict] policy` through the Settings save path;
  the Sessions page decides all conflicts of a scan by one rule.

This amends `AI_RULES.md` §6 ("conflict: no writes, manual resolution"): that
remains the behaviour of `manual_abort`, which is still one setting away.

## D-028: `sync` carries everything by default, as in 0.1
In 0.1 `codexsync sync` copied `sessions/` whole, so one command carried the
chats. 0.2 made sessions semantic-owned and carried them through `handoff
sync` and the window's *Synchronise*, which left `sync` copying settings files
only — a 0.1 user, and every task that runs `sync`, silently stopped carrying
chats (owner, 2026-10-06: "make sync copy the sessions as in 0.1").

Copying `sessions/` by modification time is not brought back: it is what lost a
history continued on two machines, it cannot see Codex's own September rewrite,
and a copied file Codex's catalogue does not list stays invisible (D-015,
D-024). Instead `[sync] scope` decides what `sync` carries: `full` (the
default) runs exactly the full sync — `run_handoff`, settings, chats, projects,
names, the catalogue request, the handoff record — and `settings` keeps the
pre-0.2 files-only run. `--scope` overrides it for one run; the dry run of a
full sync (`preview_full_sync`) builds the same plans `run_handoff` would and
writes nothing. The window's *Synchronise* always runs the full sync. Amends
D-016: the sign-in task runs `sync`, so it follows `[sync] scope` too.

## D-029: Codex may be asked to quit before a sync, never forced
0.1 could stop Codex with `taskkill /T /F` on request; 0.2 removed that because
a forced stop is a crash to Codex -- the global state and its SQLite catalogue
can be left half written, and a running agent turn is lost -- and `AI_RULES` 2
made closing Codex the person's step. On 2026-10-06 the owner asked to have it
back: a person who starts a sync with Codex open, and has set things up that
way, wants Codex closed for them.

What came back is a request, not a stop. With `[sync] close_codex = true` (off
by default; on the Automation page, where automation is set up) a sync that
finds Codex open asks it once to quit and waits up to a minute for the process
check to see it gone; if it declines or stays, the sync is refused with why and
writes nothing. On Windows the desktop app is `ChatGPT.exe` from the
`OpenAI.Codex_` package (one window for ChatGPT and Codex since 26.930); its
close button only hides it to the tray, so the request is the Restart Manager's
-- what Windows uses to close an app for an update -- with `RmShutdown` flags 0,
never `RmForceShutdown`, aimed at the app's root process. Observed on the
reference machine before it was written (`PROVEN_CLOSERS`): answer 0, all
twelve `ChatGPT.exe` and both `codex.exe` gone in two seconds, the state intact.
macOS asks the app to quit by bundle id and stays gated until seen on a Mac. A
Codex CLI in a terminal is never asked. The handoff watcher never asks: it acts
when Codex closes, and a Codex open at its start is the person's. A dry run
never asks. Amends `AI_RULES` 2 and the "codexSync never starts or stops
Codex" rule: it still never stops Codex; it may ask Codex to stop itself.

Amendment (2026-10-19): Linux. The desktop app (`/usr/lib/chatgpt/ChatGPT`,
Electron, its window drawn through XWayland) is asked the way its window's
close button asks: the EWMH request `_NET_CLOSE_WINDOW` to each window whose
`_NET_WM_PID` is a process under the detector's own install-path marker, sent
through the system's `libX11`. Observed on the test laptop (Ubuntu 26.04,
GNOME 50 on Wayland, Codex 26.1002.52244), three runs: the app gone in under
two seconds and its `codex app-server` about ten seconds later, the global
state written on the way out, SQLite's log closed; it quits rather than
hiding to a tray. `SIGTERM`, the obvious alternative, is *not* a request to
this app: it ended at once, the server was orphaned, nothing was written on
the way out and the log stayed open -- so it is never sent. A window drawn on
Wayland itself cannot be asked from outside; then nothing is asked and the
sync is refused, as on an unproven platform.

Amendment (same day, later): the window is the fallback, the tray is the
request. Signed in and online, Codex 26.1013 answers a window close by hiding
to its tray icon (all 19 processes stayed, no window), exactly as on Windows.
The request is now that icon's own *Quit*: the StatusNotifierItem owned by an
app process, its `com.canonical.dbusmenu` menu read with `busctl --user
--json=short` (systemd's, present in every user session; no Python D-Bus
library is needed or bundled), and an `Event(id, "clicked")` on the entry
labelled `Quit`. Observed three times, once through codexSync's own code:
every process gone in 2-3 s including `codex app-server`, the global state
written on the way out, SQLite logs closed. The menu also lists chat titles;
only labels are requested and nothing but the *Quit* id is kept. Without a
tray icon (a desktop with no StatusNotifier host) the window is asked; when
that only hides Codex, the sync's minute runs out and nothing is written.

Amendment (2026-10-19, owner: hint and stop): Codex CLI 0.163 starts a shared
app-server (`<CODEX_HOME>/packages/app-server-daemon/…/codex app-server
--managed-daemon`) and leaves it running after the CLI quits -- alive 42
minutes later on the laptop, holding `logs_2` and `queue_1.sqlite`. It is
Codex, so the gate keeps reading it as running; when it is all that runs, the
refusal (`CODEX_CLI_DAEMON`) and `doctor` name it and the command that stops
it. On Linux, with `close_codex` on and no CLI open (an open CLI is its
client), the sync asks it to stop with Codex's own `codex app-server daemon
stop`, run from the daemon's own program: observed answer 0, gone in 0.4 s,
its pid file removed. Windows and macOS only get the sentence until seen.

Amendment (2026-10-23, owner, CS-446): an unattended run never asks either.
The sign-in task (`sync --apply --unattended`, D-016) inherited
`close_codex`, so a Codex that starts with the session was closed at every
sign-in with nobody watching, and a turn it had resumed was lost. With
`--unattended` the closer is not called at any scope; a Codex open then makes
the run a refusal (exit 3), as D-016 said. `close_codex` covers the syncs a
person starts: the window's *Synchronise* and `codexsync sync`.


## D-030: On-disk formats are a compatibility promise from 0.2.0a1
0.2 ships as a series of alphas, and the people running them keep real work in
the folders codexSync writes. A later alpha that cannot read what an earlier
one wrote would cost exactly the people who are helping (owner, 2026-10-06:
"compatibility between alphas is needed -- we will keep building on it").

From 0.2.0a1 on, everything codexSync writes into the shared workspace and its
own folders stays readable by every later version: the sync manifest with its
per-machine baselines, handoff records, the peer boards (`projects/`,
`chat-names/`, `project-files/`), the semantic store (manifest entries,
conflict bundles, `superseded/`), mutation journals and the thread-catalogue
marker beside them, stored plans and working sets, Guardian snapshots, the
latest-good pointer and quarantine, backup snapshots and their manifests,
copies of `.codex` and `config-history/`. A format changes only by adding a
field an older reader ignores, or by a new format name or version **with a
reader kept for the old one**; a field is never given a new meaning. A file a
reader refuses is a refusal with a reason, never a silent fresh start.

It is enforced, not just promised: `tests/fixtures/ws-a1/` was written once by
the 0.2.0a1 code through its real writers (`scripts/make_a1_fixture.py`, two
invented machines, invented chats and projects), and `tests/test_a1_compat.py`
holds today's readers to it. The fixture is frozen -- regenerating it with a
later version would test that version against itself. A change that makes the
test fail is the bug; the fixture is never edited to fit it. `superseded/`
(a record-format migration) is the one kind the fixture does not contain, as
producing it needs two record formats of one chat.

Going back is not covered. 0.1.2 reads the per-machine manifest as having no
baseline at all (it knows only a top-level `files` table), so its next sync is
a first sync decided by modification time, with `sessions/` copied whole as
0.1 always did -- beside the mirror's compressed copies -- and its save
rewrites the manifest as one unkeyed `files` table, dropping every machine's
0.2 baseline; the next 0.2 run then starts from a first sync too. A machine
that has synchronised with 0.2 should stay on 0.2.

## D-031: Linux is experimental from 0.2.0a1
Codex's desktop app has been on Linux as a preview since 2026-08-11 (Ubuntu
24.04/26.04, Debian 13, Fedora 43/44, Arch; x64 and ARM64; `.deb`/`.rpm`).
The owner wants Linux in the first alpha, even at the cost of a short delay
(2026-10-09), and amends D-006 and D-009 to "Windows first, macOS and Linux
experimental".

Experimental means the same thing it means on macOS: the code and the suite
run, the package installs from PyPI (it is pure Python, so no separate Linux
build), and every command that writes is refused until the process detector
has been observed against a live Codex on Linux and recorded in
`PROVEN_DETECTORS` -- an unproven detector is a gate that guesses whether Codex
is running, which is the one thing the safety spine may not do. The Linux
desktop process names and where it keeps its state come from observing the
app, never from reasoning.

CI runs `ubuntu-latest` for every job with `continue-on-error`, so a Linux
failure is visible on every push without blocking the Windows and macOS
matrix; it becomes a required job when Linux stops being experimental. Python
3.14 joins the matrix on all three systems as a supported version: the Ubuntu
26.04 machine the Linux checks run on ships it.

Amendment (2026-10-09, same day): the detector was observed on that machine
(Ubuntu 26.04, Codex desktop deb 26.1002.52244) -- idle, with a chat command
running in the sandbox, and after the app quit -- following
`docs/dev/experiments/process-detector-macos.md`, and `PROVEN_DETECTORS["linux"]`
records it, so writes are open on Linux. The shipped names needed no change.
Linux stays experimental: no handoff to or from it has been tried, `close_codex`
has no `PROVEN_CLOSERS` entry there (a request is refused, as designed), and
the user-level scheduler is unproven on it. (2026-10-19: `close_codex` was
observed there and has its entry, see the D-029 amendment.)

Amendment (D-037, 2026-10-12): Linux gets a frozen build after all (`.deb`,
`.rpm`, AppImage and `tar.gz`, x64 and ARM64), for the systems where `pip` is not enough; no
snap or Flatpak.

## D-032: A sync never asks Codex to rebuild its chat list; Codex's state can be checked and repaired
On 2026-10-09 Codex stopped starting on the owner's main machine, with "could
not load your organization's settings". The chain, each step proven on the
machine: a full sync moved one chat out of the archive (D-023); the catalogue
row still named the old file, so `thread_catalogue` found an unreachable chat
and reset `backfill_state` to `pending` (D-024) -- the first time on that
machine, with 306 chats and hundreds of megabytes of chat files. Codex's
`app-server` runs the rebuild while it starts and answers nobody until it is
done; the start was ended part-way, the row stayed `running`, and every later
start printed "state db backfill is running ... waiting up to 30s" and exited
with "timed out waiting for state db backfill". The lease is taken over about
every 15 minutes, each take-over got a little further, and for a person Codex
was simply broken. The behaviour is Codex's own (the same message is in
codex.exe 0.130); D-024 had been checked only on a laptop with fewer chats.
Nothing sanctioned could undo it: `recover rollback` refuses a COMMITTED
journal and `restore` refuses SQLite, although the verified copy was there.
It was repaired by putting the one row back from that copy, by hand.

Three changes, the owner's decision the same day ("Codex must not break"):

1. **A sync only counts.** `run_handoff` reads the catalogue and reports
   `chats_codex_does_not_list`; it never writes `backfill_state`. The request
   is a person's: `sessions catalogue --confirm-plan`, or Recovery -> Codex
   state in the window, both of which say beforehand how many chat files the
   rebuild walks and that Codex must be left open until the chats appear.
   Carried chats are therefore not shown until someone asks -- the price of
   never leaving Codex unable to start.
2. **The rebuild can be put back.** `codex repair` (`app.repair_codex`) sets a
   rebuild that is not `complete` back to `complete`: one row, the whole row
   compared under the write lock with what the plan read (a Codex that moved it
   is never overwritten), in the catalogue envelope with journal family
   `codex-repair`. When codexSync's own newest `thread-catalogue` write left a
   verified copy whose row says `complete`, that exact row is put back;
   otherwise the row as found keeps its timestamps and only the status and the
   watermark change -- deterministic, so a preview and its apply hash the same.
   This amends D-024: `backfill_state` is written to `pending` on request and
   to `complete` by a repair; it is still the one row of that table codexSync
   touches, and a `threads` row is still never written.
3. **Codex's state is checked, whoever broke it.** `codex check`
   (`app.check_codex`, module `codex_health`) reads only and returns findings
   with stable codes, a severity and either a repair or the command that deals
   with it: a stuck rebuild (`CATALOGUE_REBUILD_STUCK`, BROKEN only when the
   gate is sure Codex is closed -- `UNKNOWN` is never taken for closed), a
   pending or running one, chats Codex does not list, a missing or invalid
   global state (-> `guardian restore`), an open journal (-> `recover`).
   `doctor` carries the same reading as `codex_startup`, FAIL for a stuck
   rebuild. The window shows the findings on the Recovery page; the check runs
   when asked, never on arrival, because it looks at the process list.

The check is meant to grow into the place for "Codex broke, put it right"
(the owner's request: chats torn from projects after a crash, and whatever
comes next). A new finding is added only from a breakage observed on a real
machine, with its repair going through an existing envelope.

## D-033: Where a project is on each machine is asked once and remembered

0.1 assumed every machine kept a project at the same path, which held while
every machine was Windows on one cloud drive. Between Windows, Linux and macOS
it never holds (`D:\Projects\atlas`, `/opt/atlas`, `/Users/u/code/atlas`), and
the first Windows -> Linux handoff (2026-10-09) showed three faults: a root with
no rule was written into the Linux state as `D:\...` (CS-403); two Windows
projects whose different folders the rules sent to one Linux folder were merged
into one, with the chats of both (CS-402); and the projects arrived without
their chats, because Codex places most chats by their folder alone and a
Windows folder falls under no Linux project. `[[path_mappings]]` could express
the mapping, but only by hand, one direction per rule, in one machine's config;
the owner: "otherwise setting up paths every time is no fun" -- for 0.2.0a1.

What was decided:

- **The memory is a board in the shared workspace** (`path_places.py`,
  `<manifest folder>/path-places/<machine>.json`, self-verifying, written only
  by its machine, like every other board). It holds the machine's operating
  system, each answer "the peer's folder `there` is `here`" (for one project,
  and, when both ends end in the project's folder name, for the folder above
  it, so its neighbours need no question; never a drive or `/` itself), and
  the peer projects this machine was told not to carry. It is not in
  `config.toml`: it is about the machines, not about one of them, and survives
  a machine set up again. Answering writes nothing into Codex; the next sync
  applies it through the ordinary envelope.
- **Every answer is ordinary rules, and every consumer gets them.**
  `app.path_rules(cfg)` is `[[path_mappings]]` plus: what this machine was
  told; what any other machine was told *about this one*, read backwards; two
  machines told about one folder of a third, joined through it; and each
  project two machines hold under different roots (`project_root_rules`, from the
  project boards -- a carried project keeps its id, so that pair is a fact,
  not a guess). Projects, chats, the working set, repair and the session
  transfer all map through that one list. The usual longest-prefix rule
  decides, and two answers that disagree at equal length are ambiguous, never
  a pick. Whether paths differ by case follows the machine's system (macOS
  writes POSIX paths but ignores case), not the look of the path.
  CS-581 refinement: for the same prefix depth, a project placement confirmed
  on the receiving machine takes precedence over a general rule. Two equally
  specific confirmed placements that disagree remain ambiguous. A deeper
  prefix still takes precedence over either kind of rule.
- **Another system's path is never written as it is.** With no rule, a root
  from the other kind of system is `UNPLACED` (`NO_PLACE_HERE`): not added, no
  binding to it, listed by `projects places` and the window with a suggestion
  (a folder of the same name beside a project already placed -- offered,
  never chosen). Same-system roots keep D-022's behaviour: added, and
  `FOLDER_MISSING_HERE` said. *Superseded by D-034 (2026-10-10): such a
  project is carried with that root as it is.*
- **Two folders mapped onto one are two projects.** Peer projects whose
  *different* roots map onto one folder here are `ROOTS_COLLAPSE`: neither is
  added or matched, and neither passes on a chat. The same folder under two ids
  on one machine is still one folder, and the same folder on two machines is
  still one project.
- **An answer given later still takes effect.** Every peer list, taken or not,
  is read for a project that can now be added, or that was carried with the
  peer's root, naming nothing here, and now has a place whose folder exists
  (`PLACED`: only `rootPaths` changes). Order, pins and the other bindings
  still come only from a list not taken yet (D-022).
- **Chats follow the project Codex put them under *there*.** A chat with no
  binding whose folder falls under no project here is bound to the
  counterpart of the peer project whose root holds its folder (`bound_by_folder`
  in the plan). A chat with a binding, or one Codex places by itself here, is
  never touched; two answers are none. Nor is a chat Codex shows as "no
  project" here or on the peer (`projectless-thread-ids`, published with the
  project list as `projectless`, CS-406): the owner, 2026-10-09 -- "a chat with
  a binding travels with it; a plain chat is not bound until the user binds
  it". Without the list that held only because such a chat's folder happened
  to lie outside every project; the list is what Codex keeps for a chat inside
  a project's folder that is still no project's. It stays outside the content
  id, so taking a chat out of a project there never makes that machine's order
  and pins win here again.

## D-034: A project without a folder here is carried with its chats

**Status:** accepted 2026-10-10 (owner). Amends D-033.

D-033 held back a project whose root is another system's path until someone
said where it is here: "a Windows path in a Linux Codex names nothing". The
owner's case (2026-10-09) showed the cost: most projects on a machine are
ones nobody works on there (old modules, finished work), and the person
names the folders of the few that matter. Holding the rest back hid their
chats, and every sync raised a warning nobody was going to act on.

The question D-033 assumed was answered on the Linux laptop on 2026-10-10: a
project whose `rootPaths` holds `D:\Yandex.Disk\Projects\...` was shown by
Codex 26.1002 with its chats, both chats opened, and Codex started normally
(`backfill_state` stayed `complete`). Codex did not copy that project into
`state_5.sqlite` (`project_roots` has no Windows row), so it lives in the JSON
only -- the same file codexSync writes.

What was decided:

- **A project with no folder here is carried, with its chats, and nothing
  warns.** A same-system root keeps D-022's behaviour (added as the rules make
  it, `FOLDER_MISSING_HERE`); a root of the other system that no rule or
  answer places is added *as it is* (`NO_PLACE_HERE`, kind `ADD`). Both are a
  state, not a fault: logged at info, no "attention" tone in the window, and
  the sync note says the chats can be read and offers a button to the
  Projects page. `projects places` lists them (`without_folder`); only two
  rules that disagree (`AMBIGUOUS`) still wait for an answer.
- **One folder is still one project.** Two machines of one system may hold
  one folder under two ids; when another machine's project with that very
  root is already here (placed under this machine's root), a root carried as
  it is matches it instead of arriving a second time. Without this the first
  preview on the Linux laptop without path rules added seven duplicates.
- **Giving it a folder is the switch to "in work".** `projects place` (or the
  window) records the place (D-033) and the next sync moves the root there
  (`PLACED`, which already handled a verbatim peer root naming nothing here).
  `--skip` is "do not carry it here", per machine.
- **Its chats are bound, not left to Codex.** A chat's folder under a root
  written the other system's way is not something to rely on Codex matching,
  so `_bind_by_folder` counts only roots written this system's way
  (`native`) as placing a chat by itself.
- **Archive means Codex's own archive.** The owner: right-click a chat ->
  Archive, or a project -> archive all its chats. That travels as the chat
  files' archive moves (D-023); making Codex's catalogue follow is CS-407.
- **When machines disagree, the later work wins.** The model is sequential:
  work on one machine, synchronise, continue on the other. Every carried
  decision already follows that (a peer list not yet taken wins, D-022; an
  archive move follows the side that changed, D-023).

Not decided here: the optional "only chats of projects in work go into
`.codex`" (the working set, `session_scope.py`, already narrows writes into
`.codex`; a switch that builds it from the projects with a folder is left
for when someone asks for it).

## D-035: Codex's catalogue follows an archive move

**Status:** accepted 2026-10-10 (owner: "yes, on the laptop first").

D-023 carries a chat archived or brought back on one machine as a file move
between `sessions/<y>/<m>/<d>/` and `archived_sessions/` on the other. The
thread catalogue row kept naming the old path and flag, so Codex listed the
chat where it was and found no file -- the 2026-10-09 incident began exactly
there, and D-032 removed the only thing that ever repaired it (a rebuild
request). The owner wants archiving to travel: right-click a chat -> Archive,
or a project -> archive all its chats, on any machine.

Codex has no narrow archive statement: `codex.exe` 26.1002 archives and
restores through its full thread upsert (`ON CONFLICT(id) DO UPDATE SET
rollout_path = excluded.rollout_path, ..., archived = excluded.archived,
archived_at = excluded.archived_at, ...`), rebuilding the row from the file.
Observed on the Linux laptop on 2026-10-10: a file moved into
`archived_sessions/` plus one guarded update of those three columns made
Codex show the chat in its archive and open it; brought back with Codex's own
button, Codex moved the file to the same dated path and wrote the row the
same way (`archived_at` cleared; its own archived rows hold `archived_at`
equal to the file's mtime in seconds).

What was decided:

- **The third and last SQLite write** (`chat_archive.py`,
  `app.follow_chat_archive`, family `chat-archive`): a row whose file is gone
  from the path it names, while exactly one file of the same name -- carrying
  the thread id -- sits in the *other* state folder and no other row names it,
  is pointed at that file with the archive state its folder means. Nothing
  else: a file gone and not moved, two candidates, or a row another thread
  already names is counted (`unresolved`) and left.
- **The statement** sets `rollout_path`, `archived` and `archived_at` with
  `WHERE id = ? AND rollout_path = ? AND archived = ?` -- the values the plan
  saw -- in one transaction; the path keeps the form the row had (an
  extended-length prefix, the separator). It runs inside
  `app._write_codex_catalogue`: lock, journal, verified backup of the
  database, plan rebuilt and gate re-checked right before, read back after.
- **It runs in every full sync** (step `chat_archive` of `run_handoff`, after
  the transfer that moved the files) and by hand as `sessions archive`. A
  failure is a step not done, never a lost handoff.

## D-036: Sidebar sections travel with the project list

**Status:** accepted 2026-10-10 (owner: "carry them; a section holds projects
and single chats").

Codex 26.1002 groups projects and chats into named sections. They are kept
per account in the global state (`electron-persisted-atom-state` ->
`sidebar-custom-sections-v3` -> `<account>`: `sections[]` with `id`, `name`,
`hostSectionIds`, `itemKeys` -- `codex:project:<legacy id>` and
`codex:thread:local:<thread id>` -- and `appearance`; `sectionOrder` as
`custom:<id>`; `threadHostIds`), and also in SQLite (`thread_sections`,
`threads.thread_section_id`), where `hostSectionIds.local` is that machine's
row id. Observed on the Linux laptop on 2026-10-10: a section written into the
JSON alone -- no `hostSectionIds`, no row -- was shown by Codex with its
project and its chat, and Codex did not create the row.

What was decided:

- **JSON only, like projects.** Each machine's project publication carries its
  one account's sections (`sidebar_sections.published_sections`), without
  `hostSectionIds`; no SQLite write. The `sections` field is in the content id
  only when present, so a list without sections keeps its id.
- **The merge follows the project merge.** Match by section id, add a section
  new here (with empty `hostSectionIds`), never remove one. Project items are
  translated through the project merge (an item for a project or chat not
  here is dropped). From a list not taken yet the peer's name, appearance,
  items and order win, and an item the peer put into a section leaves any
  other section here; a list already taken only adds sections new here, with
  items no section here holds. Sections of another account are not carried.
- **Last work wins**, as for everything carried (D-034): the person worked on
  the machine whose list is new.


## D-037: Linux ships as .deb, .rpm, AppImage and tar.gz, never as snap or Flatpak

**Status:** accepted 2026-10-12 (owner), for the full 0.2.0 release.

D-031 said Linux needs no build of its own because the package is pure
Python. That holds for `pip`, not for the people it fails: a system Python
older than 3.11, or PEP 668 refusing a plain `pip install`, leaves them with a
venv to build by hand, and the window additionally needs PySide6. So Linux
gets a frozen build, the same PyInstaller output the Windows exes come from.

What was decided:

- **No snap and no Flatpak.** Both run the program in a sandbox, and the
  sandbox breaks the safety spine rather than an inconvenience:
  - The process detector asks `ps -A`. In a sandbox that hides the host's
    processes (Flatpak has its own PID namespace; strict snap confinement
    without `system-observe` cannot read other `/proc` entries) `ps` succeeds
    with a list that holds no Codex, which the gate reads as `STOPPED` -- a
    write into `.codex` while Codex runs. A blind detector must never look
    like a closed Codex.
  - Strict snap's `home` interface excludes hidden directories, so `~/.codex`
    is unreachable without `personal-files` or classic confinement, both of
    which need manual store review; and `$HOME` is redirected to
    `~/snap/<name>/<rev>`, so the default `.codex` lookup searches the wrong
    place.
  - The user-level scheduler writes units under `~/.config/systemd/user` and
    calls `systemctl --user`; neither works from inside the sandbox.
  - snapd is effectively Ubuntu-only; the other systems we test on do not use
    it.
  Revisit only if a sandboxed build can prove from inside that its detector
  sees the host's processes, and reach `~/.codex` without a store exception.
- **`.deb`, `.rpm`, AppImage and a plain `tar.gz`** of the same frozen
  build (console and window programs) -- the formats Codex's own Linux app
  ships as, plus the two that need neither root nor a package manager. The
  `tar.gz` costs almost nothing and needs no FUSE. A package installs the
  frozen build under one directory with the commands linked onto `PATH` and a
  `.desktop` entry; its install and remove scripts touch nothing in any
  home directory -- no config, no workspace, no `.codex`, no user task -- so
  the documentation says to remove codexSync's own tasks before removing the
  package. A frozen Linux build must name the file the person keeps, not the running
  copy: inside an AppImage `sys.executable` lies under `/tmp/.mount_*`, which
  disappears after exit, so scheduler tasks and the "config beside the
  executable" lookup use `$APPIMAGE` when it is set. No built-in auto-update:
  a tool that writes into `.codex` does not change version on its own.
- **Every way is documented and none is preferred; the person chooses.**
  The install pages give `.deb`, `.rpm`, AppImage, `tar.gz`, `pipx` (the core
  has no runtime dependencies, and pipx makes the venv itself) and a plain
  venv, each with its own update and removal steps.
- **Architectures follow Codex, on every system.** codexSync is built for
  exactly the architectures Codex itself ships for there, and for no other: a
  codexSync where no Codex can run has nothing to synchronise. Today that is
  x64 and ARM64 on Windows (no 32-bit, see `PUBLISHING.md`) and on Linux
  (D-031). When Codex adds or drops one, the build matrix follows.

Amendment (2026-10-19, owner): the base system. The plan had glibc 2.28 as
"PySide6's lower bound"; PySide6 6.12, which the Windows builds carry, needs
glibc 2.34 on x64 and 2.39 on ARM64. The x64 build is made on Ubuntu 22.04
(glibc 2.35) and the ARM64 build on Ubuntu 24.04 (2.39), with the same
PySide6 and Python 3.14 as the exes. Desktop Codex supports only Ubuntu
24.04/26.04, Debian 13 and Fedora 43/44; 22.04 costs nothing extra and covers
people who run only Codex CLI there. Systems on glibc 2.28 (Astra 1.7, RED OS
7.3) run neither program; `pipx` or a venv remains for them where their
Python is 3.11 or later.

Amendment (2026-10-19, owner; asked for on 2026-10-11): **npm** is one more way
in, for people who install Codex CLI with it, and it carries the same frozen
builds -- nothing is built for it. The layout is Codex's own: `codexsync` is a
launcher whose optional dependencies are one package per system, each a
version of the same name, holding both programs exactly as the release ships
them (on Linux, symbolic links npm would drop become copies). Name `codexsync`,
as on PyPI. No package has an install script, so nothing runs before the
person runs codexSync; no macOS package exists while there is no frozen macOS
build. Published by `release.yml` after every build and an install on each
system succeeded.

## D-038: A project folder's secret files are listed without their hash, unless the person chooses otherwise

**Status:** accepted 2026-10-12 (owner: "the default is no hash, but the final
choice is the user's").

A full sync compares project folders (D-026). For a git repository it
publishes the commit, the branch and one digest of the uncommitted changes;
for a plain folder it publishes every file with its size, SHA-256 and change
time into the shared workspace, which sits in the person's cloud folder.
`SECRET_NAMES` was not applied there, so a plain folder's `.env`, keys and
certificates went to the cloud as a name plus a hash of their contents -- and
a short secret in a known format can be found from its hash by guessing. No
content travelled, but it contradicts "credentials never travel", and the
comparison does not need the hash to say that another machine has more or
newer files.

What was decided:

- **A setting with three values**, editable in the window like every key:
  `hash` (as before), `no_hash` (name, size and change time; **the default**)
  and `presence` (name only). It applies to files the secret patterns match;
  every other file keeps its hash. The patterns are `SECRET_NAMES` plus the
  usual secret files (`.env*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, SSH private
  keys), and the person can extend the list.
- **The machine that lists the file decides**: a hash that was never
  published cannot be compared, so two machines with different settings are
  compared by what both published (size and time, or presence alone), and
  `presence` gives up "the other machine has a newer copy" for that file --
  the person's trade.
- A file under `no_hash` or `presence` is not read at all, so its hash is not
  kept in the local cache either.
- Git repositories are unaffected: what they publish names no file's
  contents.

## D-039: A project removed in Codex is asked about, and removed everywhere once on purpose

**Status:** accepted 2026-10-26 (owner: "make it a setting; by default ask
what to do -- maybe it was removed by mistake; if it was removed on purpose
on one machine, we expect it to be removed on the other too").

Under D-022 a merge never removes a project. Since D-033 every list already
taken is read again for projects that can now be added, so a project a person
removed from Codex's sidebar came back on the very next sync, from any other
machine that still had it (CS-497). A carried project could be removed
nowhere.

What was decided:

- **A removal is told apart by this machine's own last list.** A project the
  machine published last time that is neither in the state now nor under its
  folder (Codex once re-created every project under new ids, 2026-09-13), and
  that no other machine's removal explains, was removed in Codex here.
- **`[sync] removed_projects` says what that means**, editable in the window:
  - `ask` (**the default**): it stays removed here and is kept on the other
    machines; the sync says so, and the person answers on the Projects page
    or with `codexsync projects removed --everywhere|--bring-back <project>`;
  - `remove`: on purpose, without a question;
  - `bring_back`: by mistake -- the next sync takes it back from the other
    machines (the behaviour before this decision).
- **On purpose, every other machine removes it too, once.** The removal is
  published in the machine's own project list (outside its content id, like
  `projectless`); each other machine removes the project it names (same id,
  else the one project here under that folder), with its chat bindings, pins,
  order and sidebar entries, through the global-state envelope, and records
  the removal as followed. A project made again later under that folder is
  then kept, and carried like any new one. Two projects here that could be it
  are left alone (`REMOVAL_AMBIGUOUS`).
- **While a removal stands, no list brings the project back** -- neither
  this machine's own merge nor a third machine that has not synced yet. A
  machine that has followed the removal and still has a project there made it
  again after the removal, so its list is believed. A removal ends once its
  folder is a project here again.
- **Folders and chats are never deleted.** Only Codex's list of projects
  changes; a chat that was bound to the project sits where its folder puts it.
- **Codex's SQLite is still not written.** Observed 2026-10-26 on Linux: a
  project removed from the JSON alone, with its `projects`/`project_roots` rows
  left in `state_5.sqlite`, was not taken back by Codex -- after a run and a
  quit it rewrote the JSON without it. What its sidebar showed was not seen
  (the screen was locked), and neither was what Codex itself writes when a
  person removes a project.
- **Guardian sees each removal as a drop.** On the machine where the person
  removed the project, as before, and on each machine that follows: the drop
  is accepted there with `guardian accept`, like any other (D-014).
- **This machine's own list must be readable.** A list that exists but fails
  its digest refuses the project step (`OWN_PROJECT_LIST_UNREADABLE`): read as
  absent, every removal here would come back without a question.


## D-040: Another machine's open journal does not block a write to this machine's own Codex state

**Status:** accepted 2026-10-28 (owner, after the second code review asked
whether it should).

`JournalStore.begin` refused while any journal in the shared journals folder
was open. For `sync`, `sessions` and `restore` that is right: they write the
shared copy another machine's half-done run may have left half-written. But it
also stopped every write that touches only this machine's `.codex` -- so a
laptop that crashed mid-sync kept this computer from running `codex repair`
on a Codex that would not start, until someone ran `recover` on the laptop.

What was decided:

- **The two envelopes that write only this machine's Codex state pass
  `local_state_only`:** `app.commit_global_state` (repair, chat move, project
  sync, Guardian restore, project move, a global-state rollback) and
  `app._write_codex_catalogue` (thread catalogue, chat names, archive moves,
  `codex repair`). A journal `proven_foreign` to this machine is logged as a
  warning and does not block them; it is never closed from here.
- **Only proof counts.** A journal is foreign when it records another machine,
  or records none and names another machine's snapshot. A journal with neither
  may be this machine's own and still blocks, as do this machine's own open
  journals and any journal that cannot be read.
- **Everything else is unchanged.** `sync`, `sessions` and `restore` still
  wait for every open journal; `doctor` still reports any open journal as a
  FAIL, because the next sync would refuse.
- **Not changed with it:** the operation lock stays in the config's
  `temp_dir` (CS-511). Moving it would let an old and a new process hold
  different locks during an upgrade; one config per machine is the supported
  setup.
