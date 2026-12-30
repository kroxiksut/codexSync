# Development versions

The project version lives in `pyproject.toml`. A development build is displayed
as `0.2.0-dev-301226-1` in the CLI and Windows version resources. The package
metadata uses the equivalent PEP 440 spelling `0.2.0.dev2026123001`.

Before preparing a new development build, run
`python scripts/stamp_version.py` from the repository. It uses the local date
and increments the number for another build on the same day. Use
`--base 0.2.1` to change the release number and `--date YYYY-MM-DD` to set the
date explicitly. The command changes only `pyproject.toml` and never runs Git.
Do not stamp again when committing an already stamped build.

Development stamps are for local builds. For a public release, follow
[PUBLISHING.md](PUBLISHING.md) to set the release version and changelog.
