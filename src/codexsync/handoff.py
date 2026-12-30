"""Handing work from one machine to the next (CS-328, `D-018`).

The cold-sync protocol in `AI_RULES.md` is: close Codex on the machine you
worked on, let the cloud deliver, sync on the next machine, only then start
Codex there. This module is the record that makes the middle two steps
checkable instead of hoped for.

Each machine keeps **one file of its own** in ``[handoff] root_dir``, which
sits in the folder the cloud client syncs. Only that machine writes it, so two
machines never race for one file and a cloud client never has to invent a
"conflicted copy". A file says:

- whether the machine is ``working`` (Codex was seen running there) or has
  ``handed_off`` (a full sync finished after Codex closed);
- the id of its last handoff, and a fingerprint of the cloud copy as that
  handoff left it -- one size and SHA-256 per file, keyed by the SHA-256 of
  the path, so no path or session id is written out;
- which handoff of every other machine it has already taken.

"Have I taken A's work?" is a question about an *id*, never about a clock:
two machines' clocks disagree, and `AI_RULES` §6 forbids reconciling them.
Times are recorded for people to read and decide nothing. A handoff of
another machine counts as delivered here once every file its fingerprint
names is present in the cloud copy with that size and hash -- which is how
the cloud is waited for without ever asking the cloud client anything
(`AI_RULES` §1).

The file is one self-verifying JSON document replaced in a single step, like
a `semantic_store` entry: a copy the cloud delivered half-written, or one
that landed under another machine's name, is reported and never believed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import stat
import time
import uuid
from typing import Any, Callable, Iterable, Sequence

from .filters import PathFilter
from .guardian_models import normalize_machine_id
from .models import AppConfig
from .runtime import SECRET_NAMES
from .scanner import scan_tree
from .version import PRODUCER_VERSION
from .fs_replace import replace_with_retry

LOG = logging.getLogger(__name__)

HANDOFF_FORMAT = "codexsync-handoff-v1"
PUBLICATION_HANDOFF_FORMAT = "codexsync-handoff-v2"
PUBLICATION_KINDS = frozenset({"projects", "chat_names", "project_files"})

#: Codex was seen running on this machine and it has not handed off since.
STATE_WORKING = "working"
#: The last full sync after Codex closed finished; the cloud copy holds it.
STATE_HANDED_OFF = "handed_off"
STATES = (STATE_WORKING, STATE_HANDED_OFF)

#: Session trees are semantic-owned and mirrored by `sessions apply`, not by
#: plain `sync`, so they are fingerprinted whatever `include_roots` says.
_SEMANTIC_ROOTS = ("sessions", "archived_sessions")
#: A payload being staged beside its destination is not part of any handoff.
_STAGING_GLOBS = ["**/*.codexsync.tmp"]


class HandoffError(ValueError):
    """A handoff file that cannot be believed."""


@dataclass(frozen=True, slots=True)
class FileMark:
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class HandoffRecord:
    machine: str
    state: str
    #: When ``state`` was entered, as this machine's clock said. For people.
    state_since_utc: str
    #: The id of the last completed handoff; empty before the first one.
    handoff_id: str = ""
    #: Counts this machine's handoffs, for people to read. Decides nothing.
    generation: int = 0
    handed_off_at_utc: str = ""
    #: Other machine -> id of its handoff this machine has taken.
    accepted: dict[str, str] = field(default_factory=dict)
    #: SHA-256 of a cloud-relative path -> what that file held at the handoff.
    files: dict[str, FileMark] = field(default_factory=dict)
    producer_version: str = PRODUCER_VERSION
    #: Exact independently published metadata files belonging to this machine.
    publications: dict[str, FileMark] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        body = {
            "format": PUBLICATION_HANDOFF_FORMAT if self.publications else HANDOFF_FORMAT,
            "machine": self.machine,
            "state": self.state,
            "state_since_utc": self.state_since_utc,
            "handoff_id": self.handoff_id,
            "generation": self.generation,
            "handed_off_at_utc": self.handed_off_at_utc,
            "accepted": dict(sorted(self.accepted.items())),
            "files": {
                key: {"size": mark.size, "sha256": mark.sha256}
                for key, mark in sorted(self.files.items())
            },
            "producer_version": self.producer_version,
            **({"publications": {
                key: {"size": mark.size, "sha256": mark.sha256}
                for key, mark in sorted(self.publications.items())
            }} if self.publications else {}),
        }
        return {**body, "entry_digest": _digest(body)}


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    """Last publication seen here. The other machine may have newer local work.

    The working flag is the watcher's last report. Counts are files in a
    delivery check for this publication, or unknown if it was not checked.
    """

    machine: str
    handed_off_at_utc: str | None
    working: bool
    missing: int | None
    differing: int | None


@dataclass(frozen=True, slots=True)
class Board:
    """Every machine's handoff file as this machine can read it now."""

    records: dict[str, HandoffRecord]
    #: File name -> why it was not believed.
    unreadable: dict[str, str] = field(default_factory=dict)

    def own(self, machine: str) -> HandoffRecord | None:
        return self.records.get(machine)

    def case_twin(self, machine: str) -> str | None:
        """Another machine whose id differs from ``machine`` only in case.

        Windows and most cloud folders keep `Laptop.json` and `laptop.json` as
        one file, so the two would overwrite each other's handoff (CS-494).
        """
        for name in self.records:
            if name != machine and name.casefold() == machine.casefold():
                return name
        return None

    def others(self, machine: str) -> list[HandoffRecord]:
        return [record for name, record in sorted(self.records.items()) if name != machine]

    def pending(self, machine: str) -> list[HandoffRecord]:
        """Other machines' handoffs this machine has not taken yet."""
        own = self.records.get(machine)
        accepted = own.accepted if own is not None else {}
        return [
            record for record in self.others(machine)
            if record.handoff_id and accepted.get(record.machine) != record.handoff_id
        ]

    def working_elsewhere(self, machine: str) -> list[HandoffRecord]:
        """Other machines that were working and have not handed off since."""
        return [record for record in self.others(machine) if record.state == STATE_WORKING]

    def source_snapshots(
        self, machine: str, deliveries: Iterable[Delivery] = (),
    ) -> tuple[SourceSnapshot, ...]:
        """Report peers individually. Unreadable records stay in ``unreadable``.

        A load-only sync or a new working report changes the state timestamp
        without publishing anything. Only a handoff has a publication date.
        """
        checks = {(item.machine, item.handoff_id): item for item in deliveries if item.handoff_id}
        snapshots = []
        for record in self.others(machine):
            check = checks.get((record.machine, record.handoff_id))
            snapshots.append(SourceSnapshot(
                machine=record.machine,
                handed_off_at_utc=(record.handoff_id and record.handed_off_at_utc) or None,
                working=record.state == STATE_WORKING,
                missing=check.missing if check else None,
                differing=check.differing if check else None,
            ))
        return tuple(snapshots)


