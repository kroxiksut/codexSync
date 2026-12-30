# Sync outcomes and direction policy

The completed full-sync result exposes five observations through
`HandoffResult.assessment`. CLI and the window show them, and the watcher uses
the same assessment to decide whether attention is needed.

| Observation | Evidence |
| --- | --- |
| Delivery | Matching file and publication fingerprints for pending handoffs. An explicit run with undelivered data remains deferred. |
| Application | Completed phases, acknowledged generations, held work, and failed phases. |
| Catalogue | Local catalogue paths compared with available files. An unavailable check is unknown. |
| Freshness | A peer's last report and publication date. Its current local state is unknown. |
| Readiness | Unknown until the actual Codex interface opens the intended latest history. |

## Direction policy

| Phase | bidirectional | to_local | to_cloud |
| --- | --- | --- | --- |
| Settings and chat files | Both sides | Local | Cloud |
| Project merge | Local state and publication | Local state | Publication |
| Archive follow | Local catalogue | Local catalogue | None |
| Chat names | Local catalogue and publication | Local catalogue | Publication |
| Project-file report | Publication | Read only | Publication |
| Incoming acknowledgement | After confirmed delivery and completed phases | Deferred | None |

A local-only project merge keeps a machine-local receipt under the configured
temporary directory. The receipt is bound to the two roots and records the
state hashes around an interrupted merge. An ambiguous interrupted state stops
the next merge. The next permitted publication carries the receipt's accepted
versions and removal state. Keep the temporary directory until then.

## Publication receipts

Handoff v2 includes exact hashes of this machine's project, chat-name and
project-file publications when present. Receivers wait for these alongside
file hashes. Metadata-only changes announce a new handoff. A later handoff
can supersede an earlier one when it acknowledges it and covers its file
paths and publication kinds. Legacy v1 records carry file hashes only and
cannot prove metadata delivery. Older clients may reject v2 records.

The receipt proves delivery of the announced bytes. It cannot prove the
source machine has made no later local changes. A changed publication without
a corresponding new handoff remains unconfirmed until the source syncs again.

Disk-full and cross-device tests inject operating-system errors into
synthetic profiles on one volume. They check preservation and acknowledgement
behavior. They do not establish behavior on two physical volumes or in Codex.
