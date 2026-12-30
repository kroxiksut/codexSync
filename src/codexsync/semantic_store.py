"""The versioned semantic manifest, and the bundles that keep divergent branches.

Two things live here and they are deliberately different in kind.

**The manifest is metadata.** Per session it records what a branch *was* at a
moment both machines were known to agree: its hash, its record count, its
active/archived state, its parent, and the base that agreement established. That
is what an ancestry decision needs — a later run can ask "did these two sides
ever share a history" without either side keeping a copy of it. The manifest
never stores a session's payload. Copying every reconciled session would
duplicate the whole session directory into a store the config explicitly allows
to live in the user's cloud folder, and nothing would ever read those bytes.

**A conflict bundle is the payload.** When a divergence is resolved, the branch
that loses is about to be overwritten and its only other copy would be a backup
that retention expires. That one really does need the raw bytes, so it keeps
them, and retention never touches this store.

**A superseded branch is half a bundle.** When the runtime rewrote a session
into a newer record format, the conflict is resolved for the rewritten copy and
the other one is kept alone and compressed: storing the winner too would copy a
branch that is about to sit in the mirror anyway, and on the machine this was
found on the losers were 242 sessions, a gigabyte uncompressed. It is keyed by
the branch's own hash, so storing it twice stores it once.

Both are committed the same way and for the same reason: staging, hash
verification, then an atomic move. For a manifest entry that is a single
self-verifying file replaced in one step, rather than a payload plus a separate
``COMMITTED`` marker. In a folder a cloud client syncs on its own schedule, two
files can arrive in either order or half-written; one file whose digest covers
its own contents cannot be half-believed.

Entries from other machines are read, never rewritten, and are accepted only
when their digest verifies and their generation has not gone backwards for that
machine. A peer here is another machine of the same person, so the guard is
against a cloud client restoring an old copy, not against a hostile writer.

One field the task lists is deliberately absent: canonical record checkpoints.
Computing them means streaming every session — hundreds of megabytes — to write
digests that no code reads yet. When something needs to prove a prefix relation
from the manifest instead of from the files, that is the moment to add them.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import functools
import hashlib
from itertools import islice
import json
import logging
import os
from pathlib import Path
import shutil
from uuid import uuid4

from .jsonl_codec import (
    CONTAINER_DECODE_ERRORS, JSONL_READ_ERRORS, JsonlCodec, codec_of, open_jsonl, transcode, with_codec,
)

from .exceptions import FailSafeError
from .semantic_transfer import conflict_id_for
from .fs_replace import replace_with_retry
from .work_scheduler import WorkScheduler


LOG = logging.getLogger(__name__)
SEMANTIC_MANIFEST_FORMAT = "codexsync-semantic-manifest-v1"
MANIFEST_DIR_NAME = "manifest"
_MANIFEST_ERRORS = (*JSONL_READ_ERRORS, FailSafeError)


@dataclass(frozen=True, slots=True)
class SemanticRecord:
    session_id: str
    state: str
    sha256: str
    record_count: int
    byte_count: int
    parent_id: str | None = None
    agreed: bool = False


@dataclass(frozen=True, slots=True)
class SemanticEntry:
    """What one machine last recorded about one session."""
    machine_id: str
    session_hash: str
    generation: int
    branch_id: str
    state: str
    sha256: str
    record_count: int
    byte_count: int
    parent_hash: str | None = None
    #: The history both sides were known to hold at once. Absent until a
    #: transfer actually reconciled this session.
    base_sha256: str | None = None
    base_record_count: int | None = None
    #: Highest generation seen from each other machine, so a restored older
    #: copy of a peer's entry can be recognised as going backwards.
    peers: dict[str, int] = field(default_factory=dict)
    recorded_at_utc: str = ""

    @property
    def has_base(self) -> bool:
        return bool(self.base_sha256)


def branch_id_for(session_hash: str, sha256: str) -> str:
    """Identity of one exact branch of one session."""
    return hashlib.sha256(f"{session_hash}\0{sha256}".encode("utf-8")).hexdigest()


def session_hash_for(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _fail_safe_on_damaged_container(method):
    """A branch that cannot be decoded is a changed source to retry (CS-518).

    The mirror is written by a cloud client on its own schedule, so a
    truncated `.xz` is normal for a moment; reporting it as an internal error
    told the person something was broken in codexSync.
    """

    @functools.wraps(method)
    def wrapped(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except CONTAINER_DECODE_ERRORS as exc:
            raise FailSafeError(
                f"A branch could not be read as a whole; nothing was kept ({exc}). Try again.",
                code="STATE_CHANGED_RETRY",
            ) from exc

    return wrapped


class SemanticStore:
    def __init__(self, root: Path, machine_id: str) -> None:
        if not machine_id or machine_id == "unknown-machine":
            raise ValueError("Semantic store requires a stable machine id")
        self.root = root.resolve()
        self.machine_id = machine_id

    # --- the manifest -----------------------------------------------------

    def record(
        self,
        session_id: str,
        *,
        state: str,
        sha256: str,
        record_count: int,
        byte_count: int,
        parent_id: str | None = None,
        agreed: bool = False,
    ) -> SemanticEntry:
        """Record what this machine now knows about one session.

        ``agreed`` marks the moment both sides held this exact history, which is
        the only thing that may become a base. Recording the same content twice
        is the same entry and does not advance the generation, so a repeated run
        neither grows the store nor rewrites a file the cloud has already synced.
        """
        return self._record(SemanticRecord(session_id, state, sha256, record_count, byte_count, parent_id, agreed))

    def _record(self, record: SemanticRecord) -> SemanticEntry:
        previous, entry = self._prepare_entry(record)
        if entry is not previous:
            path = self._entry_path(self.machine_id, entry.session_hash)
            stage = _manifest_stage(path)
            try:
                _write_verified_json(stage, _serialise(entry))
                self._publish_if_unchanged(stage, path, previous)
            finally:
                stage.unlink(missing_ok=True)
        return entry

    def _prepare_entry(self, record: SemanticRecord) -> tuple[SemanticEntry | None, SemanticEntry]:
        session_hash = session_hash_for(record.session_id)
        previous = self._read(self._entry_path(self.machine_id, session_hash), for_write=True)
        base_sha, base_records = (
            (record.sha256, record.record_count) if record.agreed
            else (
                (previous.base_sha256, previous.base_record_count) if previous
                else (None, None)
            )
        )
        candidate = SemanticEntry(
            self.machine_id, session_hash,
            previous.generation + 1 if previous else 1,
            branch_id_for(session_hash, record.sha256), record.state, record.sha256,
            record.record_count, record.byte_count,
            session_hash_for(record.parent_id) if record.parent_id else None,
            base_sha, base_records, self._peer_generations(session_hash), _now(),
        )
        if previous is not None and _same_content(previous, candidate):
            return previous, previous
        return previous, candidate

    def _record_serially(self, records: Iterable[SemanticRecord]) -> int:
        recorded = 0
        for record in records:
            try:
                self._record(record)
                recorded += 1
            except _MANIFEST_ERRORS:
                LOG.exception("Could not record a semantic manifest entry for one session")
        return recorded

    def record_batch(self, records: Iterable[SemanticRecord], scheduler: WorkScheduler | None) -> int:
        """Record independent entries after commit under the caller's mutation lock.

        Stage a bounded group across I/O workers, then publish verified entries
        on the caller in input order. Without a mutation lock the caller passes
        no scheduler and retains the serial path used by a run with no copies.
        """
        if scheduler is None:
            return self._record_serially(records)

        def prepare(job):
            record, _, stage = job
            try:
                previous, entry = self._prepare_entry(record)
                if entry is not previous:
                    _write_verified_json(stage, _serialise(entry))
                return previous, entry
            except (*_MANIFEST_ERRORS, UnicodeError, json.JSONDecodeError):
                LOG.exception("Could not stage a semantic manifest entry for one session")
                return None

        recorded = 0
        pending = iter(records)
        with scheduler.mutation() as work:
            while batch := list(islice(pending, scheduler.io_workers)):
                paths = [self._entry_path(self.machine_id, session_hash_for(record.session_id)) for record in batch]
                if len(batch) == 1 or len(set(paths)) != len(paths):
                    recorded += self._record_serially(batch)
                    continue
                jobs = [(record, path, _manifest_stage(path)) for record, path in zip(batch, paths)]
                try:
                    results = work.map_prepare(prepare, jobs)
                    for (_, path, stage), result in zip(jobs, results):
                        if result is None:
                            continue
                        previous, entry = result
                        try:
                            if entry is not previous:
                                work.commit(
                                    "semantic-manifest",
                                    lambda: self._publish_if_unchanged(stage, path, previous),
                                )
                            recorded += 1
                        except _MANIFEST_ERRORS:
                            LOG.exception("Could not publish a semantic manifest entry for one session")
                finally:
                    for _, _, stage in jobs:
                        try:
                            stage.unlink(missing_ok=True)
                        except OSError:
                            LOG.exception("Could not remove a staged semantic manifest entry")
        return recorded

    def _publish_if_unchanged(self, stage: Path, path: Path, previous: SemanticEntry | None) -> None:
        if self._read(path, for_write=True) != previous:
            raise FailSafeError("Semantic manifest entry changed during preparation")
        _publish_manifest_entry(stage, path)

    def own_entry(self, session_hash: str) -> SemanticEntry | None:
        return self._read(self._entry_path(self.machine_id, session_hash))

    def entries(self, session_hash: str) -> list[SemanticEntry]:
        """Every machine's accepted entry for one session, this one included."""
        found: list[SemanticEntry] = []
        for path in self._entry_paths(session_hash):
            entry = self._read(path)
            if entry is not None and not self._regressed(entry):
                found.append(entry)
        return found

    def own_states(self) -> dict[str, str]:
        """The state (``ACTIVE``/``ARCHIVED``) this machine last recorded, per session hash.

        It is the state both sides held when they last agreed, which is what
        tells an archive move's mover from the side that stayed put. An entry
        that does not verify is left out, which makes this machine follow the
        mirror for that session.
        """
        directory = self.root / MANIFEST_DIR_NAME / self.machine_id
        if not directory.is_dir():
            return {}
        found: dict[str, str] = {}
        for path in sorted(directory.glob("*.json")):
            entry = self._read(path)
            if entry is not None and entry.machine_id == self.machine_id:
                found[entry.session_hash] = entry.state
        return found

    def confirmed_bases(self) -> set[str]:
        """Sessions some machine recorded as shared, and still vouches for.

        A malformed, tampered or regressed entry is skipped rather than
        repaired: no base means ``MISSING_BASE``, which is where the ancestry
        code already refuses, so failing closed costs nothing but caution.
        """
        directory = self.root / MANIFEST_DIR_NAME
        if not directory.is_dir():
            return set()
        found: set[str] = set()
        for machine_directory in sorted(directory.iterdir()):
            if not machine_directory.is_dir():
                continue
            for path in sorted(machine_directory.glob("*.json")):
                entry = self._read(path)
                if entry is None or not entry.has_base or self._regressed(entry):
                    continue
                found.add(entry.session_hash)
        return found

    # --- reading and accepting --------------------------------------------

    def _entry_path(self, machine_id: str, session_hash: str) -> Path:
        return self.root / MANIFEST_DIR_NAME / machine_id / f"{session_hash}.json"

    def _entry_paths(self, session_hash: str) -> list[Path]:
        directory = self.root / MANIFEST_DIR_NAME
        if not directory.is_dir():
            return []
        return [
            machine / f"{session_hash}.json"
            for machine in sorted(directory.iterdir())
            if machine.is_dir() and (machine / f"{session_hash}.json").is_file()
        ]

    def _read(self, path: Path, *, for_write: bool = False) -> SemanticEntry | None:
        def invalid() -> None:
            if for_write:
                raise FailSafeError(f"Invalid semantic manifest entry at {path}; keeping it for inspection")
            return None

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            if for_write:
                raise FailSafeError(f"Cannot read semantic manifest entry {path}; keeping it for inspection") from exc
            return None
        if not isinstance(raw, dict) or raw.get("format") != SEMANTIC_MANIFEST_FORMAT:
            if for_write:
                raise FailSafeError(
                    f"Unsupported semantic manifest entry format at {path}; keep it for a compatible reader"
                )
            return None
        declared = raw.get("entry_digest")
        body = {key: value for key, value in raw.items() if key != "entry_digest"}
        if not isinstance(declared, str) or declared != _digest(body):
            return invalid()
        try:
            entry = SemanticEntry(
                str(raw["machine_id"]), str(raw["session_hash"]), int(raw["generation"]),
                str(raw["branch_id"]), str(raw["state"]), str(raw["sha256"]),
                int(raw["record_count"]), int(raw["byte_count"]),
                _optional_str(raw.get("parent_hash")),
                _optional_str(raw.get("base_sha256")),
                raw.get("base_record_count") if isinstance(raw.get("base_record_count"), int) else None,
                {str(k): int(v) for k, v in (raw.get("peers") or {}).items()},
                str(raw.get("recorded_at_utc", "")),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            return invalid()
        # The file's own name is part of its identity: an entry moved or copied
        # under another session or machine is not that session's entry.
        if entry.session_hash != path.stem or entry.machine_id != path.parent.name:
            return invalid()
        if entry.branch_id != branch_id_for(entry.session_hash, entry.sha256):
            return invalid()
        return entry

    def _regressed(self, entry: SemanticEntry) -> bool:
        if entry.machine_id == self.machine_id:
            return False
        own = self.own_entry(entry.session_hash)
        highest = own.peers.get(entry.machine_id) if own else None
        return highest is not None and entry.generation < highest

    def _peer_generations(self, session_hash: str) -> dict[str, int]:
        own = self.own_entry(session_hash)
        seen = dict(own.peers) if own else {}
        for path in self._entry_paths(session_hash):
            if path.parent.name == self.machine_id:
                continue
            peer = self._read(path)
            if peer is None:
                continue
            seen[peer.machine_id] = max(seen.get(peer.machine_id, 0), peer.generation)
        return seen

    # --- superseded branches ---------------------------------------------

    @_fail_safe_on_damaged_container
    def archive_superseded(
        self,
        branch: Path,
        *,
        session_id: str,
        reason: str,
        codec: JsonlCodec = JsonlCodec.XZ,
    ) -> Path:
        """Keep one branch that a resolution is about to overwrite, compressed.

        Staged, then read back and hashed through the container before the
        directory is moved into place, so what is committed is proven to
        decompress to exactly the branch that was superseded.
        """
        sha256, size, lines = _file_metrics(branch)
        # One level, named by the branch itself, like `conflicts/`: two 64-character
        # levels under a cloud folder come close to the 260-character Windows path
        # limit, and the session it belongs to is in the manifest anyway.
        destination = self.root / "superseded" / sha256
        if (destination / "COMMITTED").is_file():
            return destination
        stage = self.root / ".staging" / "superseded" / uuid4().hex
        _mkdir_private(stage)
        body = stage / with_codec("branch.jsonl", codec)
        try:
            transcode(branch, body, codec_of(branch.name) or JsonlCodec.NONE, codec)
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        if _file_metrics(body)[0] != sha256:
            shutil.rmtree(stage, ignore_errors=True)
            raise FailSafeError("A superseded branch failed verification before it was archived")
        _chmod_file(body)
        _write_json(stage / "manifest.json", {
            "format": "codexsync-superseded-v1",
            "session_hash": session_hash_for(session_id),
            "sha256": sha256, "size": size, "records": lines,
            "container": codec.value, "reason": reason,
            "archived_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        })
        if destination.is_dir():
            # A previous attempt stopped before its marker: it proves nothing,
            # and this one has just been verified.
            shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        replace_with_retry(stage, destination)
        _write_json(destination / "COMMITTED", {"sha256": sha256})
        return destination

    # --- conflict bundles --------------------------------------------------

    @_fail_safe_on_damaged_container
    def conflict_bundle(
        self,
        left: Path,
        right: Path,
        *,
        session_id: str,
        common_records: int,
        expected: tuple[str, str] | None = None,
    ) -> Path:
        """Keep both branches of one conflict, named by the conflict's own id.

        ``expected`` is the pair of branch hashes the user's resolution was
        pinned to; a branch that no longer hashes to it is refused rather than
        preserved as if it were the history that was decided about.

        The directory is the id `sessions scan` printed and `sessions resolve`
        took. Bundles written before that were named by a hash of the session
        id instead, and one of those that still verifies is the same bundle --
        it is returned rather than written a second time.
        """
        left_hash, left_size, _ = _file_metrics(left)
        right_hash, right_size, _ = _file_metrics(right)
        if expected is not None and (left_hash, right_hash) != tuple(expected):
            raise FailSafeError("A branch changed after its conflict was resolved; it was not bundled")
        conflict_id = conflict_id_for(session_hash_for(session_id), left_hash, right_hash)
        legacy_id = hashlib.sha256(f"{session_id}\0{left_hash}\0{right_hash}".encode("utf-8")).hexdigest()
        conflicts = self.root / "conflicts"
        destination = conflicts / conflict_id
        for candidate in (destination, conflicts / legacy_id):
            # The id sorts the pair, so the other machine's bundle of this same
            # conflict holds its own branch on the left.
            if _bundle_holds(candidate, left_hash, right_hash) or _bundle_holds(candidate, right_hash, left_hash):
                return candidate
        if destination.is_dir():
            if (destination / "COMMITTED").exists():
                # Committed, yet not these branches: something changed it
                # afterwards. It is the only copy of something, so it is left
                # exactly as it is.
                raise FailSafeError(f"Conflict bundle {conflict_id} does not hold the branches it names")
            # A previous attempt stopped before its marker: it proves nothing,
            # and this one is about to be verified.
            shutil.rmtree(destination)
        stage = self.root / ".staging" / "conflicts" / uuid4().hex
        _mkdir_private(stage)
        # The bundle is the archival copy of a history that lost, so it keeps
        # plain JSONL whichever container the branch was read from. Its hashes
        # are the logical ones the plan named, which is what makes the conflict
        # id here the same id the user confirmed.
        try:
            _copy_logical(left, stage / "left.jsonl")
            _copy_logical(right, stage / "right.jsonl")
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        if not _bundle_holds(stage, left_hash, right_hash, committed=False):
            shutil.rmtree(stage, ignore_errors=True)
            raise FailSafeError("A conflict bundle failed verification before it was committed")
        _chmod_file(stage / "left.jsonl")
        _chmod_file(stage / "right.jsonl")
        _write_json(stage / "manifest.json", {
            "format": "codexsync-conflict-v1", "conflict_id": conflict_id,
            "session_hash": session_hash_for(session_id),
            "left_sha256": left_hash, "left_size": left_size,
            "right_sha256": right_hash, "right_size": right_size,
            "common_records": common_records,
        })
        destination.parent.mkdir(parents=True, exist_ok=True)
        replace_with_retry(stage, destination)
        _write_json(destination / "COMMITTED", {"conflict_id": conflict_id})
        return destination


def _serialise(entry: SemanticEntry) -> dict:
    body = {
        "format": SEMANTIC_MANIFEST_FORMAT,
        "machine_id": entry.machine_id,
        "session_hash": entry.session_hash,
        "generation": entry.generation,
        "branch_id": entry.branch_id,
        "state": entry.state,
        "sha256": entry.sha256,
        "record_count": entry.record_count,
        "byte_count": entry.byte_count,
        "parent_hash": entry.parent_hash,
        "base_sha256": entry.base_sha256,
        "base_record_count": entry.base_record_count,
        "peers": dict(sorted(entry.peers.items())),
        "recorded_at_utc": entry.recorded_at_utc,
    }
    return {**body, "entry_digest": _digest(body)}


def _same_content(previous: SemanticEntry, candidate: SemanticEntry) -> bool:
    """Whether re-recording would say anything new. Time alone does not count."""
    return (
        previous.sha256 == candidate.sha256
        and previous.state == candidate.state
        and previous.record_count == candidate.record_count
        and previous.byte_count == candidate.byte_count
        and previous.parent_hash == candidate.parent_hash
        and previous.base_sha256 == candidate.base_sha256
        and previous.base_record_count == candidate.base_record_count
        and previous.peers == candidate.peers
    )


def _digest(body: dict) -> str:
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _bundle_holds(directory: Path, left_hash: str, right_hash: str, *, committed: bool = True) -> bool:
    """Whether a bundle directory holds exactly these two branches."""
    if committed and not (directory / "COMMITTED").is_file():
        return False
    try:
        return (
            _file_metrics(directory / "left.jsonl")[0] == left_hash
            and _file_metrics(directory / "right.jsonl")[0] == right_hash
        )
    except JSONL_READ_ERRORS:
        return False


def _copy_logical(source: Path, destination: Path) -> None:
    """Write the branch's JSONL bytes, decompressing a mirror copy on the way."""
    with open_jsonl(source) as reader, destination.open("wb") as writer:
        shutil.copyfileobj(reader, writer, 1024 * 1024)


def _file_metrics(path: Path) -> tuple[str, int, int]:
    digest = hashlib.sha256()
    size = lines = 0
    with open_jsonl(path) as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
            lines += chunk.count(b"\n")
    return digest.hexdigest(), size, lines


def _mkdir_private(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=False, mode=0o700)
    if os.name != "nt":
        os.chmod(path, 0o700)


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(path, 0o700)


def _chmod_file(path: Path) -> None:
    if os.name != "nt":
        os.chmod(path, 0o600)


def _write_json(path: Path, payload: dict) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, sort_keys=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    _chmod_file(path)


def _manifest_stage(destination: Path) -> Path:
    return destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")


def _write_verified_json(path: Path, payload: dict) -> None:
    """Read the staged bytes back so a partial write never becomes an entry."""
    _ensure_private_dir(path.parent)
    _write_json(path, payload)
    if json.loads(path.read_text(encoding="utf-8")) != payload:
        raise FailSafeError("Semantic manifest entry failed verification before commit")


def _publish_manifest_entry(stage: Path, destination: Path) -> None:
    replace_with_retry(stage, destination)
    _chmod_file(destination)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
