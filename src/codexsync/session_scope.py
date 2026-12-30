"""The working set: which chats a transfer may bring into this `.codex`.

The scenario is one machine's worth of work. A laptop needs `project-orion`
and nothing else; dragging 864 MiB of sessions across for two chats is the
thing this avoids. So a scope names projects and single chats, and everything
else is classified, mirrored and left alone.

Three rules make it safe rather than merely smaller.

*A project means all of its chats*, however they reach it -- bound, found by
path, or connected only by a `[[path_mappings]]` rule. Including the ones that
appeared on the other machine since last time: a working set is a standing
choice, not a snapshot of ids.

*A spawned sub-thread follows its parent.* Roughly half the session files on a
real machine are sub-threads, and a set that carried the parent without them
would bring back a conversation whose branches are missing.

*The cloud mirror is never scoped.* The scope narrows writes into `.codex`
only; the mirror keeps every session, so the backup is complete no matter what
the working set says. `semantic_transfer._apply_scope` is where that is
enforced -- this module only decides which sessions are named.

The set lives in `plans/`, beside the conflict resolutions, and not in
`config.toml`: it is working state that changes with what someone is doing this
week, not a setting that describes the machine.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from .chat_directory import ChatDirectory, ChatEntry
from .session_catalog import SessionState
from .fs_replace import write_json_atomically

__all__ = [
    "SCOPE_FORMAT",
    "SessionScope",
    "build_session_scope",
    "load_session_scope",
    "save_session_scope",
    "scope_path_for",
]

SCOPE_FORMAT = "codexsync-session-scope-v1"


@dataclass(frozen=True, slots=True)
class SessionScope:
    """A chosen working set, and what it resolves to right now."""

    #: Project ids named by the set. Their chats are included wholesale.
    projects: tuple[str, ...] = ()
    #: Session ids named one by one, on top of whatever the projects bring.
    chats: tuple[str, ...] = ()
    #: What the two above expand to: session hashes, sorted. This is what a
    #: plan carries, so a plan never holds a session id or a file name.
    session_hashes: tuple[str, ...] = ()
    #: How many chats the set covers, for the line a screen shows.
    chat_count: int = 0
    #: Their total size in bytes, where the catalogue knows it.
    total_bytes: int = 0
    #: Sessions in the set this machine's thread catalogue does not place.
    #: They are still mirrored to the cloud, but nothing can be written for
    #: them into `.codex`: making the runtime see a new session needs a
    #: catalogue row codexSync does not write. Empty when there is no
    #: catalogue to ask, because "unknown" is not "fine".
    not_in_catalog: tuple[str, ...] = ()
    #: Projects the person named that match no project now -- a typo, a
    #: renamed project, or one Codex re-created under a new id. They stay in
    #: the choice: a set whose every project vanished covers nothing, it does
    #: not become "carry everything" (CS-495).
    unresolved_projects: tuple[str, ...] = ()
    #: Chats the person named that match no chat now, for the same reason.
    unresolved_chats: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        """Nothing was chosen. Judged on the choice, never on what it resolved to."""
        return not self.projects and not self.chats and not self.unresolved_projects

    @property
    def unresolved(self) -> tuple[str, ...]:
        """Every chosen name that matches nothing now, projects first."""
        return (*self.unresolved_projects, *self.unresolved_chats)


def session_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def build_session_scope(
    directory: ChatDirectory,
    *,
    projects: tuple[str, ...] = (),
    chats: tuple[str, ...] = (),
    placements: "object | None" = None,
    include_all: bool = False,
) -> SessionScope:
    """Expand chosen projects and chats into the sessions they cover.

    ``projects`` may be given by id or by name, because a person reads names
    and a plan stores ids. A name that matches no project contributes no chat
    but stays in the set as ``unresolved_projects``: the set is still a
    choice, so it covers nothing rather than everything (CS-495).

    ``placements`` is this machine's thread catalogue, when it could be read.
    It is used for one thing: saying which chats of the set cannot be written
    into `.codex` here, so a screen can show that limit instead of letting a
    person find out by a chat never appearing.

    ``include_all`` previews every usable chat without changing the saved
    choice. It avoids doing a title and id lookup for every chat in the list.
    """
    wanted_projects, unresolved_projects = _resolve_projects(directory, projects)
    chosen: dict[str, ChatEntry] = {}
    unresolved_chats: list[str] = []
    usable = {SessionState.ACTIVE, SessionState.ARCHIVED}

    for chat in directory.chats:
        if chat.state in usable and (include_all or chat.project_id in wanted_projects):
            chosen[chat.session_id] = chat
    for reference in chats:
        found = directory.find(reference)
        exact = tuple(chat for chat in found if chat.session_id.casefold() == reference.strip().casefold())
        found = exact or found
        if (len(found) != 1 or found[0].state not in usable) and reference.strip():
            unresolved_chats.append(reference)
            continue
        for chat in found:
            chosen[chat.session_id] = chat

    # Sub-threads follow their parent, however deep. A set that brought a
    # conversation without the threads it spawned would be a conversation with
    # holes in it.
    changed = True
    while changed:
        changed = False
        for chat in directory.chats:
            if chat.state in usable and chat.parent_id and chat.parent_id in chosen and chat.session_id not in chosen:
                chosen[chat.session_id] = chat
                changed = True

    return SessionScope(
        projects=tuple(sorted(wanted_projects)),
        chats=tuple(sorted(chats)),
        session_hashes=tuple(sorted(session_hash(session_id) for session_id in chosen)),
        chat_count=len(chosen),
        total_bytes=sum(chat.byte_count for chat in chosen.values()),
        not_in_catalog=_unplaceable(chosen, placements),
        unresolved_projects=tuple(sorted(set(unresolved_projects))),
        unresolved_chats=tuple(sorted(set(unresolved_chats))),
    )


def _unplaceable(chosen: dict[str, ChatEntry], placements: "object | None") -> tuple[str, ...]:
    """Chosen sessions the thread catalogue here does not place.

    Only when the catalogue was actually readable. An absent or indeterminate
    catalogue means nobody knows, and answering "none" would be a claim that
    every chat will arrive.
    """
    if placements is None or getattr(placements, "status", None) is None:
        return ()
    if getattr(placements.status, "name", "") != "AVAILABLE":
        return ()
    return tuple(sorted(
        session_id for session_id in chosen if not placements.knows(session_id)
    ))


def _resolve_projects(
    directory: ChatDirectory, projects: tuple[str, ...]
) -> tuple[set[str], list[str]]:
    """Project ids the references name, and the references that name none."""
    wanted: set[str] = set()
    unresolved: list[str] = []
    by_name: dict[str, set[str]] = {}
    for project_id, view in directory.projects.items():
        if view.name:
            by_name.setdefault(view.name.casefold(), set()).add(project_id)
    for reference in projects:
        value = reference.strip()
        if not value:
            continue
        if value in directory.projects:
            wanted.add(value)
            continue
        matched = by_name.get(value.casefold(), set())
        if len(matched) == 1:
            wanted.update(matched)
        else:
            unresolved.append(value)
    return wanted, unresolved


def scope_path_for(plans_dir: Path, source_machine: str, target_machine: str) -> Path:
    """Where a pair of machines keeps its working set."""
    pair = f"{_file_safe(source_machine)}-{_file_safe(target_machine)}"
    return plans_dir / f"sessions-scope-{pair}.json"


def target_scope_path(plans_dir: Path, target_machine: str) -> Path:
    """A target's standing choice survives a change of sender."""
    key = hashlib.sha256(target_machine.encode("utf-8")).hexdigest()
    return plans_dir / f"sessions-target-scope-{key}.json"


