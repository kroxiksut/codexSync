# What the catalogue can tell us after a handoff

**CS-579, CS-580 and CS-591, 2026-12-29.** On every tested size a continuation
added one file and left the number of chats unchanged. All IDs were listed,
the backfill row still said `complete` and one catalogue path now named an
older page. Repeating the check produced the same warning. A matching path in
the positive control tells us where the row points. Which turn Codex displays
remains unknown.

## Reproduce the offline check

Run the [experiment](../../../scripts/experiments/catalogue_evidence.py) in a
local checkout with Python 3.11+ and SQLite serialization support.

```sh
python -m scripts.experiments.catalogue_evidence --counts 4
python -m scripts.experiments.catalogue_evidence
```

The short command runs the controls and a four-chat example. The default runs
the controls, a 50-chat example, cases around 720 entries and the larger file count from the
[Ubuntu trial](../handoff-design-draft.md#the-outcome-to-deliver). Each line
of output is a JSON object. The first records the environment and marks
unmeasured Codex timings `null`. Data rows leave `latest_turn_opened` unknown,
including when every catalogue path matches.

Each control and each empty or populated series starts in a new `cs579-*`
directory under the working directory.
The script accepts counts only. It never takes a profile path, launches Codex,
calls a service or uses credentials. The read-only checks compare relative
file names, modification times and SHA-256 digests before and after each
observation. A change invalidates the run. The temporary directory is removed
on exit and its absence is checked on success. The
[failure tests](../../../tests/test_catalogue_evidence.py) include a sidecar
appearing during observation, a neighbouring file that must survive cleanup
and an equal-sized set of projection IDs belonging to the wrong chat.

### Inputs and scope

- Each initial JSONL file contains session metadata and a numbered synthetic
  turn. Message sizes cycle through 32, 512 and 8,192 bytes. There is one
  child thread, one archived thread and a separate ID for the target's own
  chat. Active paths follow `sessions/2026/01/DD/`. The archive uses
  `archived_sessions/`. The same synthetic Windows-style `cwd` is used on
  every run.
- `profile/state_5.sqlite` contains minimal `threads(id, rollout_path,
  archived, name, title)` and `backfill_state(id, status)` tables. An empty
  catalogue has zero thread rows. A populated one has one named row per chat,
  an absolute path within this profile and the expected archive flag.
  `profile/thread_history_2.sqlite` supplies a single
  `thread_history_projection_state(thread_id)` membership. These are fixture
  schemas. The numbers in the filenames do not certify a Codex build.
- After the first populated scan and its repeat, the fixture adds a 437-byte
  continuation for the first thread. Its `history_base` names the same ID,
  ordinal 2 and the initial file's byte length. The catalogue and projection
  stay unchanged. Both subsequent observations rescan the entire profile.
  `retry` repeats the diagnostic without a second file change. It does not
  simulate recovery from a crash.
- The WAL control builds a disposable SQLite database with committed rows
  still in its WAL, copies the generated main file and sidecars into a fresh
  fixture, and closes the fixture writer before observation. The negative
  control omits SHM. Only the in-memory SQLite observer reads these sets.
  The separate name reader is skipped on WAL inputs.

## Observed results

Windows 10 build 19045, Python 3.12.9, Python SQLite 3.45.3. The checkout
declared 0.2.0a2 with local changes based on `f05dff6`. Installed package
metadata still said 0.2.0a1. The invocation used the checkout's source.

Each cell gives **JSONL scan / SQLite observation plus path comparison** in
milliseconds, rounded to the nearest millisecond. The table shows the final
run with identity checks and warm files. Generating the fixtures and reading them for the integrity check
primed the cache. Timings exclude fixture creation, the separate name query,
fingerprints and cleanup. The empty and populated cases use separate profiles.

| Initial chats and files | Initial JSONL bytes | Empty | Populated | Repeat | Added page | Retry |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | 152,780 | 85 / 64 | 76 / 162 | 85 / 164 | 90 / 173 | 99 / 171 |
| 719 | 2,266,820 | 1,298 / 66 | 1,272 / 681 | 1,233 / 529 | 1,437 / 678 | 1,585 / 613 |
| 720 | 2,275,260 | 1,450 / 75 | 1,547 / 567 | 1,632 / 788 | 1,829 / 627 | 1,720 / 1,409 |
| 721 | 2,275,540 | 1,749 / 78 | 1,641 / 1,069 | 1,680 / 561 | 1,349 / 539 | 1,419 / 481 |
| 3,709 | 11,717,620 | 9,430 / 93 | 8,765 / 2,174 | 9,100 / 2,324 | 7,132 / 1,981 | 6,900 / 1,929 |

Every empty catalogue left all chats unlisted. After the added page, the
largest profile had 3,710 files, 3,709 rows and zero unlisted chats. Exactly
one path differed from the latest page. `older_pages` counts that same path
within `elsewhere`, so summing the two would double-count the affected chat.
The times measure codexSync diagnostics only. They cannot explain the earlier
stall at 720 rows or estimate Codex indexing cost.

| Four-chat control | Result |
| --- | --- |
| Absent database | `ABSENT`. Missing-chat count unknown. |
| Only the destination's original row | One name retained and three chats unlisted. |
| Catalogue names the continuation | Five files, four chats, no path discrepancy. |
| Row names a different chat's file | One path discrepancy, zero known older pages. |
| Row points outside this profile | One unknown path. |
| Two different initial files with the same ID | Two unresolved files. Three chats remain comparable. |
| Only the continuation survives | One unresolved file even though its path matches. |
| Unknown `threads` columns | `INDETERMINATE`, `CATALOG_SHAPE_UNKNOWN`. |
| Stable database, WAL and SHM | Four rows and `complete` recovered from the observed set. |
| Nonempty WAL without SHM | `INDETERMINATE`, `WAL_WITHOUT_SHARED_INDEX`. Missing-chat count unknown. |

The projection fixture establishes membership only. The
[earlier compressed-history experiment](compressed-chats.md#record) observed
stale turns after replacing file contents under a projection on one Linux
build. The diagnostic here cannot establish projection offsets, page-chain
continuity or the turn actually opened.

## Options for the owner

| Candidate | First transfer | Delta | Nonempty destination | Decision boundary |
| --- | --- | --- | --- | --- |
| Documented local import | No supported entry point established in the local material reviewed. | Untested. | Untested. | Require a documented mechanism within the local-files and no-API rules. |
| Existing `same_path` | Synthetic file delivery is covered by the [handoff tests](../../../tests/test_acceptance_handoff.py). An empty catalogue can still list zero chats. | The added file leaves one path stale in every populated series. | The handoff tests retain a third machine's own chat. The one-row control shows why paths for incoming files still need checking. | Retain file transfer and explicit warnings. UI visibility remains unverified. |
| Compatible cold database snapshot | No cross-build or cross-OS compatibility established. | No supported reconciliation of WAL, paths and projections. | Whole-file replacement risks losing destination-only rows and local state. | Keep disabled. The WAL controls test reading only. |
| Catalogue built by Codex in isolation | No isolated Codex launch performed. | No measured indexing, projection refresh or time to open a chat. | Preservation of existing history and rollback unverified. | Keep automatic rebuild disabled under [D-032](../DECISIONS.md#d-032-a-sync-never-asks-codex-to-rebuild-its-chat-list-codexs-state-can-be-checked-and-repaired). |

**Recommendation for owner review.** Retain the current file handoff and
diagnostic limits. Keep all four options unproven for opening the latest turn.
The [PR review](sqlite-pr3-review.md) explains why project import falls outside
the existing SQLite write rules. This experiment authorizes no new database,
index or project-registry operation.

An eventual isolated runtime trial needs a recorded desktop and bundled
Codex version, OS, SQLite schema and sidecar state on both ends. Check a fresh
and a nonempty destination, a return trip across operating systems, the latest
visible turn and project binding after a delta, and a retry after interruption.
Record first responsive start, repeated start and time to open the chat
separately. Verify restoration against the original disposable profile after
each case. Temporary fixture cleanup here establishes no rollback guarantee
for an application profile.
