"""The release tag, the package version and the changelog must name one build.

`scripts/release_meta.py` runs first in the release workflow and stops it
before anything is built or uploaded; a PyPI version number can never be
uploaded twice, so a mismatch found after the upload is a mismatch for good.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("release_meta", REPO_ROOT / "scripts" / "release_meta.py")
assert _spec is not None and _spec.loader is not None
meta = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(meta)

REPO = "https://github.com/kroxiksut/codexSync"


def _root(version: str, changelog: str) -> tempfile.TemporaryDirectory[str]:
    folder = tempfile.TemporaryDirectory()
    root = Path(folder.name)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "codexsync"\nversion = "{version}"\n\n[project.urls]\nRepository = "{REPO}"\n',
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return folder


class TagTests(unittest.TestCase):
    def test_a_development_tag_can_be_compared_but_never_published(self) -> None:
        self.assertEqual(meta.version_from_tag("v0.2.0-dev.2026123001"), "0.2.0.dev2026123001")
        self.assertTrue(meta.is_prerelease("0.2.0.dev2026123001"))
        with _root("0.2.0.dev2026123001", "## [0.2.0.dev2026123001] - 2026-12-30\n") as folder:
            self.assertTrue(any("cannot be published" in problem for problem in
                                meta.check("v0.2.0-dev.2026123001", Path(folder))))

    def test_the_readable_tag_is_the_pep_440_version(self) -> None:
        self.assertEqual(meta.version_from_tag("v0.2.0-alpha.1"), "0.2.0a1")
        self.assertEqual(meta.version_from_tag("v0.2.0-beta.2"), "0.2.0b2")
        self.assertEqual(meta.version_from_tag("v0.2.0-rc.1"), "0.2.0rc1")
        self.assertEqual(meta.version_from_tag("v0.2.0a1"), "0.2.0a1")
        self.assertEqual(meta.version_from_tag("v0.2.0"), "0.2.0")

    def test_anything_else_is_refused(self) -> None:
        for tag in ("latest", "v0.2.0-dev", "v0.2.0+local", "0.2.0 alpha"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                meta.version_from_tag(tag)

    def test_only_a_labelled_version_is_a_prerelease(self) -> None:
        self.assertTrue(meta.is_prerelease("0.2.0a1"))
        self.assertTrue(meta.is_prerelease("0.2.0rc1"))
        self.assertFalse(meta.is_prerelease("0.2.0"))


class CheckTests(unittest.TestCase):
    CHANGELOG = "# Changelog\n\n## [0.2.0a1] - 2026-10-08\n\nIntro.\n\n### Added\n- x\n\n## [0.1.2] - 2026-03-21\n"

    def test_a_tag_that_matches_both_files_passes(self) -> None:
        with _root("0.2.0a1", self.CHANGELOG) as folder:
            self.assertEqual(meta.check("v0.2.0-alpha.1", Path(folder)), [])

    def test_a_tag_for_another_version_is_refused(self) -> None:
        with _root("0.2.0a1", self.CHANGELOG) as folder:
            problems = meta.check("v0.2.0", Path(folder))
        self.assertTrue(any("pyproject.toml declares 0.2.0a1" in problem for problem in problems))

    def test_an_undated_or_unreleased_section_is_refused(self) -> None:
        undated = "## [Unreleased]\n\n## [0.2.0a1] - Unreleased\n\nIntro.\n"
        with _root("0.2.0a1", undated) as folder:
            problems = meta.check("v0.2.0-alpha.1", Path(folder))
        self.assertTrue(any("no release date" in problem for problem in problems))
        self.assertTrue(any("[Unreleased]" in problem for problem in problems))

    def test_a_version_without_a_section_is_refused(self) -> None:
        with _root("0.2.0a2", self.CHANGELOG) as folder:
            problems = meta.check("v0.2.0-alpha.2", Path(folder))
        self.assertTrue(any("no section for 0.2.0a2" in problem for problem in problems))


class NotesTests(unittest.TestCase):
    def test_the_body_is_the_introduction_and_a_link_to_the_rest(self) -> None:
        changelog = "## [0.2.0a1] - 2026-10-08\n\nWhy alpha.\n\n**Install.** pip.\n\n### Added\n- long list\n"
        with _root("0.2.0a1", changelog) as folder:
            notes = meta.release_notes("v0.2.0-alpha.1", Path(folder))
        self.assertIn("Why alpha.", notes)
        self.assertIn("**Install.** pip.", notes)
        self.assertNotIn("long list", notes)
        self.assertIn(f"{REPO}/blob/v0.2.0-alpha.1/CHANGELOG.md", notes)


class PypiReadmeTests(unittest.TestCase):
    def test_relative_links_and_images_are_pinned_to_the_tag(self) -> None:
        text = (
            '<img src="assets/brand/brand-mark.png"> <a href="./README.ru.md">ru</a>\n'
            "[Sync](docs/en/SYNC.md#handing-work-over) ![shot](docs/shot.png) [x](https://e.org) [top](#install)\n"
        )
        out = meta.pypi_readme(text, repo=REPO, ref="v0.2.0-alpha.1")
        self.assertIn('src="https://raw.githubusercontent.com/kroxiksut/codexSync/v0.2.0-alpha.1/assets/brand/brand-mark.png"', out)
        self.assertIn(f'href="{REPO}/blob/v0.2.0-alpha.1/README.ru.md"', out)
        self.assertIn(f"({REPO}/blob/v0.2.0-alpha.1/docs/en/SYNC.md#handing-work-over)", out)
        self.assertIn("(https://raw.githubusercontent.com/kroxiksut/codexSync/v0.2.0-alpha.1/docs/shot.png)", out)
        self.assertIn("(https://e.org)", out)
        self.assertIn("(#install)", out)

    def test_github_alerts_become_a_label(self) -> None:
        out = meta.pypi_readme("> [!IMPORTANT]\n> Windows only.\n", repo=REPO, ref="v1")
        self.assertEqual(out, "> **Important**\n> Windows only.\n")

    def test_the_real_readme_keeps_no_relative_target(self) -> None:
        text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        out = meta.pypi_readme(text, repo=REPO, ref="v0.2.0-alpha.1")
        targets = re.findall(r'(?:src|href)="([^"]+)"', out) + re.findall(r"\]\(([^)\s]+)\)", out)
        self.assertTrue(targets)
        for target in targets:
            with self.subTest(target=target):
                self.assertRegex(target, r"^(https?://|#)")
        self.assertNotIn("[!", out)


class PrereleaseDocsTests(unittest.TestCase):
    def test_install_commands_do_not_silently_select_the_stable_cli(self) -> None:
        readmes = [REPO_ROOT / name for name in ("README.md", "README.ru.md", "README.zh.md")]
        for lang in ("en", "ru", "zh"):
            readmes.append(REPO_ROOT / "docs" / lang / "README.md")
        gui_pages = [REPO_ROOT / "docs" / lang / "GUI.md" for lang in ("en", "ru", "zh")]
        for path in readmes + gui_pages:
            with self.subTest(page=path.relative_to(REPO_ROOT)):
                contents = path.read_text(encoding="utf-8")
                self.assertRegex(contents, r'pip install --upgrade --pre "codexsync\[gui\]"')
                if path in readmes:
                    self.assertRegex(contents, r"(?m)^python -m pip install --upgrade --pre codexsync\b")
                    self.assertIn('pip install --upgrade "codexsync<0.2"', contents)
                if path.parent.parent == REPO_ROOT / "docs" and path in readmes:
                    self.assertIn('pipx install --pip-args="--pre" "codexsync[gui]"', contents)
                    self.assertIn('pipx upgrade --pip-args="--pre" codexsync', contents)
                    self.assertRegex(contents, r"/bin/pip install --pre ")
                    self.assertRegex(contents, r"/bin/pip install --upgrade --pre ")

    def test_release_notes_distinguish_candidate_checks_from_historical_checks(self) -> None:
        notes = meta.release_notes("v0.2.0-alpha.2", REPO_ROOT)
        self.assertIn('pip install --upgrade --pre "codexsync[gui]"', notes)
        self.assertRegex(notes, r"(?is)validation.*?1–3.*?pending.*?4–10.*?pending")
        self.assertIn("docs/dev/PUBLISHING.md", notes)

    def test_support_policy_does_not_require_stable_users_to_install_an_alpha(self) -> None:
        policy = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
        self.assertRegex(policy, r"(?m)^\| 0\.2\.0 pre-releases and main \|")
        self.assertRegex(policy, r"(?m)^\| 0\.1\.x \(stable\) \|.*until 0\.2\.0 is released")

    def test_new_chat_visibility_requires_a_person_to_request_rebuild(self) -> None:
        checklist = (REPO_ROOT / "docs/dev/PUBLISHING.md").read_text(encoding="utf-8")
        scenario = checklist.split("6. **A new chat travels**", 1)[1].split("7. **", 1)[0]
        self.assertIn("D-032", scenario)
        self.assertIn("sessions catalogue", scenario)
        self.assertIn("--confirm-plan <id>", scenario)
        self.assertIn("not_listed=0", scenario)


class WorkflowTests(unittest.TestCase):
    def test_publishers_wait_for_all_artifact_builds_and_checks(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        jobs = dict(re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow.split("\njobs:\n", 1)[1]))
        required = {"meta", "dist", "exe", "linux", "linux-check", "npm", "npm-check"}
        for job, switch in (("pypi", "publish_pypi"), ("npm-publish", "publish_npm"), ("github-release", "github_release")):
            with self.subTest(job=job):
                needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", jobs[job])
                self.assertIsNotNone(needs)
                self.assertEqual(set(needs[1].split(", ")), required)
                self.assertIn(f"    if: ${{{{ inputs.{switch} && inputs.ref == '' }}}}", jobs[job])

        # Both npm jobs must also run in a rehearsal, when publication is disabled.
        for job in ("npm", "npm-check"):
            with self.subTest(job=job):
                self.assertNotRegex(jobs[job], r"(?m)^    if:")


class PackageMetadataTests(unittest.TestCase):
    """What PyPI shows and what builds the wheel must agree with the release (CS-555/556)."""

    def setUp(self) -> None:
        import tomllib

        self.project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_a_licence_expression_asks_for_a_setuptools_that_reads_it(self) -> None:
        # `license = "<SPDX>"` and `license-files` (PEP 639) need setuptools 77.
        self.assertIsInstance(self.project["project"]["license"], str)
        floors = [
            tuple(int(part) for part in re.match(r"setuptools>=([\d.]+)", item).group(1).split("."))
            for item in self.project["build-system"]["requires"] if item.startswith("setuptools")
        ]
        self.assertEqual(len(floors), 1)
        self.assertGreaterEqual(floors[0], (77,))
        self.assertFalse(
            [c for c in self.project["project"]["classifiers"] if c.startswith("License ::")],
            "PEP 639 refuses a licence classifier beside a licence expression",
        )

    def test_a_release_without_a_label_is_not_called_alpha(self) -> None:
        version = self.project["project"]["version"]
        status = [c for c in self.project["project"]["classifiers"] if c.startswith("Development Status ::")]
        self.assertEqual(len(status), 1)
        if not meta.is_prerelease(version):
            self.assertNotIn("Alpha", status[0])

if __name__ == "__main__":
    unittest.main()