@dataclass(frozen=True, slots=True)
class Delivery:
    """How much of one handoff's fingerprint the cloud copy here matches."""

    machine: str
    handoff_id: str
    total: int
    missing: int
    differing: int

    @property
    def delivered(self) -> bool:
        return self.missing == 0 and self.differing == 0

    @property
    def arrived(self) -> int:
        return self.total - self.missing - self.differing


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def case_twin_message(machine: str, other: str) -> str:
    return (
        f"machines {machine!r} and {other!r} have ids that differ only in case; Windows and most "
        "cloud folders keep their files as one. Give one of them another identity.machine_id."
    )


def machine_key(machine_id: str | None) -> str:
    key = normalize_machine_id(machine_id, allow_unknown=False)
    if key is None:
        raise HandoffError("a handoff needs a non-empty identity.machine_id")
    return key


def _digest(body: dict[str, Any]) -> str:
    text = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def path_key(relative_path: str) -> str:
    return hashlib.sha256(relative_path.replace("\\", "/").encode("utf-8")).hexdigest()


def record_path(root: Path, machine: str) -> Path:
    return root / f"{machine}.json"


def _parse(raw: Any, *, expected_machine: str) -> HandoffRecord:
    if not isinstance(raw, dict):
        raise HandoffError("not a JSON object")
    if raw.get("format") not in (HANDOFF_FORMAT, PUBLICATION_HANDOFF_FORMAT):
        raise HandoffError(f"unknown format {raw.get('format')!r}")
    declared = raw.get("entry_digest")
    body = {key: value for key, value in raw.items() if key != "entry_digest"}
    if declared != _digest(body):
        # Half-delivered by the cloud client, or edited by hand.
        raise HandoffError("digest does not match the contents")
    machine = body.get("machine")
    if machine != expected_machine:
        if isinstance(machine, str) and machine.casefold() == expected_machine.casefold():
            raise HandoffError(case_twin_message(expected_machine, machine))
        # A copy that landed under another machine's name is not adopted.
        raise HandoffError(f"file of {expected_machine!r} claims machine {machine!r}")
    state = body.get("state")
    if state not in STATES:
        raise HandoffError(f"unknown state {state!r}")
    try:
        publications = {}
        if body["format"] == PUBLICATION_HANDOFF_FORMAT:
            values = body.get("publications")
            if not isinstance(values, dict) or not values or not set(values) <= PUBLICATION_KINDS:
                raise HandoffError("invalid publication receipt")
            for key, value in values.items():
                size, sha = value["size"], value["sha256"]
                if (type(size) is not int or size < 0 or not isinstance(sha, str)
                        or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha)):
                    raise HandoffError("invalid publication fingerprint")
                publications[key] = FileMark(size, sha)
        elif "publications" in body:
            raise HandoffError("a v1 handoff cannot carry publication receipts")
        accepted = {str(k): str(v) for k, v in dict(body.get("accepted") or {}).items()}
        files = {
            str(key): FileMark(int(value["size"]), str(value["sha256"]))
            for key, value in dict(body.get("files") or {}).items()
        }
        generation = body.get("generation", 0)
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise HandoffError("generation must be a non-negative integer")
        return HandoffRecord(
            machine=str(machine),
            state=str(state),
            state_since_utc=str(body.get("state_since_utc", "")),
            handoff_id=str(body.get("handoff_id", "")),
            generation=generation,
            handed_off_at_utc=str(body.get("handed_off_at_utc", "")),
            accepted=accepted,
            files=files,
            producer_version=str(body.get("producer_version", "")),
            publications=publications,
        )
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, HandoffError):
            raise
        raise HandoffError(f"malformed field: {exc}") from exc


