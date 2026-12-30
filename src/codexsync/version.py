"""Single source of the codexSync version.

The source checkout reads pyproject.toml directly, including uninstalled
development stamps. Installed builds read package metadata. The repo-root
codexsync shim also uses this module.
"""
from __future__ import annotations

from datetime import datetime
from importlib.metadata import PackageNotFoundError, version as _package_version
from pathlib import Path
import re
import tomllib


def display_version(version: str) -> str:
    """Render a dated PEP 440 development version for people."""
    match = re.fullmatch(r"(\d+\.\d+\.\d+)\.dev(\d{8})(\d{2})", version)
    if match is None:
        return version
    try:
        day = datetime.strptime(match[2], "%Y%m%d")
    except ValueError:
        return version
    return f"{match[1]}-dev-{day:%d%m%y}-{int(match[3])}"


def _source_version() -> str:
    here = Path(__file__).resolve()
    if here.parent.parent.name == "src":
        project = here.parents[2] / "pyproject.toml"
        if project.is_file():
            with project.open("rb") as handle:
                metadata = tomllib.load(handle).get("project", {})
            if metadata.get("name") == "codexsync":
                return str(metadata["version"])
    try:
        return _package_version("codexsync")
    except PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = display_version(_source_version())

#: Producing build recorded in Guardian snapshot manifests.
PRODUCER_VERSION = f"codexsync-{__version__}"

__all__ = ["PRODUCER_VERSION", "__version__"]