def save_target_scope(scope: SessionScope, plans_dir: Path, target_machine: str) -> Path:
    return save_session_scope(scope, target_scope_path(plans_dir, target_machine))


def read_target_scope(plans_dir: Path, source_machine: str, target_machine: str) -> SessionScope:
    current = target_scope_path(plans_dir, target_machine)
    try:
        current.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ValueError(f"Cannot read working set in {current}: {exc}") from exc
    else:
        return load_session_scope(current, allow_missing=False)
    # Legacy names contain a pair without separate machine fields. Multiple
    # possible matches must never be combined or silently preferred.
    suffix = f"-{_file_safe(target_machine)}.json"
    candidates = sorted(path for path in plans_dir.glob("sessions-scope-*.json")
                        if path.name.endswith(suffix))
    if not candidates:
        return SessionScope()
    choices = [load_session_scope(path, allow_missing=False) for path in candidates]
    if len({(tuple(sorted(s.projects)), tuple(sorted(s.chats))) for s in choices}) > 1:
        raise ValueError(f"Different legacy working sets may belong to {target_machine!r}; "
                         "save an explicit working set for this target")
    return choices[0]


def save_session_scope(scope: SessionScope, path: Path) -> Path:
    """Write the choice -- the names, not the expansion.

    Only projects and chats are stored. Session hashes are the result of
    reading the state at a moment in time, and a set that froze them would
    stop covering a chat started on the other machine tomorrow, which is
    exactly what a standing working set is for. A project name that matches
    nothing now is stored as given: dropping it would turn a set whose
    projects all vanished into "carry everything" on the next run (CS-495).
    """
    payload = {
        "format": SCOPE_FORMAT,
        "projects": sorted({*scope.projects, *scope.unresolved_projects}),
        "chats": list(scope.chats),
    }
    # Atomic, through the retrying replace: a staging file a killed run left
    # behind used to be overwritten in place by name (CS-517).
    write_json_atomically(path, payload)
    return path


def load_session_scope(path: Path, *, allow_missing: bool = True) -> SessionScope:
    """Read a stored working set. Only an absent optional file gives an empty set."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        if allow_missing:
            return SessionScope()
        raise ValueError(f"Working set disappeared while reading {path}") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read working set in {path}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("format") != SCOPE_FORMAT:
        raise ValueError(f"unsupported working-set format in {path}")
    projects, chats = raw.get("projects"), raw.get("chats")
    if not isinstance(projects, list) or not isinstance(chats, list) or any(
        not isinstance(item, str) for item in (*projects, *chats)
    ):
        raise ValueError(f"Invalid projects or chats in working set {path}")
    return SessionScope(projects=tuple(projects), chats=tuple(chats))


def _file_safe(value: str) -> str:
    return "".join(char if char.isalnum() or char in "-_" else "-" for char in value.strip()) or "machine"
