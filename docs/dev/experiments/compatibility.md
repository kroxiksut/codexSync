# Compatibility and data boundaries

## Evidence and limits

| Area | Supported or observed | Limit |
| --- | --- | --- |
| Codex state | The state adapters recognize the recorded schemas in `guardian_schema`; SQLite observations inspect table shapes and sidecars. | A recognized shape does not establish Codex UI behavior or cross-version compatibility. Unknown schemas and unreadable stores remain indeterminate. |
| Windows 10+ | The native process detector participates in the cold-sync gate. | The synthetic compatibility checks exercise file behavior on Windows. Codex startup and UI behavior still need a recorded build and profile. |
| macOS on Apple Silicon | Intended target for reads and CI. The desktop detector still needs a live observation. | The safety gate refuses mutation while process detection is unproven. See the [macOS detector experiment](process-detector-macos.md). |
| Linux, Ubuntu 26.04 | The detector was observed with desktop build `26.1002.52244`. A separate experiment on desktop `26.1013.40934` with bundled Codex `0.163.0-alpha.10.2` observed zstd rollouts and history projection. | Linux is experimental. These are build-specific observations. The compressed-history experiment still requires an end-to-end handoff check. See the [Linux detector observation](process-detector-macos.md#linux) and [compressed chats](compressed-chats.md). |
| Sync manifest | `codexsync-sync-manifest-v2` keeps separate machine baselines. Unversioned legacy files without a machine baseline are treated conservatively as a first sync. | Explicit unknown formats and mismatched data versions are refused. Preserve the file for a compatible reader. |
| Session mirror | Semantic manifests use `codexsync-semantic-manifest-v1`. The chat payload can be plain JSONL or use a supported container. Python 3.14+ reads Codex's zstd rollouts. | A manifest is metadata. A newer semantic manifest entry is preserved and cannot establish ancestry in the older reader. |
| SQLite | State backups can contain database, WAL and SHM bytes while Codex is stopped. | Do not transplant databases between versions or machines. The write envelope in AGENTS.md remains binding. |

## Recovery boundaries

The session mirror does not contain a full `.codex` backup. The separate
state-backup workflow selects sessions, state, settings, rules, skills,
memories, automations and recognized database files. It excludes named secret
files at any depth. Review the selected files and destination before backing
up: arbitrary settings or plugin files may themselves contain credentials.
Keep the archive private. Codex's `config.toml` can contain tokens in settings
even when named secret files were excluded.

| Data | Copy and recovery |
| --- | --- |
| Settings | The state ZIP captures Codex's `config.toml`, `AGENTS.md`, rules and skills. Review settings in a private staging directory before applying them to a clean profile. Paths, plugin sources and credentials may need to be configured on the destination. |
| Standard and user-installed plugins | Configuration can carry declarations. Recovery is by reinstalling standard plugins from the configured marketplace and user plugins from the retained, trusted source at the recorded version. Keep separately reviewed source and version records for custom plugins. A `plugins/cache` marker only establishes cache presence, and the state ZIP excludes that cache. |
| Local chat history | Active and archived rollouts are selected, along with `session_index.jsonl` and recognized database families and sidecars, including `thread_history_*.sqlite`. Inventory any additional local history separately. Readers can use SQLite observations to check catalogue placement and projection. Complete history and destination UI behavior require validation on a disposable profile. |
| Automated recovery | `restore` consumes verified pre-overwrite snapshots. The separate `state-backup` ZIP has a manual recovery contract under [D-017](../DECISIONS.md#d-017-a-copy-of-codex-may-be-taken-on-a-schedule-and-it-waits-for-codex). Its archive manifest records member paths, sizes and hashes for verification in staging. |

Use a private, disposable destination and verify the selected files before
restoring with Codex closed. Preserve any destination profile before testing
replacement. Record the installed Codex version and check the schema and
sidecars before attempting database recovery. Project registry changes,
automated recovery and database migration require separate evidence and owner
approval.

## Evidence matrix

| Input | Handling | Evidence boundary |
| --- | --- | --- |
| Global state legacy-v1 / electron-v2 | Shape adapters validate references; unknown shapes remain indeterminate. | Schema recognition is not a Codex version guarantee. Project creation is supported only by the legacy adapter. |
| SQLite thread catalogue | Recognizes `threads(id, rollout_path, archived)` by table shape. Reads use an in-memory image built from stable database and WAL bytes. Writes remain limited to the three operations in AGENTS.md. | A nonempty WAL without SHM, a nonempty rollback journal, changing files, multiple catalogues and unknown runtime catalogue shapes are indeterminate. A matching path does not prove UI visibility. |
| Sync manifest v2 / unversioned legacy | Rejects unknown explicit formats and mismatched data versions. An unversioned unkeyed baseline starts a first sync without assigning its old entries to this machine. | [D-030](../DECISIONS.md#d-030-on-disk-formats-are-a-compatibility-promise-from-020a1) covers reading forward from 0.2.0a1. A 0.1.2 run can drop 0.2 baselines, so keep machines accessing a 0.2 workspace on 0.2. |
| Semantic manifest v1 | Reuses verified per-machine entries. The writer refuses to replace an unreadable or unsupported entry and can record independent sessions in the same batch. | Invalid or future-version evidence stays unavailable to the reader. |
| State backup v1 | Lists ZIPs by name and size. Retention matches the filename, manifest format, recorded machine and UTC timestamp before counting or deleting an old copy. | Unreadable and unsupported archives stay in the directory. Review the archived member hashes before restoration. |
| Session transfer v1 / handoff v1 / projects v1 | Versioned plans and publications are checked by their readers. | The formats do not establish Codex version compatibility or remote source freshness. |

The [frozen 0.2.0a1 workspace](../../../tests/fixtures/ws-a1/WRITTEN_BY.txt)
checks today's format readers against artifacts from the old writers.
[Synthetic future-version tests](../../../tests/test_compatibility_boundaries.py)
check byte preservation during semantic publication and ZIP retention.
These checks do not certify every Codex version and OS pairing. A runtime
acceptance run still needs the actual build, OS, SQLite schema, sidecar state,
first-start behavior and the latest visible turn. See the
[SQLite import research](sqlite-pr3-review.md) for what has been measured.

The [CS-573–575 research tasks](../../../tasks.ru.md) cover three remaining
checks. Inventory profile and mirror categories using aggregate sizes and
counts in CS-573. Evaluate archive granularity and delta transfer on synthetic
inputs in CS-574. Verify manifest hashes, destination preservation, plugin
reinstallation and visible history during a clean-profile recovery in CS-575.
