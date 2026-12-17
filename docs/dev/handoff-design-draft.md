# Handoff design: visibility, roots and selective loading

**Draft for owner review — 2026-12-16.** This is a proposal and research plan,
not an approved decision or a description of delivered behavior. `AI_RULES.md`
and the existing decisions continue to govern. In particular, this draft does
not open any `PROVEN_*` gate or authorize new writes to Codex databases, the
session index, runtime or binaries.

## The outcome to deliver

After the person closes Codex on machine A, hands off through their existing
synced folder and loads the chosen work on machine B, the selected chats should
be visible in Codex, associated with the right projects and ready to continue.
Closing B and handing its changes to C or A must preserve those changes and all
work not selected on B. The application must say what it could not establish;
copying files alone is not proof of visibility or readiness.

The December 2026 Ubuntu trial carried 3,709 session files and added 27 project
entries, but Codex's chat catalogue was empty. An explicitly requested rebuild
stalled after 720 catalogue entries; `codex repair` restored startup. The cause
of that stall is not proven. The trial does not prove a complete cross-platform
handoff. Its 23m20s apply, separate 3m27s preview and roughly 4m05s SCP measure
different operations and must not be presented as comparable throughput.

## Owner preferences established so far

- Multiple project roots per machine, independent of OS and drive letter;
  preserve the relative path, including nested projects.
- Separate destination roots by default; allow a shared destination root after
  detecting collisions and resolving ambiguous reverse mappings.
- Individual project overrides. A missing folder waits and is checked again;
  a person chooses whether missing-folder projects are shown in codexSync.
  codexSync must not hide projects in Codex itself (owner, 2026-12-16).
- Full session mirror, with an optional local selection of projects and chats;
  changes made on the destination must return to the other machines.
- No forced Codex shutdown; no copying credentials. Source-code directories
  are supplied by the person, not silently created or replaced by codexSync.

The display preference filters codexSync's view only. It must not hide a
project in Codex, remove it from Codex's sidebar or emit deletion evidence.
Existing D-034 continues to govern carrying projects without local folders.

## What exists today

`[[path_mappings]]` and `path-places` already model per-machine locations,
longest-prefix rules, individual placements and ambiguity. Project metadata is
merged through the global-state mutation envelope, not by copying the entire
global state. Project code is compared, not transferred. The stored working
set names projects/chats for a machine pair and narrows writes into `.codex`;
the session mirror remains unscoped. These capabilities are starting points,
not proof that a clean destination and three-machine round trip work correctly.

`sync` does not request a Codex catalogue rebuild (D-032). Current counts can
represent an unavailable or absent catalogue as zero, and delivery, skipped
steps and user-visible readiness are not one atomic outcome. The CLI, GUI,
watcher and recovery paths need a shared, honest result model before changes to
any import mechanism.

## Proposed result model and handoff

Track these facts separately, with evidence and an explicit unknown state:

1. **Published:** the source prepared an identifiable generation and the
   relevant file and metadata publications are present.
2. **Received:** the destination has checked the required generation and its
   dependencies. A file not yet delivered is not an empty or deleted object.
3. **Applied:** each selected, supported step has completed and has its own
   journal/backup outcome. Settings, sessions, projects and names may finish at
   different times; do not describe them as one atomic transaction.
4. **Catalogue checked:** the exact expected session identities, final pages,
   archive state and paths are accounted for by a known, readable Codex
   catalogue. Distinguish missing, stale, unavailable and not checked. File or
   database row counts alone are insufficient.
5. **Ready to continue:** supported project placement, catalogue, names and
   chat association have been checked. A local folder's existence alone does
   not prove its contents are current or Codex will use it as the working
   directory. Actual open/continue behavior is verified for each tested Codex
   version, not inferred from a hash.

Selected-out, waiting-for-folder, blocked, failed and verified are separate
outcomes. A retry of a partial generation must recover or repeat the unfinished
steps without requiring a new source generation or replaying completed work.
Preserve D-018 compatibility and version any new acknowledgement/receipt only
after testing older readers. Do not equate transport acceptance with visibility
or propagate an incomplete publication as a complete one. The meaning of exit
codes for partial readiness is an explicit design decision under `AI_RULES.md`.

## Project locations

Represent a project identity separately from each root-group identity, each
machine's root path and each chat's source/target working directory. Examples:
`D:/Projects/team/atlas` under one group, and
`D:/Yandex.Disk/Projects/team/atlas` under another. Preserve provenance through
A→B→C→A; identical names or paths alone do not prove identity.

Reuse and extend the existing resolution authority rather than introduce a
competing rules engine. An individual confirmed choice outranks a group rule;
choose the most specific applicable component-prefix and refuse incompatible
equal-precedence rules. Do not infer identity or silently coalesce projects from
two publications. Multiple roots may point under one destination only when
concrete placements are non-colliding and retain per-project origin; a new
project with no unambiguous reverse destination asks the person. Check nested
projects and inherited chat associations separately.