def read_board(root: Path) -> Board:
    """Read every machine's file. Reads only; a bad file is reported, not fatal."""
    records: dict[str, HandoffRecord] = {}
    unreadable: dict[str, str] = {}
    try:
        entries = sorted(root.iterdir())
    except FileNotFoundError:
        return Board({})
    except OSError as exc:
        return Board({}, {str(root): str(exc)})
    for entry in entries:
        if entry.suffix != ".json" or entry.name.startswith("."):
            continue
        try:
            if not stat.S_ISREG(entry.stat().st_mode):
                continue
            raw = json.loads(entry.read_text(encoding="utf-8"))
            records[entry.stem] = _parse(raw, expected_machine=entry.stem)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, HandoffError) as exc:
            unreadable[entry.name] = str(exc)
    return Board(records, unreadable)


def write_record(root: Path, record: HandoffRecord) -> Path:
    """Replace this machine's file in one step, staged beside it."""
    root.mkdir(parents=True, exist_ok=True)
    target = record_path(root, record.machine)
    staging = root / f".{record.machine}.{uuid.uuid4().hex}.codexsync.tmp"
    payload = json.dumps(record.to_json(), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    try:
        with staging.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(staging, target)
    finally:
        if staging.exists():
            try:
                staging.unlink()
            except OSError:
                LOG.warning("could not remove handoff staging file %s", staging)
    return target


#: Pauses before re-reading this machine's own handoff file that did not read.
OWN_READ_PAUSES = (0.2, 0.5, 1.0, 2.0)


def _read_own(
    root: Path, machine: str, sleep: Callable[[float], None] | None,
) -> tuple[Board, HandoffRecord | None]:
    """The board and this machine's record, never "no record" for one that is there.

    Rewriting a file that merely could not be read this moment (a cloud
    client holding it, half-delivered) would start this machine over: no id,
    nothing accepted -- every other machine's handoff pending again, and this
    one's own work no longer waited for (CS-502). So it is read again, and a
    file that stays unreadable refuses the write.
    """
    name = record_path(root, machine).name
    board = read_board(root)
    pauses = iter(OWN_READ_PAUSES)
    while name in board.unreadable or str(root) in board.unreadable:
        pause = next(pauses, None)
        if pause is None:
            if str(root) in board.unreadable:
                raise HandoffError(f"could not read the handoff folder {root}: {board.unreadable[str(root)]}")
            raise HandoffError(
                f"this machine's handoff file {record_path(root, machine)} cannot be read "
                f"({board.unreadable[name]}); it is not rewritten from nothing. If it stays so, "
                "remove it and the next sync starts a new record."
            )
        (sleep or time.sleep)(pause)
        board = read_board(root)
    return board, board.own(machine)


def mark_working(
    root: Path, machine: str, *, now: Callable[[], str] = now_utc,
    sleep: Callable[[float], None] | None = None,
) -> HandoffRecord:
    """Say that Codex is running here; the last handoff stays as it was."""
    _board, own = _read_own(root, machine, sleep)
    own = own or HandoffRecord(machine, STATE_HANDED_OFF, "")
    if own.state == STATE_WORKING:
        return own
    record = HandoffRecord(
        machine, STATE_WORKING, now(), own.handoff_id, own.generation, own.handed_off_at_utc,
        dict(own.accepted), dict(own.files), own.producer_version, dict(own.publications),
    )
    write_record(root, record)
    return record


def record_handoff(
    root: Path,
    machine: str,
    *,
    files: dict[str, FileMark],
    taken: Iterable[HandoffRecord],
    new_handoff: bool = True,
    publications: dict[str, FileMark] | None = None,
    now: Callable[[], str] = now_utc,
    sleep: Callable[[float], None] | None = None,
) -> HandoffRecord:
    """Write a finished full sync: what was taken and, if anything, what was handed off.

    ``new_handoff`` is whether this machine wrote to the cloud copy. Only then
    does it get a new id and fingerprint; otherwise the previous handoff is
    kept exactly, because a new id would make every other machine wait for
    the "delivery" of what it already holds.
    """
    _board, own = _read_own(root, machine, sleep)
    accepted = dict(own.accepted) if own is not None else {}
    for other in taken:
        if other.handoff_id:
            accepted[other.machine] = other.handoff_id
    moment = now()
    if new_handoff or own is None:
        handoff_id = uuid.uuid4().hex if new_handoff else ""
        generation = (own.generation if own is not None else 0) + (1 if new_handoff else 0)
        handed_off_at, kept_files = (moment, dict(files)) if new_handoff else ("", {})
    else:
        handoff_id, generation = own.handoff_id, own.generation
        handed_off_at, kept_files = own.handed_off_at_utc, dict(own.files)
    record = HandoffRecord(
        machine=machine,
        state=STATE_HANDED_OFF,
        state_since_utc=moment,
        handoff_id=handoff_id,
        generation=generation,
        handed_off_at_utc=handed_off_at,
        accepted=accepted,
        files=kept_files,
        publications=dict(publications or {}) if new_handoff else dict(own.publications if own else {}),
    )
    write_record(root, record)
    return record


class Fingerprinter:
    """Sizes and hashes of the cloud copy, re-hashing only what changed.

    A delivery wait asks every few seconds; a file whose size and mtime have
    not moved since the last look is not read again.
    """

    def __init__(self, *, sleep: Callable[[float], None] | None = None) -> None:
        self._cache: dict[str, tuple[int, int, str]] = {}
        self._sleep = sleep

    def files(
        self, cfg: AppConfig, *, strict: bool = False, wanted: Iterable[str] | None = None,
        fresh: bool = False,
    ) -> dict[str, FileMark]:
        """``strict`` is for this machine's own handoff: a file that cannot be
        read is retried briefly and then raises ``HandoffError`` -- skipping it
        would let another machine count the handoff delivered without it (CS-464).
        Only the own handoff follows this machine's roots and filters, since it
        says what this machine handed off.

        Checking another machine's handoff reads the whole cloud copy (CS-501):
        that machine's roots and filters may differ from these, and a file it
        named that this config filters out would never count as arrived.
        ``wanted`` (path keys) limits the hashing to what is being checked.
        ``fresh`` bypasses the timestamp cache before accepting a delivery.
        """
        cloud = cfg.paths.cloud_root_dir
        if strict:
            roots = list(dict.fromkeys([*cfg.targets.include_roots, *_SEMANTIC_ROOTS]))
            path_filter = PathFilter([*cfg.filters.exclude_globs, *_STAGING_GLOBS])
        else:
            roots = _top_level_names(cloud)
            path_filter = PathFilter(list(_STAGING_GLOBS))
        def scan():
            try:
                if strict and not stat.S_ISDIR(cloud.stat().st_mode):
                    raise NotADirectoryError(f"cloud root is not a directory: {cloud}")
                return scan_tree(cloud, roots, path_filter) if roots else {}
            except OSError as exc:
                if strict:
                    raise HandoffError(f"could not scan the handoff: {exc}") from exc
                raise

        index = scan()
        wanted_keys = set(wanted) if wanted is not None else None
        marks: dict[str, FileMark] = {}
        for relative, meta in index.items():
            if any(part in SECRET_NAMES for part in relative.split("/")):
                continue
            key = path_key(relative)
            if wanted_keys is not None and key not in wanted_keys:
                continue
            cached = self._cache.get(relative)
            if not strict and not fresh and cached is not None and cached[0] == meta.size and cached[1] == meta.mtime_ns:
                digest = cached[2]
            else:
                try:
                    digest = self._hash(meta.abs_path, strict)
                except OSError as exc:
                    if strict:
                        raise HandoffError(f"could not read {relative} for the handoff: {exc}") from exc
                    # Being written by the cloud client right now: absent for
                    # this look, which is the conservative reading.
                    continue
                if not strict:
                    self._cache[relative] = (meta.size, meta.mtime_ns, digest)
            marks[key] = FileMark(meta.size, digest)
        # A handoff must describe one stable inventory. A file added, removed,
        # replaced or changed during hashing requires another full attempt.
        if strict and scan() != index:
            raise HandoffError("the cloud copy changed while hashing the handoff; retry sync")
        if fresh:
            def relevant(entries):
                return {name: meta for name, meta in entries.items()
                        if wanted_keys is None or path_key(name) in wanted_keys}

            if relevant(scan()) != relevant(index):
                # The caller can poll again. No file in this look establishes delivery.
                return {}
        return marks

    def _hash(self, path: Path, strict: bool) -> str:
        if not strict:
            return _sha256(path)
        sleep = self._sleep if self._sleep is not None else time.sleep
        for pause in STRICT_READ_PAUSES:
            try:
                return _sha256(path)
            except OSError:
                sleep(pause)
        return _sha256(path)


def _top_level_names(cloud: Path) -> list[str]:
    try:
        return sorted(entry.name for entry in cloud.iterdir() if not entry.name.endswith(".codexsync.tmp"))
    except OSError:
        return []


def wanted_keys(records: Iterable[HandoffRecord]) -> set[str]:
    """Every path key the given handoffs name."""
    return {key for record in records for key in record.files}


#: Pauses before re-reading a file a cloud client holds for a moment.
STRICT_READ_PAUSES = (0.2, 0.5, 1.0)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def superseded_by(record: HandoffRecord, pending: Iterable[HandoffRecord]) -> HandoffRecord | None:
    """A later pending handoff that already carries ``record``'s work, or None.

    Machine B took A's handoff (B's ``accepted`` names A's id) and then
    handed off itself; every file A named that B's fingerprint names too is
    B's to deliver, and a file B changed can never again match A's hash.
    Waiting for A would then wait forever (CS-438). Only a fingerprint that
    names every path A's did counts, so nothing A handed off goes unwaited.
    """
    for other in pending:
        if other.machine == record.machine or not other.handoff_id:
            continue
        if (other.accepted.get(record.machine) == record.handoff_id
                and set(record.files) <= set(other.files)
                and set(record.publications) <= set(other.publications)):
            return other
    return None


def awaiting_delivery(pending: Sequence[HandoffRecord]) -> list[HandoffRecord]:
    """The pending handoffs whose own fingerprint must be in the cloud copy.

    A superseded one is still taken (the caller marks every pending record
    accepted); only the wait for its fingerprint is dropped.
    """
    return [record for record in pending if superseded_by(record, pending) is None]


def delivery(
    record: HandoffRecord, current: dict[str, FileMark],
    publications: dict[str, FileMark] | None = None,
) -> Delivery:
    """Whether the cloud copy here holds everything ``record`` handed off.

    Extra files are fine -- they belong to someone else's later work; a file
    the handoff named that is missing or different means the cloud client
    has not finished bringing it.
    """
    missing = differing = 0
    for key, mark in record.files.items():
        seen = current.get(key)
        if seen is None:
            missing += 1
        elif seen != mark:
            differing += 1
    for key, mark in record.publications.items():
        seen = (publications or {}).get(key)
        if seen is None:
            missing += 1
        elif seen != mark:
            differing += 1
    return Delivery(record.machine, record.handoff_id, len(record.files) + len(record.publications), missing, differing)


__all__ = [
    "Board",
    "Delivery",
    "FileMark",
    "Fingerprinter",
    "HANDOFF_FORMAT",
    "HandoffError",
    "HandoffRecord",
    "SourceSnapshot",
    "STATE_HANDED_OFF",
    "STATE_WORKING",
    "awaiting_delivery",
    "case_twin_message",
    "delivery",
    "machine_key",
    "mark_working",
    "superseded_by",
    "now_utc",
    "wanted_keys",
    "path_key",
    "read_board",
    "record_handoff",
    "record_path",
    "write_record",
]
