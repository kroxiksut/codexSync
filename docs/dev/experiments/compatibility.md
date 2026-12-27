# Compatibility and data boundaries

## Evidence and limits

| Area | Supported or observed | Limit |
| --- | --- | --- |
| Codex state | The state adapters recognize the recorded schemas in `guardian_schema`; SQLite observations inspect table shapes and sidecars. | A recognized shape does not establish Codex UI behavior or cross-version compatibility. Unknown schemas and unreadable stores remain indeterminate. |
| Platforms | Windows and macOS are intended targets. Linux observations are experimental. | Writes require the safety gate and a proven process detector. See D-029 and the macOS detector experiment. |
| Sync manifest | `codexsync-sync-manifest-v2` keeps separate machine baselines. Unversioned legacy files without a machine baseline are treated conservatively as a first sync. | Explicit unknown formats and mismatched data versions are refused. Preserve the file for a compatible reader. |
| Session mirror | Semantic manifests use `codexsync-semantic-manifest-v1`; sessions may be plain or in supported containers. | A manifest is metadata. Container support depends on the interpreter. Unknown or damaged data cannot establish ancestry. |
| SQLite | State backups can contain database, WAL and SHM bytes while Codex is stopped. | Do not transplant databases between versions or machines. The write envelope in AGENTS.md remains binding. |

## Recovery boundaries

The session mirror does not contain a full `.codex` backup. The separate
state-backup workflow selects sessions, state, settings, rules, skills,
memories, automations and recognized database files. It excludes named secret
files at any depth. Review the selected files and destination before backing
up: arbitrary settings or plugin files may themselves contain credentials.
Do not assume the default selection includes installed plugins or all local
history. Keep plugin installation and any additional local history under a
separate, reviewed backup policy.

Restore only from a verified backup with Codex closed. Check the installed
Codex version, schema and sidecars before considering database recovery.
Project registry changes and database migration require separate evidence and
owner approval. No real Codex startup or indexing was measured for this
review.
