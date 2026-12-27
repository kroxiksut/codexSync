# SQLite project import research

## Scope and evidence

Reviewed the local PR snapshot at `bfc5c68` in `.local-research`. Its current
branch includes a separate, confirmed project import workflow. No Codex process,
real profile, database or shared service was changed. The snapshot's remote
state was not checked. The experiment below measures codexSync's JSONL scanner
only. Codex startup, indexing and UI visibility remain unmeasured.

## Findings

| Approach | Evidence and limits |
| --- | --- |
| Existing `same_path` | Copies session files. A matching catalogue path does not prove that Codex opens the latest page. |
| Codex rebuild | Existing explicit catalogue request can leave startup stuck if interrupted. Ordinary sync must not request it. |
| PR snapshot | `desktop_import.commit` attaches the desktop database to `state_5.sqlite`, changes journal mode, and updates `threads.project_id` in `_write`. It also inserts project records and changes desktop settings. This exceeds the current write envelope. |
| Cold database copy | Compatibility, WAL handling and preservation of destination-only history are unproven. Do not copy a live database or enable this path. |

The PR checks schema, takes backups and attempts rollback. A process crash
between journal-mode changes and restoration still needs a recovery experiment.
Its project import is not evidence that a new chat or its latest page appears
in Codex. The local project rules prohibit writing project records or thread
rows for this purpose. No PR code was enabled or executed against Codex.

## Synthetic scanner baseline

Run `python scripts/experiments/benchmark_session_catalog.py` from the repository
root in the project environment. It creates and removes its own temporary
JSONL files. The generated inputs have ten short turns per file. Measurements
include Python tracing overhead. Peak memory covers traced allocations in the
parent process only. Files were just generated, so these are warm filesystem
measurements, not cold indexing or realistic large-history timings.

| Files | Bytes | First scan | Repeat | Parent peak, first / repeat |
| --- | ---: | ---: | ---: | ---: |
| 50 | 45,350 | 0.222 s | 0.205 s | 998,882 / 281,313 B |
| 720 | 653,040 | 2.967 s | 2.872 s | 1,687,666 / 1,598,296 B |
| 3,709 | 3,364,063 | 17.456 s | 16.979 s | 8,252,983 / 9,207,077 B |

Observed on Windows, Python 3.12.9, Python SQLite 3.45.3. SQLite was not used
for the scanner measurement. To establish Codex indexing cost, an authorized
isolated profile and a separately controlled Codex instance are required.
No such run was performed. Measure first start, repeat start, delta, page
selection and rollback there before considering any change to the write rules.
