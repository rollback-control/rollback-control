"""
Regression tests for acceptance verification and installed-wheel execution.

Verifies that `rollback-control verify --suite acceptance` (and `--suite all`)
succeeds with 5/5 automated checks when run from an empty directory outside
the source repository, and that Check 5 / Gate 6 report accurate diagnostics
on missing metadata or license artifacts.
"""

import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backend

from rollback_control.scenarios import config as scenario_config
from rollback_control.verification import acceptance

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeDistribution:
    def __init__(self, version: str = "0.1.0a1", entry_points=None, files=None, metadata=None):
        self.version = version
        self.entry_points = list(entry_points or [])
        self._files = dict(files or {})
        self.metadata = dict(metadata or {})

    def read_text(self, filename: str):
        return self._files.get(filename)


class TestAcceptancePackaging(unittest.TestCase):
    def test_acceptance_suite_passes_from_empty_working_directory(self):
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as empty_dir:
            try:
                os.chdir(empty_dir)
                result = acceptance.run_acceptance_suite(verbose=False, output_dir="output")
            finally:
                os.chdir(original_cwd)

            self.assertEqual(result["overall_status"], "PASSED")
            self.assertEqual(result["automated_checks_summary"]["passed"], 5)
            self.assertEqual(result["automated_checks_summary"]["total"], 5)

            check5 = next(c for c in result["automated_checks"] if c["item"] == 5)
            self.assertEqual(check5["status"], "PASS")
            self.assertNotIn("src/rollback_control/cli.py", check5["evidence"])

            gate6 = next(g for g in result["documentary_gates"] if g["item"] == 6)
            self.assertEqual(gate6["status"], "PASS")
            self.assertIn("USPTO patent application submitted", gate6["evidence"])

    def test_check5_fails_when_installed_distribution_lacks_console_script(self):
        fake_dist = _FakeDistribution(version="0.1.0a1", entry_points=[])
        with mock.patch.object(importlib.metadata, "distribution", return_value=fake_dist):
            passed, evidence = acceptance._verify_cli_interface()

        self.assertFalse(passed)
        self.assertIn("missing console_scripts entry point", evidence)

    def test_check5_handles_uninstalled_source_import_without_cwd_dependency(self):
        with mock.patch.object(
            importlib.metadata,
            "distribution",
            side_effect=importlib.metadata.PackageNotFoundError("rollback_control"),
        ):
            passed, evidence = acceptance._verify_cli_interface()

        self.assertTrue(passed)
        self.assertIn("rollback_control.cli:main", evidence)

    def test_gate6_fails_with_dynamic_evidence_when_license_files_missing(self):
        fake_dist = _FakeDistribution(version="0.1.0a1", files={}, metadata={"License": "MIT"})
        with tempfile.TemporaryDirectory() as fake_root:
            fake_module_file = str(
                Path(fake_root) / "site-packages" / "rollback_control" / "verification" / "acceptance.py"
            )
            with (
                mock.patch.object(importlib.metadata, "distribution", return_value=fake_dist),
                mock.patch.object(acceptance, "__file__", fake_module_file),
            ):
                passed, evidence = acceptance._verify_licensing_gate()

            self.assertFalse(passed)
            self.assertIn("Missing required license/packaging artifacts", evidence)
            self.assertNotIn("10,169", evidence)

            # Non-MIT metadata or non-MIT LICENSE text must also be rejected when no valid MIT source root exists
            non_mit_dist = _FakeDistribution(
                version="0.1.0a1",
                files={
                    "licenses/LICENSE": "Proprietary License\n" + ("x" * 1200),
                    "licenses/NOTICE": "Proprietary notice",
                },
                metadata={"License": "Proprietary"},
            )
            with (
                mock.patch.object(importlib.metadata, "distribution", return_value=non_mit_dist),
                mock.patch.object(acceptance, "__file__", fake_module_file),
            ):
                non_mit_passed, non_mit_evidence = acceptance._verify_licensing_gate()

            self.assertFalse(non_mit_passed)
            self.assertIn("valid MIT LICENSE text", non_mit_evidence)
            self.assertIn("MIT metadata (found License=Proprietary)", non_mit_evidence)

    def test_installed_wheel_verify_acceptance_passes_from_empty_directory(self):
        """Release regression test: install wheel into fresh venv, cd to empty dir, expect exit 0 and 5/5."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dist_dir = tmp_path / "dist"
            venv_dir = tmp_path / "venv"
            empty_dir = tmp_path / "empty_cwd"
            empty_dir.mkdir(parents=True, exist_ok=True)

            wheel_name = backend.build_wheel(str(dist_dir))
            wheel_path = dist_dir / wheel_name
            self.assertTrue(wheel_path.is_file(), f"Wheel not created at {wheel_path}")

            sdist_name = backend.build_sdist(str(dist_dir))
            sdist_path = dist_dir / sdist_name
            self.assertTrue(sdist_path.is_file(), f"Sdist not created at {sdist_path}")
            with tarfile.open(sdist_path, "r:gz") as tf:
                pkg_info_member = tf.extractfile(f"{backend.DIST_NAME}/PKG-INFO")
                self.assertIsNotNone(pkg_info_member)
                assert pkg_info_member is not None
                pkg_info_text = pkg_info_member.read().decode("utf-8")
            self.assertIn("License: MIT", pkg_info_text)
            self.assertIn("Classifier: License :: OSI Approved :: MIT License", pkg_info_text)
            self.assertNotIn("MIME-Version:", pkg_info_text)

            # Create isolated virtualenv and install only the built wheel
            subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )

            scripts_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
            venv_python = scripts_dir / ("python.exe" if os.name == "nt" else "python")
            cli_bin = scripts_dir / ("rollback-control.exe" if os.name == "nt" else "rollback-control")

            install_proc = subprocess.run(
                [str(venv_python), "-m", "pip", "install", "--no-index", "--no-deps", str(wheel_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(
                install_proc.returncode,
                0,
                f"Wheel install failed:\nSTDOUT:\n{install_proc.stdout}\nSTDERR:\n{install_proc.stderr}",
            )
            self.assertTrue(cli_bin.is_file(), f"Console script not installed at {cli_bin}")
            self.assertGreater(cli_bin.stat().st_size, 0, f"Console script is empty at {cli_bin}")

            def _run_installed_cli(cli_args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
                # On Windows, Smart App Control / Application Control (WinError 4551) blocks unsigned
                # pip-generated .exe shims executed from %TEMP% and triggers repeated OS security popups.
                # Having verified `rollback-control.exe` was generated above (and Check 5 below verifies
                # loading the `rollback-control = rollback_control.cli:main` console_scripts entry point),
                # invoke the isolated venv interpreter with `-m rollback_control` on Windows.
                cmd = (
                    [str(venv_python), "-m", "rollback_control", *cli_args]
                    if os.name == "nt"
                    else [str(cli_bin), *cli_args]
                )
                return subprocess.run(
                    cmd,
                    cwd=str(cwd),
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                )

            # Execute installed rollback-control from a completely empty directory
            verify_proc = _run_installed_cli(["verify", "--suite", "acceptance"], empty_dir)
            self.assertEqual(
                verify_proc.returncode,
                0,
                f"Expected exit 0 from empty dir, got {verify_proc.returncode}:\n"
                f"STDOUT:\n{verify_proc.stdout}\nSTDERR:\n{verify_proc.stderr}",
            )

            report_path = empty_dir / "output" / "acceptance_verification.json"
            self.assertTrue(report_path.is_file(), f"Acceptance report missing at {report_path}")
            report = json.loads(report_path.read_text(encoding="utf-8"))

            self.assertEqual(report["overall_status"], "PASSED")
            self.assertEqual(report["automated_checks_summary"]["passed"], 5)
            self.assertEqual(report["automated_checks_summary"]["total"], 5)

            check5 = next(c for c in report["automated_checks"] if c["item"] == 5)
            self.assertEqual(check5["status"], "PASS")
            self.assertIn("rollback-control = rollback_control.cli:main", check5["evidence"])

            gate6 = next(g for g in report["documentary_gates"] if g["item"] == 6)
            self.assertEqual(gate6["status"], "PASS")
            self.assertIn("License=MIT", gate6["evidence"])
            self.assertIn("bundled LICENSE (MIT,", gate6["evidence"])
            self.assertIn("USPTO patent application submitted", gate6["evidence"])

            # Confirm `--suite all` also succeeds end-to-end from the empty directory
            verify_all_proc = _run_installed_cli(["verify", "--suite", "all"], empty_dir)
            self.assertEqual(
                verify_all_proc.returncode,
                0,
                f"`verify --suite all` failed from empty dir:\n"
                f"STDOUT:\n{verify_all_proc.stdout}\nSTDERR:\n{verify_all_proc.stderr}",
            )

            # Confirm consecutive default-output S01 runs from an empty dir outside git
            # preserve both runs in distinct folders and embed build-time commit provenance
            demo_dir = tmp_path / "empty_demo_cwd"
            demo_dir.mkdir(parents=True, exist_ok=True)
            defaults_cfg_dir = REPO_ROOT / "src" / "rollback_control" / "defaults" / "configs"
            cfg_usd = defaults_cfg_dir / "s01_dispute_overlap.json"
            cfg_eur = defaults_cfg_dir / "s01_with_issuer_posting.json"
            for cfg_path in (cfg_usd, cfg_eur):
                demo_proc = _run_installed_cli(
                    ["demo", "--scenario", "S01", "--mode", "mock", "--config", str(cfg_path)],
                    demo_dir,
                )
                self.assertEqual(
                    demo_proc.returncode,
                    0,
                    f"S01 demo failed from empty dir for {cfg_path}:\n"
                    f"STDOUT:\n{demo_proc.stdout}\nSTDERR:\n{demo_proc.stderr}",
                )

            demo_run_dirs = sorted(p for p in (demo_dir / "output").iterdir() if p.is_dir())
            self.assertEqual(len(demo_run_dirs), 2)
            expected_wheel_prov = backend._resolve_build_provenance()
            demo_traces = {}
            for rdir in demo_run_dirs:
                trace = json.loads((rdir / "dispute_overlap_trace.json").read_text(encoding="utf-8"))
                saved_cfg = json.loads((rdir / "config.json").read_text(encoding="utf-8"))
                self.assertNotIn("_provenance", saved_cfg)
                self.assertEqual(saved_cfg, trace["config"])
                if expected_wheel_prov["commit"]:
                    self.assertEqual(trace["provenance"]["commit_source"], "wheel_metadata")
                    self.assertEqual(trace["provenance"]["commit"], expected_wheel_prov["commit"])
                else:
                    self.assertEqual(trace["provenance"]["commit_source"], "unavailable")
                    self.assertIsNone(trace["provenance"]["commit"])
                demo_traces[trace["currency"]] = trace

            self.assertEqual(demo_traces["USD"]["mock_recipient_delivery_count"], 1)
            self.assertFalse(demo_traces["USD"]["completion_notification_delivered"])
            self.assertEqual(
                demo_traces["USD"]["post_posting_completion_attempt"]["blocking_obligation"],
                "PAYMENT_REFUND_OBLIGATION",
            )
            self.assertEqual(demo_traces["EUR"]["mock_recipient_delivery_count"], 2)
            self.assertTrue(demo_traces["EUR"]["completion_notification_delivered"])
            self.assertTrue(demo_traces["EUR"]["post_posting_completion_attempt"]["delivered"])

    def test_source_zip_without_git_reports_commit_unavailable(self):
        """
        Regression test for GitHub source ZIP / sdist builds lacking `.git`:
        1. Running directly from an unpacked source tree without `.git` reports
           `(None, "unavailable")` and never leaks a stale installed wheel's commit.
        2. Building & installing a wheel from a source tree without `.git` (and without
           `ROLLBACK_CONTROL_BUILD_COMMIT`) records `commit: null` / `commit_source: "unavailable"`
           and reports `(None, "unavailable")` at runtime.
        3. Setting `ROLLBACK_CONTROL_BUILD_COMMIT` on the same ZIP build records that verified
           revision and reports it as `"wheel_metadata"`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            zip_root = tmp_path / "rollback-control-source-zip"
            zip_root.mkdir(parents=True, exist_ok=True)

            # Stage a clean GitHub-style source ZIP tree (NO .git directory)
            shutil.copytree(REPO_ROOT / "src", zip_root / "src")
            for fname in ("pyproject.toml", "backend.py", "README.md", "LICENSE", "NOTICE"):
                src_file = REPO_ROOT / fname
                if src_file.is_file():
                    shutil.copy2(src_file, zip_root / fname)
            self.assertFalse((zip_root / ".git").exists())

            # 1. Source-tree execution without .git MUST return (None, "unavailable") even if
            #    an unrelated wheel with a commit is installed in the host Python environment.
            fake_config_file = str(zip_root / "src" / "rollback_control" / "scenarios" / "config.py")
            stale_dist = _FakeDistribution(
                files={"build_provenance.json": json.dumps({"commit": "deadbeef0000"})}
            )
            with (
                mock.patch.object(scenario_config, "__file__", fake_config_file),
                mock.patch.object(importlib.metadata, "distribution", return_value=stale_dist),
            ):
                sha, src = scenario_config.resolve_build_commit()
            self.assertIsNone(sha)
            self.assertEqual(src, "unavailable")

            # 2. Wheel built from the ZIP (no .git, no ROLLBACK_CONTROL_BUILD_COMMIT)
            dist_no_commit = tmp_path / "dist_zip_no_commit"
            clean_env = {k: v for k, v in os.environ.items() if k != "ROLLBACK_CONTROL_BUILD_COMMIT"}
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(backend, "ROOT_DIR", str(zip_root)),
                mock.patch.object(backend, "SRC_DIR", str(zip_root / "src")),
            ):
                whl_name = backend.build_wheel(str(dist_no_commit))
            whl_path = dist_no_commit / whl_name
            self.assertTrue(whl_path.is_file())
            # No .git, PKG-INFO, archival tag or build env: the version is the explicit unknown marker.
            self.assertEqual(whl_name, f"rollback_control-{backend._scm_version.UNKNOWN_VERSION}-py3-none-any.whl")
            zip_dist_info = whl_name.removesuffix("-py3-none-any.whl") + ".dist-info"

            with zipfile.ZipFile(whl_path, "r") as zf:
                prov_raw = zf.read(f"{zip_dist_info}/build_provenance.json").decode("utf-8")
            prov_obj = json.loads(prov_raw)
            self.assertIsNone(prov_obj["commit"])
            self.assertEqual(prov_obj["commit_source"], "unavailable")

            # Runtime resolve_build_commit() inside an installed ZIP wheel returns (None, "unavailable")
            fake_site_config = str(tmp_path / "site-packages" / "rollback_control" / "scenarios" / "config.py")
            zip_wheel_dist = _FakeDistribution(files={"build_provenance.json": prov_raw})
            with (
                mock.patch.object(scenario_config, "__file__", fake_site_config),
                mock.patch.object(importlib.metadata, "distribution", return_value=zip_wheel_dist),
            ):
                whl_sha, whl_src = scenario_config.resolve_build_commit()
            self.assertIsNone(whl_sha)
            self.assertEqual(whl_src, "unavailable")

            # Install the ZIP-built wheel into an isolated venv and run S01 demo from an empty dir
            venv_dir = tmp_path / "zip_venv"
            empty_dir = tmp_path / "zip_empty_cwd"
            empty_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
            scripts_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
            venv_python = scripts_dir / ("python.exe" if os.name == "nt" else "python")
            install_proc = subprocess.run(
                [str(venv_python), "-m", "pip", "install", "--no-index", "--no-deps", str(whl_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(install_proc.returncode, 0, f"Install failed:\n{install_proc.stderr}")

            cfg_usd = REPO_ROOT / "src" / "rollback_control" / "defaults" / "configs" / "s01_dispute_overlap.json"
            demo_proc = subprocess.run(
                [str(venv_python), "-m", "rollback_control", "demo", "--scenario", "S01", "--mode", "mock", "--config", str(cfg_usd)],
                cwd=str(empty_dir),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            self.assertEqual(demo_proc.returncode, 0, f"ZIP wheel demo failed:\n{demo_proc.stderr}")
            run_dirs = sorted(p for p in (empty_dir / "output").iterdir() if p.is_dir())
            self.assertEqual(len(run_dirs), 1)
            trace = json.loads((run_dirs[0] / "dispute_overlap_trace.json").read_text(encoding="utf-8"))
            self.assertIsNone(trace["provenance"]["commit"])
            self.assertEqual(trace["provenance"]["commit_source"], "unavailable")

            # 3. Wheel built from the same ZIP WITH explicit ROLLBACK_CONTROL_BUILD_COMMIT records it
            dist_with_env = tmp_path / "dist_zip_with_env"
            env_with_sha = {**clean_env, "ROLLBACK_CONTROL_BUILD_COMMIT": "abc1234567890def"}
            with (
                mock.patch.dict(os.environ, env_with_sha, clear=True),
                mock.patch.object(backend, "ROOT_DIR", str(zip_root)),
                mock.patch.object(backend, "SRC_DIR", str(zip_root / "src")),
            ):
                whl_env_name = backend.build_wheel(str(dist_with_env))
            with zipfile.ZipFile(dist_with_env / whl_env_name, "r") as zf:
                prov_env_raw = zf.read(f"{zip_dist_info}/build_provenance.json").decode("utf-8")
            prov_env = json.loads(prov_env_raw)
            self.assertEqual(prov_env["commit"], "abc1234567890def")
            self.assertEqual(prov_env["commit_source"], "env")

            env_wheel_dist = _FakeDistribution(files={"build_provenance.json": prov_env_raw})
            with (
                mock.patch.object(scenario_config, "__file__", fake_site_config),
                mock.patch.object(importlib.metadata, "distribution", return_value=env_wheel_dist),
            ):
                env_sha, env_src = scenario_config.resolve_build_commit()
            self.assertEqual(env_sha, "abc1234567890def")
            self.assertEqual(env_src, "wheel_metadata")

    def test_mit_license_artifacts_consistent_across_latest_codebase(self):
        """Verify all MIT license, attribution, citation, and packaging artifacts stay in sync."""
        lic_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
        notice_text = (REPO_ROOT / "NOTICE").read_text(encoding="utf-8")
        self.assertTrue(acceptance._is_valid_mit_bundle(lic_text, notice_text))
        self.assertIn("Copyright (c) 2026 Amit Datta, Nilotpal De, Rishu Ghose", lic_text)
        self.assertIn("Copyright (c) 2026 Amit Datta, Nilotpal De, Rishu Ghose", notice_text)
        for dep_name in ("psycopg", "cryptography", "PyMySQL", "DBUtils"):
            self.assertIn(dep_name, notice_text)

        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = pyproject["project"]
        self.assertIn("version", project["dynamic"])  # version comes from the Git release tag
        self.assertEqual(project["license"], {"text": "MIT"})
        self.assertIn("License :: OSI Approved :: MIT License", pyproject["tool"]["rollback_control"]["classifiers"])
        self.assertIn("License :: OSI Approved :: MIT License", backend._load_classifiers(backend.VERSION))
        self.assertEqual(project["dependencies"], [])

        citation_text = (REPO_ROOT / "CITATION.cff").read_text(encoding="utf-8")
        self.assertIn("license: MIT", citation_text)
        self.assertNotIn("\nversion:", citation_text)  # cite the release used; no hand-maintained version
        self.assertTrue(acceptance._citation_declares_mit_if_present(REPO_ROOT))

        for rel_path in ("CONTRIBUTING.md", "README.md", "docs/USER_MANUAL.md", "packaging/entry.py"):
            content = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            self.assertIn("MIT License", content, f"{rel_path} must reference MIT License")

    def test_backend_metadata_license_bundling_and_sdist_hygiene(self):
        """Verify wheel, editable wheel, and sdist bundle MIT artifacts, emit extras, and fail closed."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dist_dir = tmp_path / "dist"
            expected_lic = (REPO_ROOT / "LICENSE").read_bytes()
            expected_notice = (REPO_ROOT / "NOTICE").read_bytes()

            whl_path = dist_dir / backend.build_wheel(str(dist_dir))
            with zipfile.ZipFile(whl_path, "r") as zf:
                self.assertEqual(zf.read(f"{backend.DIST_NAME}.dist-info/licenses/LICENSE"), expected_lic)
                self.assertEqual(zf.read(f"{backend.DIST_NAME}.dist-info/licenses/NOTICE"), expected_notice)
                meta_text = zf.read(f"{backend.DIST_NAME}.dist-info/METADATA").decode("utf-8")

            self.assertIn("License: MIT", meta_text)
            self.assertIn("Classifier: License :: OSI Approved :: MIT License", meta_text)
            for extra in ("postgres", "mysql", "db", "dev", "sim"):
                self.assertIn(f"Provides-Extra: {extra}", meta_text)
            req_lines = [line for line in meta_text.splitlines() if line.startswith("Requires-Dist:")]
            self.assertTrue(req_lines, "Expected optional Requires-Dist headers for extras")
            for req_line in req_lines:
                self.assertIn('extra == "', req_line, f"Core runtime must stay zero-dependency: {req_line}")
            self.assertIn('Requires-Dist: psycopg[binary,pool]>=3.2.0; extra == "postgres"', meta_text)

            editable_dir = tmp_path / "editable"
            editable_whl = editable_dir / backend.build_editable(str(editable_dir))
            with zipfile.ZipFile(editable_whl, "r") as zf:
                self.assertEqual(zf.read(f"{backend.DIST_NAME}.dist-info/licenses/LICENSE"), expected_lic)
                self.assertEqual(zf.read(f"{backend.DIST_NAME}.dist-info/licenses/NOTICE"), expected_notice)

            sdist_path = dist_dir / backend.build_sdist(str(dist_dir))
            with tarfile.open(sdist_path, "r:gz") as tf:
                names = tf.getnames()
                for required_doc in ("LICENSE", "NOTICE", "CITATION.cff", "CONTRIBUTING.md", "SECURITY.md"):
                    self.assertIn(f"{backend.DIST_NAME}/{required_doc}", names)
                self.assertFalse(
                    any("__pycache__" in n or n.endswith((".pyc", ".pyo")) for n in names),
                    "sdist must exclude __pycache__ and bytecode files",
                )
                pkg_info_member = tf.extractfile(f"{backend.DIST_NAME}/PKG-INFO")
                self.assertIsNotNone(pkg_info_member)
                assert pkg_info_member is not None
                pkg_info_text = pkg_info_member.read().decode("utf-8")
            self.assertIn('Requires-Dist: pymysql>=1.1.0; extra == "mysql"', pkg_info_text)

            # Fail closed when LICENSE or NOTICE is missing from build root
            incomplete_root = tmp_path / "missing_license_root"
            (incomplete_root / "src" / "rollback_control").mkdir(parents=True, exist_ok=True)
            (incomplete_root / "src" / "rollback_control" / "__init__.py").write_text("", encoding="utf-8")
            with (
                mock.patch.object(backend, "ROOT_DIR", str(incomplete_root)),
                mock.patch.object(backend, "SRC_DIR", str(incomplete_root / "src")),
            ):
                with self.assertRaises(FileNotFoundError):
                    backend.build_wheel(str(tmp_path / "fail_whl"))
                with self.assertRaises(FileNotFoundError):
                    backend.build_editable(str(tmp_path / "fail_edit"))
                with self.assertRaises(FileNotFoundError):
                    backend.build_sdist(str(tmp_path / "fail_sdist"))

    def test_gate6_hardening_rejects_missing_metadata_and_incomplete_mit_bundle(self):
        """Verify Gate 6 enforces explicit MIT metadata, copyright lines, PEP 639, and CITATION.cff parity."""
        valid_lic = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
        valid_notice = (REPO_ROOT / "NOTICE").read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as fake_root:
            fake_module_file = str(
                Path(fake_root) / "site-packages" / "rollback_control" / "verification" / "acceptance.py"
            )

            # 1. Missing License/License-Expression and no MIT classifier must FAIL (not silently pass)
            empty_meta_dist = _FakeDistribution(
                files={"licenses/LICENSE": valid_lic, "licenses/NOTICE": valid_notice},
                metadata={},
            )
            with (
                mock.patch.object(importlib.metadata, "distribution", return_value=empty_meta_dist),
                mock.patch.object(acceptance, "__file__", fake_module_file),
            ):
                passed, evidence = acceptance._verify_licensing_gate()
            self.assertFalse(passed)
            self.assertIn("missing License/License-Expression header", evidence)

            # 2. Missing Copyright (c) in LICENSE or NOTICE must FAIL
            no_copy_dist = _FakeDistribution(
                files={
                    "licenses/LICENSE": valid_lic.replace("Copyright (c)", "Author"),
                    "licenses/NOTICE": valid_notice.replace("Copyright (c)", "Author"),
                },
                metadata={"License": "MIT"},
            )
            with (
                mock.patch.object(importlib.metadata, "distribution", return_value=no_copy_dist),
                mock.patch.object(acceptance, "__file__", fake_module_file),
            ):
                passed, evidence = acceptance._verify_licensing_gate()
            self.assertFalse(passed)
            self.assertIn("valid MIT LICENSE text", evidence)
            self.assertIn("MIT attribution in NOTICE", evidence)

            # 3. PEP 639 License-Expression: MIT is accepted
            pep639_dist = _FakeDistribution(
                files={"licenses/LICENSE": valid_lic, "licenses/NOTICE": valid_notice},
                metadata={"License-Expression": "MIT"},
            )
            with (
                mock.patch.object(importlib.metadata, "distribution", return_value=pep639_dist),
                mock.patch.object(acceptance, "__file__", fake_module_file),
            ):
                passed, evidence = acceptance._verify_licensing_gate()
            self.assertTrue(passed, evidence)
            self.assertIn("License=MIT", evidence)

            # 4. Source checkout fallback accepts PEP 639 pyproject.toml and rejects mismatched CITATION.cff
            checkout_root = Path(fake_root) / "checkout"
            mod_file = checkout_root / "src" / "rollback_control" / "verification" / "acceptance.py"
            mod_file.parent.mkdir(parents=True, exist_ok=True)
            (checkout_root / "LICENSE").write_text(valid_lic, encoding="utf-8")
            (checkout_root / "NOTICE").write_text(valid_notice, encoding="utf-8")
            (checkout_root / "pyproject.toml").write_text(
                '[project]\nname = "rollback_control"\nlicense = "MIT"\n',
                encoding="utf-8",
            )
            (checkout_root / "CITATION.cff").write_text("license: Apache-2.0\n", encoding="utf-8")
            with (
                mock.patch.object(
                    importlib.metadata,
                    "distribution",
                    side_effect=importlib.metadata.PackageNotFoundError("rollback_control"),
                ),
                mock.patch.object(acceptance, "__file__", str(mod_file)),
            ):
                bad_cit_passed, _ = acceptance._verify_licensing_gate()
            self.assertFalse(bad_cit_passed)

            (checkout_root / "CITATION.cff").write_text("license: MIT\n", encoding="utf-8")
            with (
                mock.patch.object(
                    importlib.metadata,
                    "distribution",
                    side_effect=importlib.metadata.PackageNotFoundError("rollback_control"),
                ),
                mock.patch.object(acceptance, "__file__", str(mod_file)),
            ):
                good_cit_passed, good_cit_ev = acceptance._verify_licensing_gate()
            self.assertTrue(good_cit_passed, good_cit_ev)


if __name__ == "__main__":
    unittest.main()
