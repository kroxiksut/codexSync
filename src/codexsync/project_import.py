"""Read-only proposal for a local App Server project import."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import stat

from . import native_registry as native
from .config import _paths_overlap
from .fs_links import is_link
from .jsonl_codec import is_branch_file, logical_name, unsupported_container
from .project_sync import Publication, RootMappingAmbiguous, RootNotPlaced, root_key
from .sqlite_audit import _strip_extended_prefix
from .thread_catalogue import CHAT_FOLDERS, chat_file_id


@dataclass(frozen=True, slots=True)
class ImportRoot:
    source: str
    destination: str | None
    status: str


@dataclass(frozen=True, slots=True)
class ImportChat:
    thread_id: str
    status: str


@dataclass(frozen=True, slots=True)
class ImportProject:
    project_key: str
    name: str
    create_project: bool
    roots: tuple[ImportRoot, ...]
    chats: tuple[ImportChat, ...]
    codes: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return (
            not self.codes
            and all(root.status in {"EXISTS", "CREATE_DIRECTORY"} for root in self.roots)
            and all(chat.status in {"ALREADY_ASSIGNED", "READY"} for chat in self.chats)
        )


@dataclass(frozen=True, slots=True)
class ProjectImportPreview:
    source: str
    target: str
    projects: tuple[ImportProject, ...]
    plan_id: str
    volatile: bool = False


def _inspect_root(path: Path, protected: tuple[Path, ...]) -> tuple[str, tuple[int, int] | None]:
    """Include the identity of the nearest directory in the confirmation basis."""
    if not path.is_absolute() or path.parent == path or ".." in path.parts:
        return "UNSAFE_DESTINATION", None
    missing = False
    anchor = None
    try:
        for parent in (path, *path.parents):
            try:
                info = parent.lstat()
            except FileNotFoundError:
                if parent.parent == parent:
                    return "DRIVE_UNAVAILABLE", None
                missing = True
                continue
            if is_link(parent, info):
                return "UNSAFE_DESTINATION", None
            if not stat.S_ISDIR(info.st_mode):
                return "PATH_IS_FILE", None
            if anchor is None:
                anchor = info.st_dev, info.st_ino
        if any(_paths_overlap(path, item) for item in protected):
            return "UNSAFE_DESTINATION", None
    except (OSError, ValueError):
        return "PATH_UNAVAILABLE", None
    return ("CREATE_DIRECTORY" if missing else "EXISTS"), anchor


def _map_roots(
    peer: str, paths: Iterable[str], mapper: Callable[[str, str], str], protected: tuple[Path, ...],
) -> tuple[tuple[ImportRoot, ...], tuple[tuple[int, int] | None, ...]]:
    roots = []
    anchors = []
    for path in paths:
        try:
            target = mapper(peer, path)
        except RootMappingAmbiguous:
            roots.append(ImportRoot(path, None, "AMBIGUOUS_MAPPING"))
            anchors.append(None)
        except RootNotPlaced:
            roots.append(ImportRoot(path, None, "NOT_MAPPED"))
            anchors.append(None)
        else:
            status, anchor = _inspect_root(Path(target), protected)
            roots.append(ImportRoot(path, target, status))
            anchors.append(anchor)
    return tuple(roots), tuple(anchors)


def _chat_status(view: native.View, wanted: str, tid: str, usable: Collection[str]) -> str:
    bound = view.bindings.get(tid)
    if bound is not None and bound != wanted:
        return "DIFFERENT_PROJECT"
    if tid not in view.seen:
        return "WAITING_FOR_INDEX"
    if tid not in usable:
        return "MISSING_HISTORY"
    return "ALREADY_ASSIGNED" if bound == wanted else "READY"


def build_import_preview(
    machine: str, view: native.View, peer: Publication, mapper: Callable[[str, str], str],
    *, usable_histories: Collection[str], protected_roots: tuple[Path, ...], volatile: bool = False,
) -> ProjectImportPreview:
    """Keep ambiguous roots and conflicting assignments visible in the proposal."""
    mapped = {
        key: _map_roots(peer.machine, item["rootPaths"], mapper, protected_roots)
        for key, item in peer.projects.items()
    }
    used = Counter(
        root_key(root.destination)
        for roots, _ in mapped.values() for root in roots if root.destination is not None
    )
    peer_names = Counter(item["name"].casefold() for item in peer.projects.values())
    existing_roots: dict[str, set[str]] = defaultdict(set)
    existing_names: dict[str, set[str]] = defaultdict(set)
    for key, item in view.projects.items():
        existing_names[item["name"].casefold()].add(key)
        for root in item["rootPaths"]:
            existing_roots[root_key(root)].add(key)
    items = []
    root_anchors = {}
    for key, item in sorted(peer.projects.items()):
        roots, anchors = mapped[key]
        mine = view.projects.get(key)
        destinations = [root_key(root.destination) for root in roots if root.destination is not None]
        codes = []
        if not roots:
            codes.append("NO_ROOT")
        if mine and destinations != [root_key(path) for path in mine["rootPaths"]]:
            codes.append("LOCAL_ROOTS_DIFFER")
        if any(existing_roots.get(path, set()) - {key} for path in destinations):
            codes.append("LOCAL_PROJECT_COLLISION")
        if mine is None and existing_names.get(item["name"].casefold()):
            codes.append("LOCAL_NAME_COLLISION")
        if mine is None and peer_names[item["name"].casefold()] > 1:
            codes.append("PEER_NAME_COLLISION")
        if any(used[path] > 1 for path in destinations):
            codes.append("SHARED_DESTINATION")
        chats = tuple(
            ImportChat(tid, _chat_status(view, key, tid, usable_histories))
            for tid, binding in sorted(peer.bindings.items()) if binding == key
        )
        if mine and not codes and all(root.status == "EXISTS" for root in roots) and all(
            chat.status == "ALREADY_ASSIGNED" for chat in chats
        ):
            continue
        items.append(ImportProject(key, item["name"], mine is None, roots, chats, tuple(codes)))
        root_anchors[key] = anchors
    body = [peer.machine, machine, peer.publication_id, view.ids, volatile,
            [asdict(item) for item in items], root_anchors]
    plan_id = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    return ProjectImportPreview(peer.machine, machine, tuple(items), plan_id, volatile)


def usable_indexed_histories(root: Path, wanted: Collection[str]) -> set[str]:
    """An indexed thread without its local history is not ready to assign."""
    if not wanted:
        return set()
    root = root.resolve()
    result = set()
    with native.reader(root / "state_5.sqlite") as db:
        for tid, rollout in db.execute("SELECT id, rollout_path FROM threads"):
            if tid not in wanted or not isinstance(rollout, str):
                continue
            path = Path(_strip_extended_prefix(rollout))
            try:
                location = path.relative_to(root)
            except ValueError:
                continue
            if (
                not location.parts or ".." in location.parts or location.parts[0] not in CHAT_FOLDERS
                or chat_file_id(location.name) != tid.lower()
            ):
                continue
            # The catalogue may name the plain rollout while the retained
            # history uses a supported compressed extension.
            if _has_local_history(path, root):
                result.add(tid)
    return result


def _has_local_history(path: Path, root: Path) -> bool:
    logical = logical_name(path.name).casefold()
    try:
        parent = path.parent
        while parent != root:
            if is_link(parent, parent.lstat()):
                return False
            parent = parent.parent
        found = False
        for candidate in path.parent.iterdir():
            if logical_name(candidate.name).casefold() != logical:
                continue
            unsupported = unsupported_container(candidate)
            if not is_branch_file(candidate) and unsupported is None:
                continue
            info = candidate.lstat()
            if found or not stat.S_ISREG(info.st_mode) or is_link(candidate, info):
                return False
            # The installed Codex can read its native .zst history even
            # when Python has no optional Zstandard decoder.
            if unsupported not in {None, "zst"}:
                return False
            found = True
        return found
    except OSError:
        return False
