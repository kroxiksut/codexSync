"""Read-only union used to resolve a working set before any transfer."""
from __future__ import annotations

from dataclasses import replace
from typing import Iterable

from pathlib import Path

from .chat_directory import Association, ChatDirectory, ProjectView, directory_from_catalog
from .guardian_schema import build_binding_value, project_root_paths
from .project_sync import Publication
from .session_catalog import SessionCatalog, SessionState


def published_directory(
    mirror: Path, publication: Publication, catalog: SessionCatalog, *, target: str,
    rules: list, max_line_bytes: int, with_titles: bool = False,
) -> ChatDirectory:
    """Associate mirrored sessions with one machine's published projects."""
    projects = {
        pid: ProjectView(pid, entry.get("name") if isinstance(entry.get("name"), str) else None,
                         project_root_paths(publication.schema_id, entry))
        for pid, entry in publication.projects.items()
    }
    assignments = {
        sid: build_binding_value(publication.schema_id, pid)
        for sid, pid in publication.bindings.items() if pid in projects
    }
    # An explicit projectless choice must not become a path-derived association.
    directory = directory_from_catalog(
        mirror, projects, assignments, publication.schema_id, catalog=catalog, with_titles=with_titles,
        rules=rules, source_machine=publication.machine, target_machine=target, max_line_bytes=max_line_bytes,
    )
    projectless = set(publication.projectless)
    directory.chats = tuple(
        replace(chat, project_id=None, association=Association.NONE)
        if chat.session_id in projectless else chat for chat in directory.chats
    )
    return directory


def merge_working_directories(local: ChatDirectory, peers: Iterable[ChatDirectory]) -> ChatDirectory:
    """Keep local identities authoritative and refuse conflicting peer associations."""
    projects = dict(local.projects)
    chats = {chat.session_id: chat for chat in local.chats}
    local_ids = set(chats)
    codes = list(local.codes)
    volatile = local.volatile
    for peer in peers:
        volatile |= peer.volatile
        codes.extend(peer.codes)
        for project_id, project in peer.projects.items():
            projects.setdefault(project_id, project)
        for chat in peer.chats:
            sid = chat.session_id
            if sid in local_ids:
                continue
            held = chats.get(sid)
            if held is None:
                chats[sid] = chat
            elif (held.project_id, held.parent_id, held.state) != (chat.project_id, chat.parent_id, chat.state):
                chats[sid] = replace(held, project_id=None, association=Association.NONE,
                                    state=SessionState.AMBIGUOUS,
                                    codes=tuple(dict.fromkeys((*held.codes, "WORKING_CATALOG_ASSOCIATION_AMBIGUOUS"))))
                codes.append("WORKING_CATALOG_ASSOCIATION_AMBIGUOUS")
    return ChatDirectory(projects, tuple(sorted(chats.values(), key=lambda c: (c.timestamp or "", c.session_id))),
                         local.schema_id, volatile, tuple(dict.fromkeys(codes)))
