# Synthetic handoff baseline

Run `python scripts/experiments/benchmark_handoff.py --count 720 --turns 10`
from the project root. The script creates disposable profiles under
`.local-research`, runs the local publication, reception and one-chat delta,
then removes its temporary directory. It uses a stopped-process test double
only for those generated profiles. It never starts Codex.

Windows observations with Python allocation tracing enabled

| Chats | Fixture bytes | Plain copy | Publish | Receive | Delta publish |
| --- | ---: | ---: | ---: | ---: | ---: |
| 50 | 18,921 | 0.086 s | 10.739 s | 8.248 s | 7.600 s |
| 720 | 272,181 | 0.499 s | 74.412 s | 68.307 s | 82.934 s |

For 720 chats the traced Python peak was 47.3 MB for publication, 17.2 MB for
reception and 67.3 MB for the delta. The delta wrote one chat. These are warm
local filesystem measurements on small synthetic files. Progress spans can
overlap and do not account for all elapsed time. Fixture sizes are not OS
read/write counters. The measurements exclude cloud transport, real Codex
startup and indexing. No performance budget is established from this run.

## Process I/O baseline after the visibility check

On Windows, 720 generated chats (721 files including global state), 272,181
fixture bytes, ten turns each. Python allocation tracing was enabled.

| Run | Seconds | Process read bytes | Process written bytes | Parent peak bytes |
| --- | ---: | ---: | ---: | ---: |
| Publish | 77.547 | 4,281,779 | 2,469,411 | 47,185,232 |
| Receive | 89.215 | 6,197,860 | 3,063,185 | 17,130,294 |
| One-chat delta | 98.532 | 11,177,885 | 2,139,651 | 67,351,833 |

Plain copy took 0.544 seconds. These are warm local runs with generated data.
The Windows process I/O counters include logical device I/O by the parent
process and exclude child processes. They are not physical disk or cloud
transfer counters. On Linux the optional counters use /proc/self/io character
counts, which include reading the counters themselves. Unsupported systems
report null. Progress spans do not account for all elapsed time. The delta
measurement wrote one chat; the remaining time includes planning and checks.
Codex startup, indexing, cloud transport and cold-cache behavior remain
unmeasured. No performance target is inferred from this run.

## Parallel preparation of semantic manifest entries

The comparison used 720 generated chats, ten turns each, and a fresh pair of
profiles for each Windows run. The operating system file cache was warm.
Python allocation tracing was disabled for both runs. Timing wrappers counted
catalogue scans, JSONL parse calls, transfer verification and semantic manifest
publication. The earlier traced run measured a first delta at 98.532 s and
its memory peak at 67,351,833 bytes. That run used a different timing setup.

| Run | Chats written | Elapsed before | Elapsed after | Semantic manifest before | Semantic manifest after |
| --- | ---: | ---: | ---: | ---: | ---: |
| Publish | 720 | 71.221 s | 38.177 s | 51.882 s | 18.539 s |
| Receive | 720 | 66.299 s | 47.855 s | 48.162 s | 28.627 s |
| First one-chat delta | 1 | 81.002 s | 40.914 s | 58.324 s | 19.065 s |
| Repeat without edits | 0 | 23.273 s | 22.559 s | 0.916 s | 1.103 s |

Plain copy took 0.744 s and 0.544 s on the two runs. First-delta parent process
I/O was 11,177,975 bytes read and 2,139,650 written before, and 11,807,526
bytes read and 2,139,641 written after. Publication now rechecks the previous
metadata entry immediately before replacing it.

The first delta updates the publishing machine's observations of the receiving
machine for the shared chats, so it pays the cost of flushing many metadata
entries while writing one chat. Staging those independent entries in bounded
parallel batches reduces the time spent waiting on the metadata writes. Each
entry still gets a file flush, staged read-back and serial atomic replace.
Chat read-back took about 0.2 s for publication and 0.001 s for the first
delta in both runs. The five catalogue passes in that delta took 13.507 s
before and 13.249 s after. There were 721 JSONL parse calls in the first
delta and one in the repeat without edits.

To collect the expanded diagnostic report run
`python scripts/experiments/benchmark_handoff.py --count 720 --turns 10 --no-tracemalloc --detail --repeat-unchanged`.
The report includes enumeration, file-stream hashing, parsing of plain and
compressed sessions, preparation, application, verification, transfer counts
and process I/O. It also measures the time to the first synthetic progress
event and separately reads the compressed mirror without parsing or hashing.
Diagnostic method timings can overlap and include stream I/O. Omit
`--no-tracemalloc` for a separate parent Python allocation measurement.
The benchmark covers local filesystem work and starts with an empty
application cache. Cold OS cache, cloud transport and actual Codex startup or
indexing remain unmeasured.
