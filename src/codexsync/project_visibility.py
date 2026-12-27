"""Local display preferences. These never change project placement or sync scope."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .config_locations import pointer_path
from .fs_replace import write_json_atomically

FORMAT = "codexsync-project-visibility-v1"


class ProjectVisibilityError(ValueError):
    """The local preference file cannot safely be read or changed."""


def visibility_path(local_dir: Path, config_path: Path) -> Path:
    key = hashlib.sha256(os.fsencode(config_path.resolve())).hexdigest()
    return local_dir / "project-visibility" / f"{key}.json"


def local_visibility_path(config_path: Path) -> Path:
    return visibility_path(pointer_path().parent, config_path)


def load_hidden_projects(path: Path) -> frozenset[str]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeError) as exc:
        raise ProjectVisibilityError(f"Cannot read local project visibility: {exc}") from exc
    try:
        data = json.loads(raw)
        if (not isinstance(data, dict) or data.get("format") != FORMAT
                or not isinstance(data.get("hidden"), list)
                or any(not isinstance(item, str) or not item for item in data["hidden"])):
            raise ValueError("unrecognized format")
        return frozenset(data["hidden"])
    except (ValueError, TypeError) as exc:
        raise ProjectVisibilityError(f"Invalid local project visibility: {exc}") from exc


def set_project_hidden(path: Path, project_id: str, *, hidden: bool) -> frozenset[str]:
    if not project_id:
        raise ProjectVisibilityError("A project id is required")
    current = load_hidden_projects(path)
    updated = current | {project_id} if hidden else current - {project_id}
    if updated != current:
        write_json_atomically(path, {"format": FORMAT, "hidden": sorted(updated)})
    return frozenset(updated)
