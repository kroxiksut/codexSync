"""Stamp a development build before committing. This command never runs Git."""
from __future__ import annotations

import argparse
from datetime import date, datetime
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parent.parent
_DEV = re.compile(r"(\d+\.\d+\.\d+)\.dev(\d{8})(\d{2})")
_BASE = re.compile(r"(\d+\.\d+\.\d+)")


def stamp(project: Path, day: date, base: str | None = None) -> str:
    raw = project.read_bytes().decode("utf-8")
    current = str(tomllib.loads(raw)["project"]["version"])
    release = _BASE.match(current)
    if release is None or (base is not None and _BASE.fullmatch(base) is None):
        raise ValueError("Expected a three-part release version")
    base = base or release[1]
    if not 2000 <= day.year <= 2099:
        raise ValueError("Development dates must be between 2000 and 2099")
    prior = _DEV.fullmatch(current)
    number = 1
    if prior and prior[1] == base:
        previous_day = datetime.strptime(prior[2], "%Y%m%d").date()
        if day < previous_day:
            raise ValueError("Refusing to stamp a date earlier than the current version")
        if day == previous_day:
            number = int(prior[3]) + 1
    if number > 99:
        raise ValueError("The daily development build number is exhausted")
    version = f"{base}.dev{day:%Y%m%d}{number:02d}"
    section = re.search(r"(?ms)^\[project\][^\S\r\n]*\r?\n(?P<body>.*?)(?=^\[|\Z)", raw)
    if section is None:
        raise ValueError("No project section")
    body, count = re.subn(
        r'(?m)^version\s*=\s*"[^"\r\n]+"',
        f'version = "{version}"', section["body"],
    )
    if count != 1:
        raise ValueError("Expected exactly one project version")
    updated = raw[:section.start("body")] + body + raw[section.end("body"):]
    tomllib.loads(updated)
    project.write_bytes(updated.encode("utf-8"))
    return version


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=date.today())
    parser.add_argument("--base", help="Release number, for example 0.2.0")
    args = parser.parse_args()
    try:
        version = stamp(ROOT / "pyproject.toml", args.date, args.base)
    except ValueError as exc:
        parser.error(str(exc))
    print(version)


if __name__ == "__main__":
    main()
