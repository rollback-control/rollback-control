"""Tests for automated SemVer tag generation and build-time dynamic version injection."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backend

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TestReleaseVersioning(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.release_version = _load_module("release_version", REPO_ROOT / "packaging" / "release_version.py")
        cls.pdf_renderer = _load_module("render_manual_pdf_ver", REPO_ROOT / "packaging" / "render_manual_pdf.py")

    def test_initial_release_ignores_rolling_latest_tag_and_starts_at_v1_0_0(self) -> None:
        res = self.release_version.compute_next_release(
            existing_tags=["latest", "latest-enterprise", "nightly"],
            commit_messages=["Merge pull request #10 from rollback-control/fix/something"],
            initial_version="1.0.0",
        )
        self.assertTrue(res["should_release"])
        self.assertEqual(res["version"], "1.0.0")
        self.assertEqual(res["tag"], "v1.0.0")
        self.assertEqual(res["bump_level"], "initial")
        self.assertFalse(res["is_prerelease"])

    def test_semver_bumps_patch_minor_major_and_sorts_numerically(self) -> None:
        tags = ["latest", "v1.0.0", "v1.9.0", "v1.10.0", "v1.2.5"]

        patch_res = self.release_version.compute_next_release(
            existing_tags=tags,
            commit_messages=["fix(ledger): harden timeout retry"],
        )
        self.assertEqual(patch_res["tag"], "v1.10.1")
        self.assertEqual(patch_res["bump_level"], "patch")

        minor_res = self.release_version.compute_next_release(
            existing_tags=tags,
            commit_messages=["feat(cli): add export subcommand"],
        )
        self.assertEqual(minor_res["tag"], "v1.11.0")
        self.assertEqual(minor_res["bump_level"], "minor")

        major_bang = self.release_version.compute_next_release(
            existing_tags=tags,
            commit_messages=["feat(storage)!: drop legacy v0 schema"],
        )
        self.assertEqual(major_bang["tag"], "v2.0.0")
        self.assertEqual(major_bang["bump_level"], "major")

        major_footer = self.release_version.compute_next_release(
            existing_tags=tags,
            commit_messages=["refactor(core): update guard API\n\nBREAKING CHANGE: signature changed"],
        )
        self.assertEqual(major_footer["tag"], "v2.0.0")
        self.assertEqual(major_footer["bump_level"], "major")

    def test_skip_release_opt_out_and_invalid_version_fail_closed(self) -> None:
        skipped = self.release_version.compute_next_release(
            existing_tags=["v1.0.0"],
            commit_messages=["docs: fix typo in README [skip release]"],
        )
        self.assertFalse(skipped["should_release"])
        self.assertEqual(skipped["bump_level"], "skip")
        self.assertEqual(skipped["tag"], "")

        with self.assertRaises(ValueError):
            self.release_version.normalize_version("not-a-version")

    def test_git_repo_compute_next_is_idempotent_on_already_tagged_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git = lambda *args: subprocess.run(  # noqa: E731
                ["git", "-C", str(repo), *args],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            git("init")
            git("config", "user.name", "Test User")
            git("config", "user.email", "test@example.com")

            (repo / "app.txt").write_text("v1\n", encoding="utf-8")
            git("add", "app.txt")
            git("commit", "-m", "chore: initial commit")
            git("tag", "latest")

            first = self.release_version.compute_next_release_for_repo(repo, initial_version="1.0.0")
            self.assertEqual(first["tag"], "v1.0.0")
            self.assertFalse(first["tag_already_exists_on_head"])

            # Tag HEAD with v1.0.0 and confirm re-running on the same HEAD reuses v1.0.0
            git("tag", "-a", "v1.0.0", "-m", "Release v1.0.0")
            rerun = self.release_version.compute_next_release_for_repo(repo, initial_version="1.0.0")
            self.assertEqual(rerun["tag"], "v1.0.0")
            self.assertTrue(rerun["tag_already_exists_on_head"])

            # Merge a feature commit and confirm next tag advances to v1.1.0
            (repo / "app.txt").write_text("v2\n", encoding="utf-8")
            git("add", "app.txt")
            git("commit", "-m", "feat(core): add automatic tag test")
            second = self.release_version.compute_next_release_for_repo(repo, initial_version="1.0.0")
            self.assertEqual(second["tag"], "v1.1.0")
            self.assertFalse(second["tag_already_exists_on_head"])

            # Verify CLI writes GitHub Actions outputs cleanly
            gh_out = repo / "github_output.txt"
            rc = self.release_version.main(
                ["compute-next", "--repo-root", str(repo), "--github-output", str(gh_out)]
            )
            self.assertEqual(rc, 0)
            out_text = gh_out.read_text(encoding="utf-8")
            self.assertIn("should_release=true\n", out_text)
            self.assertIn("release_version=1.1.0\n", out_text)
            self.assertIn("release_tag=v1.1.0\n", out_text)

    def test_github_merge_commit_honors_skip_release_only_when_every_merged_commit_opts_out(self) -> None:
        """A "Merge pull request" commit hides branch markers; v1.0.1 was cut that way from a docs-only PR."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                ).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Test User")
            git("config", "user.email", "test@example.com")
            git("commit", "--allow-empty", "-m", "chore: initial commit")
            git("tag", "-a", "v1.0.0", "-m", "Release v1.0.0")

            def merge_branch(name: str, *messages: str) -> None:
                git("checkout", "-q", "-b", name, "main")
                for message in messages:
                    git("commit", "--allow-empty", "-m", message)
                git("checkout", "-q", "main")
                git("merge", "--no-ff", "-m", f"Merge pull request #1 from rollback-control/{name}", name)

            # Every merged commit opts out -> no release, even though HEAD's own message has no marker.
            merge_branch("docs/all-skip", "docs: add ADOPTERS.md [skip release]", "docs: fix typo [no release]")
            skipped = self.release_version.compute_next_release_for_repo(repo)
            self.assertFalse(skipped["should_release"])
            self.assertEqual(skipped["bump_level"], "skip")
            self.assertEqual(skipped["tag"], "")
            self.assertEqual(skipped["previous_tag"], "v1.0.0")
            self.assertFalse(skipped["tag_already_exists_on_head"])

            # One unmarked feat commit among skipped ones -> still a minor release (fail toward releasing).
            merge_branch("feature/mixed", "docs: notes [skip release]", "feat(cli): add export subcommand")
            mixed = self.release_version.compute_next_release_for_repo(repo)
            self.assertTrue(mixed["should_release"])
            self.assertEqual(mixed["tag"], "v1.1.0")
            git("tag", "-a", "v1.1.0", "-m", "Release v1.1.0")

            # Re-running on the already-tagged merge commit reuses its tag.
            rerun = self.release_version.compute_next_release_for_repo(repo)
            self.assertEqual(rerun["tag"], "v1.1.0")
            self.assertTrue(rerun["tag_already_exists_on_head"])

            # No markers anywhere -> patch release, as before.
            merge_branch("fix/plain", "fix(ledger): harden timeout retry")
            plain = self.release_version.compute_next_release_for_repo(repo)
            self.assertTrue(plain["should_release"])
            self.assertEqual(plain["tag"], "v1.1.1")

            # A branch containing only a merge of main brings in no non-merge commits -> releases normally.
            git("tag", "-a", "v1.1.1", "-m", "Release v1.1.1")
            git("checkout", "-q", "-b", "sync/only-merges", "v1.0.0")
            git("merge", "--no-ff", "-m", "Merge branch 'main' into sync/only-merges", "main")
            git("checkout", "-q", "main")
            git("merge", "--no-ff", "-m", "Merge pull request #9 from rollback-control/sync/only-merges",
                "sync/only-merges")
            only_merges = self.release_version.compute_next_release_for_repo(repo)
            self.assertTrue(only_merges["should_release"])
            self.assertEqual(only_merges["tag"], "v1.1.2")

            # Squash merge (single parent) with the marker in its title -> skipped, as before.
            git("commit", "--allow-empty", "-m", "docs: add ADOPTERS.md (#13) [skip release]")
            squashed = self.release_version.compute_next_release_for_repo(repo)
            self.assertFalse(squashed["should_release"])
            self.assertEqual(squashed["bump_level"], "skip")

    def test_backend_and_pdf_renderer_honor_build_version_and_sdist_rebuilds_same_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dist_dir = tmp_path / "dist"
            venv_dir = tmp_path / "venv_sdist"

            with mock.patch.dict(os.environ, {"ROLLBACK_CONTROL_BUILD_VERSION": "v1.2.3"}):
                self.assertEqual(backend._resolve_package_version(), "1.2.3")
                self.assertEqual(self.pdf_renderer.load_package_metadata(REPO_ROOT)["version"], "1.2.3")

                whl_name = backend.build_wheel(str(dist_dir))
                sdist_name = backend.build_sdist(str(dist_dir))

            self.assertEqual(whl_name, "rollback_control-1.2.3-py3-none-any.whl")
            self.assertEqual(sdist_name, "rollback_control-1.2.3.tar.gz")

            with zipfile.ZipFile(dist_dir / whl_name, "r") as zf:
                meta = zf.read("rollback_control-1.2.3.dist-info/METADATA").decode("utf-8")
                prov = json.loads(zf.read("rollback_control-1.2.3.dist-info/build_provenance.json").decode("utf-8"))
            self.assertIn("Version: 1.2.3", meta)
            self.assertEqual(prov["package_version"], "1.2.3")

            with tarfile.open(dist_dir / sdist_name, "r:gz") as tf:
                pkg_info = tf.extractfile("rollback_control-1.2.3/PKG-INFO")
                pyproject_member = tf.extractfile("rollback_control-1.2.3/pyproject.toml")
                assert pkg_info is not None and pyproject_member is not None
                self.assertIn("Version: 1.2.3", pkg_info.read().decode("utf-8"))
                shipped_pyproject = pyproject_member.read().decode("utf-8")
            # pyproject.toml ships byte-for-byte unchanged; the sdist's PKG-INFO alone pins the version.
            self.assertEqual(shipped_pyproject, (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
            self.assertNotRegex(shipped_pyproject, r'(?m)^version\s*=')

            # Installing the sdist in a clean venv WITHOUT ROLLBACK_CONTROL_BUILD_VERSION preserves 1.2.3
            subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
            scripts_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
            venv_python = scripts_dir / ("python.exe" if os.name == "nt" else "python")
            clean_env = {k: v for k, v in os.environ.items() if k != "ROLLBACK_CONTROL_BUILD_VERSION"}
            install_proc = subprocess.run(
                [
                    str(venv_python),
                    "-m",
                    "pip",
                    "install",
                    "--no-cache-dir",
                    "--no-build-isolation",
                    "--no-deps",
                    str(dist_dir / sdist_name),
                ],
                env=clean_env,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(install_proc.returncode, 0, install_proc.stderr)

            ver_proc = subprocess.run(
                [str(venv_python), "-c", "import rollback_control; print(rollback_control.__version__)"],
                env=clean_env,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(ver_proc.stdout.strip(), "1.2.3")

            with (
                mock.patch.dict(os.environ, {"ROLLBACK_CONTROL_BUILD_VERSION": "bad version!"}),
                self.assertRaises(ValueError),
            ):
                backend._resolve_package_version()

    def test_no_hand_maintained_version_strings_remain_in_repository(self) -> None:
        """The Git tag is the only version source: no static version in pyproject, citations or fallbacks."""
        import tomllib

        project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertNotIn("version", project)
        self.assertNotIn("classifiers", project)
        self.assertEqual(sorted(project["dynamic"]), ["classifiers", "version"])

        citation = (REPO_ROOT / "CITATION.cff").read_text(encoding="utf-8")
        self.assertNotRegex(citation, r"(?m)^(version|date-released):")

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotRegex(readme, r"(?m)^\s*version = \{")  # README BibTeX
        self.assertNotRegex(readme, r"img\.shields\.io/badge/release-")  # static release badge
        self.assertIn("img.shields.io/github/v/release/rollback-control/rollback-control", readme)

        for rel_path in ("backend.py", "src/rollback_control/__init__.py", "packaging/render_manual_pdf.py"):
            text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            self.assertNotRegex(text, r'(?:return|"version":|VERSION =)\s*"\d+\.\d+\.\d+', rel_path)
        self.assertNotIn("['project']['version']", (REPO_ROOT / "packaging" / "build_macos_dmg.sh").read_text("utf-8"))

    def test_backend_renderer_and_runtime_share_one_version_resolution(self) -> None:
        import rollback_control

        scm = backend._scm_version
        clean_env = {k: v for k, v in os.environ.items() if k != scm.BUILD_VERSION_ENV}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            expected = scm.resolve_version(REPO_ROOT)
            self.assertRegex(expected, scm.DERIVED_VERSION_RE)
            self.assertEqual(backend._resolve_package_version(), expected)
            self.assertEqual(self.pdf_renderer.load_package_metadata(REPO_ROOT)["version"], expected)
            cli = subprocess.run(
                [sys.executable, str(REPO_ROOT / "backend.py"), "--print-version"],
                env=clean_env, check=True, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(cli.stdout.strip(), expected)
            # A source tree with no Git metadata, PKG-INFO or build env reports the explicit unknown marker.
            with tempfile.TemporaryDirectory() as empty_root:
                self.assertEqual(scm.resolve_version(empty_root), scm.UNKNOWN_VERSION)
                self.assertEqual(self.pdf_renderer.load_package_metadata(Path(empty_root))["version"], scm.UNKNOWN_VERSION)
        self.assertRegex(rollback_control.__version__, scm.DERIVED_VERSION_RE)

    def test_development_status_is_derived_from_version_and_capped_fail_closed(self) -> None:
        derive = backend._derive_development_status_level
        self.assertEqual(derive("1.1.0a1"), 3)
        self.assertEqual(derive("1.1.0b2"), 4)
        self.assertEqual(derive("2.0.0rc1"), 4)
        self.assertEqual(derive("0.9.3"), 4)
        self.assertEqual(derive("1.0.0"), 5)
        self.assertEqual(derive("1.0.1.dev3+g14124f5.dirty"), 5)
        with self.assertRaises(ValueError):
            derive("not-a-version")

        classifiers = backend._load_classifiers("1.0.0")
        self.assertEqual(classifiers[0], "Development Status :: 4 - Beta")  # capped by max-development-status = 4
        self.assertEqual(backend._load_classifiers("1.1.0a1")[0], "Development Status :: 3 - Alpha")
        self.assertIn("License :: OSI Approved :: MIT License", classifiers)
        self.assertEqual(sum(c.startswith("Development Status ::") for c in classifiers), 1)

        def write_pyproject(root: Path, tool_body: str) -> str:
            (root / "pyproject.toml").write_text(f"[tool.rollback_control]\n{tool_body}\n", encoding="utf-8")
            return str(root)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            uncapped = write_pyproject(root, 'max-development-status = 5\nclassifiers = ["Topic :: Utilities"]')
            self.assertEqual(backend._load_classifiers("1.0.0", uncapped)[0], "Development Status :: 5 - Production/Stable")
            for bad_tool in (
                'classifiers = []',
                'classifiers = ["Development Status :: 5 - Production/Stable"]',
                'max-development-status = 6\nclassifiers = ["Topic :: Utilities"]',
                'max-development-status = true\nclassifiers = ["Topic :: Utilities"]',
            ):
                with self.subTest(bad_tool=bad_tool), self.assertRaises(ValueError):
                    backend._load_classifiers("1.0.0", write_pyproject(root, bad_tool))
            (root / "pyproject.toml").unlink()
            with self.assertRaises(ValueError):
                backend._load_classifiers("1.0.0", str(root))

    def test_git_tag_derivation_covers_tagged_dev_dirty_prerelease_and_foreign_repos(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git executable not available")
        scm = backend._scm_version

        def make_git(repo: Path):
            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
                     "-c", f"core.hooksPath={os.devnull}", *args],
                    check=True, capture_output=True, text=True, encoding="utf-8",
                ).stdout.strip()
            return git

        def commit(repo: Path, git, content: str, message: str) -> None:
            (repo / "app.txt").write_text(content, encoding="utf-8")
            git("add", "app.txt")
            git("commit", "-m", message)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git = make_git(repo)
            git("init")
            git("config", "user.name", "Test User")
            git("config", "user.email", "test@example.com")

            commit(repo, git, "0\n", "chore: initial commit")
            self.assertIsNone(scm.version_from_git(repo))  # no release tag yet
            self.assertEqual(scm.resolve_version(repo), scm.UNKNOWN_VERSION)

            git("tag", "latest")  # non-version tags are ignored
            git("tag", "-a", "v1.0.0", "-m", "Release v1.0.0")
            self.assertEqual(scm.version_from_git(repo), "1.0.0")

            commit(repo, git, "1\n", "fix: one")
            commit(repo, git, "2\n", "fix: two")
            sha = git("rev-parse", "--short=7", "HEAD")
            self.assertEqual(scm.version_from_git(repo), f"1.0.1.dev2+g{sha}")

            (repo / "app.txt").write_text("uncommitted\n", encoding="utf-8")
            self.assertEqual(scm.version_from_git(repo), f"1.0.1.dev2+g{sha}.dirty")
            git("checkout", "--", "app.txt")

            git("tag", "-a", "v9.9.9-enterprise", "-m", "non-PEP 440 tag must be skipped")
            self.assertEqual(scm.version_from_git(repo), f"1.0.1.dev2+g{sha}")

            git("tag", "-a", "v1.1.0", "-m", "Release v1.1.0")
            self.assertEqual(scm.version_from_git(repo), "1.1.0")
            commit(repo, git, "rc\n", "feat: release candidate")
            git("tag", "-a", "v1.2.0rc1", "-m", "Pre-release")
            self.assertEqual(scm.version_from_git(repo), "1.2.0rc1")
            commit(repo, git, "3\n", "fix: after rc")
            sha = git("rev-parse", "--short=7", "HEAD")
            self.assertEqual(scm.version_from_git(repo), f"1.2.0rc1.post1.dev0+g{sha}")

            for derived in ("1.0.0", f"1.0.1.dev2+g{sha}.dirty", f"1.2.0rc1.post1.dev0+g{sha}"):
                self.assertRegex(derived, scm.DERIVED_VERSION_RE)

            # A source tree nested inside an unrelated repository never borrows that repository's tags.
            nested = repo / "vendored_src"
            nested.mkdir()
            self.assertIsNone(scm.version_from_git(nested))

            # Precedence: build env > sdist PKG-INFO > git; invalid env values fail closed.
            (repo / "PKG-INFO").write_text("Metadata-Version: 2.1\nName: x\nVersion: 4.5.6\n\nbody\n", "utf-8")
            clean_env = {k: v for k, v in os.environ.items() if k != scm.BUILD_VERSION_ENV}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertEqual(scm.resolve_version(repo), "4.5.6")
            with mock.patch.dict(os.environ, {scm.BUILD_VERSION_ENV: "v7.8.9"}):
                self.assertEqual(scm.resolve_version(repo), "7.8.9")
            for bad in ("bad version!", "v1.2", "1.2.3+local"):
                with (
                    self.subTest(bad=bad),
                    mock.patch.dict(os.environ, {scm.BUILD_VERSION_ENV: bad}),
                    self.assertRaises(ValueError),
                ):
                    scm.resolve_version(repo)
            (repo / "PKG-INFO").write_text("Metadata-Version: 2.1\nVersion: garbage\n", "utf-8")
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertEqual(scm.resolve_version(repo), f"1.2.0rc1.post1.dev0+g{sha}")

            # Ambient GIT_DIR (e.g. inside a git hook) must not redirect the lookup to another repository.
            with mock.patch.dict(os.environ, {"GIT_DIR": str(REPO_ROOT / ".git")}):
                self.assertEqual(scm.version_from_git(repo), f"1.2.0rc1.post1.dev0+g{sha}")

    def test_git_archive_source_downloads_carry_the_release_version_without_dot_git(self) -> None:
        """GitHub "Source code" archives are produced by `git archive`; export-subst fills in the tag."""
        if shutil.which("git") is None:
            self.skipTest("git executable not available")
        scm = backend._scm_version
        self.assertIn(".git_archival.txt export-subst", (REPO_ROOT / ".gitattributes").read_text("utf-8"))
        archival_template = (REPO_ROOT / ".git_archival.txt").read_text("utf-8")
        self.assertIsNone(scm.version_from_archival(REPO_ROOT))  # unsubstituted in a normal checkout

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
                     "-c", f"core.hooksPath={os.devnull}", *args],
                    check=True, capture_output=True, text=True, encoding="utf-8",
                ).stdout.strip()

            git("init")
            git("config", "user.name", "Test User")
            git("config", "user.email", "test@example.com")
            (repo / ".gitattributes").write_text(".git_archival.txt export-subst\n", encoding="utf-8")
            (repo / ".git_archival.txt").write_text(archival_template, encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "chore: initial")
            git("tag", "-a", "v2.3.4", "-m", "Release v2.3.4")
            git("tag", "-a", "v9.0.0-enterprise", "-m", "excluded")

            def archived_version(name: str) -> str | None:
                out_dir = Path(tmp) / name
                out_dir.mkdir()
                tar_path = Path(tmp) / f"{name}.tar"
                git("archive", "--format=tar", f"--output={tar_path}", "HEAD")
                with tarfile.open(tar_path) as tf:
                    tf.extractall(out_dir, filter="data")
                self.assertFalse((out_dir / ".git").exists())
                return scm.version_from_archival(out_dir)

            self.assertEqual(archived_version("on_tag"), "2.3.4")
            (repo / "app.txt").write_text("next\n", encoding="utf-8")
            git("add", "app.txt")
            git("commit", "-m", "fix: next")
            sha = git("rev-parse", "--short=7", "HEAD")
            self.assertEqual(archived_version("after_tag"), f"2.3.5.dev1+g{sha}")

if __name__ == "__main__":
    unittest.main()
