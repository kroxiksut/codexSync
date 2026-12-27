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