Path parsing and validation are OS- and volume-aware: drive and UNC paths,
Windows case/reserved names/trailing dots, POSIX names, Unicode normalization,
component boundaries, `..`, symlinks/junctions and changed directory identity.
Do not silently rewrite invalid names. Scan only explicitly selected roots;
suggestions are not automatically accepted as project identity. Missing,
temporarily inaccessible and ambiguous are different states. Recheck a folder
between preview and apply. Never create an empty stand-in project directory.

Waiting, locally skipped, filtered in codexSync, selected for local chats and actually
deleted are distinct. A missing root or local hide must not create D-039
deletion evidence or remove another machine's project, bindings, order, pins or
sections. Restoring a folder later retries placement without requiring a new
peer publication. Behavior for an already visible project when hiding is
enabled requires an experiment and owner decision; do not silently edit Codex's
sidebar to implement it.

## Selection, round trip and conflicts

The person chooses all chats, selected projects/chats or an explicitly empty
selection for a receiving machine. Resolve the selection against a verified
combined inventory of destination, mirror and peer publications so a clean
machine can select work it has never held. Preserve parent/child relations and
all required pages; missing or ambiguous identity is reported, not expanded to
everything. Decide and test how old pair-scoped selections migrate, especially
if two sources have different selections; never merge or enlarge silently.

Selection filters inbound local materialization; it must not silently prevent
publication of permitted local changes. Respect each explicit direction for
settings, sessions, projects, names, archive moves and acknowledgements; their
current differing behavior needs a direction matrix. Removing an item from the
selection never deletes an existing local chat. A future space-reclaim action
requires its own verified-copy, plan, conflict and recovery contract.

Do not merge divergent histories. Apply the agreed conflict policy, retain the
unselected complete branch and ask for unresolved ties. A stale cloud snapshot,
partial delivery, missing publication, clock disagreement, duplicate cloud
file or changed source after preview cannot be silently accepted as a completed
handoff. Codex remains closed during any mutation. The user's project files and
uncommitted changes are not replaced, and Git is not modified by the sync.

## Catalogue research gate

Compare, on disposable profiles and synthetic data, for explicit Codex/OS/DB
versions: (1) a documented local import/index mechanism if one exists within
the current no-Codex-API constraint; (2) observed behavior of existing
`same_path` on clean and initialized profiles; (3) a compatible cold snapshot
created by Codex itself; (4) a catalogue built by Codex in an isolated profile.
None is selected or known safe. A whole database may contain machine-specific
paths, state, account-related or other private information and can overwrite
destination history; it is not automatically a portable backup. Direct thread
row writes, index rewrites and automatic rebuild are prohibited by current
rules. An experiment does not authorize applying its result to a real profile.

For each candidate, establish schema/version compatibility, source and target
OS path handling, target-local unique records, archived chats, names, project
bindings, page chains and projections; include SQLite/WAL consistency, changed
source/target, power loss, backup integrity and rollback after partial commit.
`immutable` reads must not silently ignore a live WAL. Test first import,
incremental handoff and a nonempty target separately. Validate via a person
opening the application and test chats in an isolated environment, without
sending prompts to Codex or using private conversations. If no candidate is
proven, preserve data and explicitly report unsupported readiness.

## Performance, backup and acceptance

Measure enumeration, hashing/decompression, preparation, commit, verification,
first responsive Codex start and the next delta separately. Report bytes read
and written, object counts, memory and elapsed time, distinguishing local work
from cloud propagation. Measure cold and warm runs with representative sizes,
unmodified and changed chats; caching must not silently weaken source-change or
integrity checks. A numerical budget is not approved yet. Do not claim a
speedup from a synthetic benchmark as a prediction for a real cloud client.

A session mirror is not a full `.codex` backup. CS-573/575 separately specify
coverage and restoration of local history and user plugins; `auth.json` and
secrets never travel. CS-574 researches packing small files only after the
correctness and delta baseline are established.

Acceptance includes Windows A→Linux B→Windows C→A on disposable test data;
full and selected imports, new and continued chats on each machine, empty and
nonempty target, metadata-only changes, archive/unarchive, missing and later
appearing directories, nested roots, one-to-one and ambiguous mappings, drive
letter changes, per-project overrides, no-op repeat, divergence, interruption,
disk full, locks, unknown formats, active Codex, missing or unreadable catalogue
and incomplete cloud delivery. Test observable user outcomes, not only file
counts. macOS mutation remains gated by its unproven detector.

## Decisions still needed

- What operations are acceptable to prove a portable catalogue and what, if
  anything, may change in current database restrictions after those experiments?
- What response-time goals and representative hardware should be used for full
  transfer, delta and first responsive start? Record measurements before making
  numerical promises.
- Which portions of user plugins and local history belong in an explicit full
  backup, and how should a person select or exclude them?

See the local working tasks CS-576–CS-589 for staged work and dependencies. The
working task file is gitignored; this draft is the reviewable tracked candidate.
