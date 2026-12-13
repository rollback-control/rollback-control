"""Tests for automated SemVer tag generation and build-time dynamic version injection."""

from __future__ import annotations

import importlib.util
import json
import os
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
                self.assertIn('version = "1.2.3"', pyproject_member.read().decode("utf-8"))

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

    def test_static_version_references_match_pyproject_and_never_hardcode_release_badge(self) -> None:
        """Every hard-coded version string stays in lockstep with ``pyproject.toml`` (no stale public docs)."""
        import re
        import tomllib

        pyproject_version = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
            "version"
        ]
        self.assertEqual(backend.DEFAULT_VERSION, pyproject_version)
        self.assertEqual(backend._read_pyproject_version(str(REPO_ROOT)), pyproject_version)

        citation = (REPO_ROOT / "CITATION.cff").read_text(encoding="utf-8")
        self.assertRegex(citation, rf"(?m)^version: {re.escape(pyproject_version)}$")

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        bibtex_versions = re.findall(r"(?m)^\s*version = \{([^}]*)\},$", readme)
        self.assertEqual(bibtex_versions, [pyproject_version], "README BibTeX version must match pyproject.toml")
        # The release badge is resolved live from GitHub Releases; a static badge drifts on every auto-tag.
        self.assertNotRegex(readme, r"img\.shields\.io/badge/release-")
        self.assertIn("img.shields.io/github/v/release/rollback-control/rollback-control", readme)

        # Last-resort fallbacks (no installed metadata, no pyproject.toml) must not report a stale version.
        init_src = (REPO_ROOT / "src" / "rollback_control" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn(f'    return "{pyproject_version}"\n', init_src)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ROLLBACK_CONTROL_BUILD_VERSION", None)
            with tempfile.TemporaryDirectory() as empty_root:
                self.assertEqual(self.pdf_renderer.load_package_metadata(Path(empty_root))["version"], pyproject_version)


if __name__ == "__main__":
    unittest.main()
