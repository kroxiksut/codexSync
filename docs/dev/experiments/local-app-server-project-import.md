# Local App Server project import experiment

## Confirmed paired import

In the window, open **Projects → Import projects** on the receiving
computer. A successful interactive full sync also offers this dialog when
the registry reports projects or assignments to review. Choose a source,
inspect each folder and chat, and uncheck projects to leave for later.
Projects with conflicts or missing histories cannot be selected. If Codex
is open, close it and choose **Refresh** to get a new plan.

Choose **Import selected** and confirm the displayed changes. The window
shows the backup location and refreshes the project list after success.
Use **Later** to dismiss the proposal. Reopen it from Projects at any time.
Scheduled jobs never confirm imports on the user's behalf.

With Codex closed on the receiving PC, run
`python -m codexsync -c <config> projects import --source-machine <peer>`.
Use `--dry-run` for a preview. Review every READY project and folder before
answering yes. Each folder gives Codex access to its contents. New folders
start empty. Projects marked REVIEW_REQUIRED stay pending.

This command backs up the local profile and adds project IDs,
roots, chat assignments and sidebar entries in one SQLite transaction. It
temporarily switches the main database from WAL to rollback journaling for
the multi-file commit. It requires one identifiable sidebar order and a
desktop database in DELETE journal mode. Ordinary sync stays read-only for
project records. An interrupted process can leave empty folders or the main
database in rollback mode. Check the preview and backup before retrying.

The paired probe passed with two original histories and an empty project
on App Server 0.177.4. The Desktop catalogue in that probe is synthetic.
The user later confirmed that the projects created by a paired CLI import
appeared in Codex Desktop on the receiving computer. The probe does not exercise that sidebar.

## Scope

Tested on 2026-12-15 with Windows 10 build 19045 and Codex CLI 0.177.4.
The installed desktop package was 26.1209.5187.0. All requests went over
stdio to App Server processes with fresh synthetic profiles, a loopback-only
model provider, and no credentials. No model turn was started. Test data
and writes by App Server were restricted to the scratch profiles.

The CLI's generated schema exposes the project methods as experimental.
A stable-session request to `project/list` was rejected with `-32600`.
See the [App Server documentation](https://learn.chatgpt.com/docs/app-server)
and the [protocol source](https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/src/protocol/common.rs).

Run `python scripts/probe_local_project_import.py` from the checkout to
repeat the transfer, empty-project, retry, and confirmation tests. The
script creates its own scratch profiles below `.tmp-tests`. It also models
an existing strict desktop profile with a synthetic desktop catalogue.

## Observations

| Test | Result |
| --- | --- |
| First import with two synthetic histories and two mapped target roots | `project/import` created a project with a different local ID and assigned both original thread IDs. Both histories were readable. |
| Repeat, restart and empty project | The same idempotency key returned the same target ID. The project and assignments survived an App Server restart. An empty project was listed with no threads. |
| Missing thread | The import returned `thread not found` and left no new project or partial assignment in the fixture. |
| Late-arriving history | Repeating a completed `project/import` did not assign the newly arrived thread. `thread/metadata/update` assigned it explicitly. A later retry of the original import did not reverse an independently changed assignment. An archived history stayed archived and byte-for-byte unchanged after assignment. |
| Missing root | App Server accepted the absolute root path and left the directory absent. Creating the proposed directory after confirming the plan succeeded before import. |
| Declined or changed plan | A confirmation-flow probe left folders, projects and assignments untouched when no confirmation was given or the planned thread set changed. Confirmation of the exact plan created only its missing root and then assigned both threads. |
| Different working directory | Import preserved the source thread working directory even when it did not exist on the target. An explicit `thread/resume` with the mapped target directory changed the saved directory and kept the thread ID and project. It also appended a record to the rollout, so resume is unsuitable as an incidental import step. |

## Proposed confirmation

After receiving histories, show a project import plan for the destination.
Display each project, its target folders, folders to create, chats ready for
assignment, and chats still waiting to be indexed. Include empty projects.
Require confirmation of that exact plan before creating any directories or
asking App Server to import or assign. Declining leaves the plan pending
and allows it to be regenerated later.

Only create a directory at a resolved target path shown in the approved
plan. If the mapping is unclear, request a local destination before offering
confirmation. Detect an existing file or an unexpected path change before
applying. Creating a folder provides a place for project files. File
synchronization is a separate operation. Recheck project IDs, existing
assignments and expected roots for each retry. A chat assigned to a different
project requires review. A failed or partial apply must report the effects
that already happened and preserve the ability to retry.

The CLI can read this proposal now. With the strict SQLite profile enabled,
run `codexsync -c <config> projects import-preview --source-machine desktop`
on the receiving machine. Use the publishing machine's actual ID. The
preview includes destination paths, folders that would be created, and
per-chat readiness. Use `--json` for structured output. It does not start
App Server or apply an import.

Previews mark matching names under different identities, conflicting
destination mappings, linked paths and missing or ambiguous histories for
review. Projects can share a folder already shared on the source machine.
Replacing an existing directory changes the plan ID even when the path
is the same. A running Codex or unknown process state makes the preview
provisional. A protected state, backup, or coordination directory is never
proposed as a target.

The SQLite observation also handles a reused WAL on Windows. The source
reader validates the current frames, both copies of the shared-index
header, and the final committed frame before ignoring the old tail.
The regression uses a real SQLite WAL reset and tests damaged evidence as
well. A read-only check on the source computer then returned an available thread catalogue
after the previous reader had refused its recycled WAL.

## Desktop acceptance test

### Two-machine pilot

On 2026-12-15 both Windows machines passed preflight without failures.
A chat in an existing project moved from a desktop to a laptop, and a new
message in the same chat returned to the desktop under the same thread ID.
On the laptop the proposal included a project with one chat and an empty
project from the desktop. The proposal identified destination directories to
create. The subsequent full sync reported zero added projects and two
chats whose project was not registered locally. The receiving sidebar
did not show either project.
The history handoff passed in this first run. A later confirmed paired CLI
import made the projects visible on the laptop. The first run used only the
read-only preview and ordinary sync.

### Isolated desktop acceptance

The App Server probe produced no `.codex-global-state.json` or
`.codex-global-state.sqlite` in the synthetic destination. Successful API
reads and restarts verify backend persistence. When the fixture starts
with a pre-existing, consistent desktop catalogue, the API-only import
leaves it unchanged. The strict reader then refuses the divergent catalogue
with `desktop local-projects differs from the native catalogue`. This is a
reproducible reason to reject the App Server-only approach.
[OpenAI Codex issue 54482](https://github.com/openai/codex/issues/54482)
reports a distinct desktop project assignment cache and reversions after
App Server changes on earlier desktop versions.

Acceptance requires the imported project, its chats and the empty project
to appear in the sidebar, stay visible after restarting Codex Desktop, and
remain duplicate-free after a repeated transfer. Also verify the actual
working folder when continuing a transferred chat. These checks are useful
when testing a new Codex Desktop version.

## Supported desktop entry points

The [desktop deep links](https://learn.chatgpt.com/docs/app/commands) can
open a local chat or start one with a working folder. They do not expose
project registration or assignment of existing local chats.
[Desktop handoff](https://learn.chatgpt.com/docs/remote-connections) requires
a matching saved project on the destination. The [desktop importer](https://learn.chatgpt.com/docs/import)
describes sources from other agents and does not provide a Codex-to-Codex
project format. None of these entry points completes the two-machine pilot.
