"""Tests for cross-platform USER_MANUAL.pdf rendering and Windows/macOS/Linux release archive contracts."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
RENDERER_PATH = REPO_ROOT / "packaging" / "render_manual_pdf.py"


def _load_renderer_module():
    spec = importlib.util.spec_from_file_location("render_manual_pdf", RENDERER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["render_manual_pdf"] = module
    spec.loader.exec_module(module)
    return module


def _find_bash() -> str | None:
    """Bash for running workflow scripts; on Windows only Git's, because System32 `bash` is WSL."""
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    for folder in Path(git).resolve().parents if git else ():
        if (folder / "bin" / "bash.exe").is_file():
            return str(folder / "bin" / "bash.exe")
    return None


class TestManualPdfRendererAndReleaseBundles(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.renderer = _load_renderer_module()
        cls.manual_md = (REPO_ROOT / "docs" / "USER_MANUAL.md").read_text(encoding="utf-8")

    def test_styled_html_preserves_diagrams_tables_math_currency_and_anchors(self) -> None:
        html_out = self.renderer.build_styled_html(
            self.manual_md,
            release_label="v1.0",
            page_size="Letter",
            repo_root=REPO_ROOT,
        )

        # Cover page & paged media running header/footer rules
        expected_core_ver = self.renderer.load_package_metadata(REPO_ROOT)["version"]
        self.assertIn("Official Standalone User Manual", html_out)
        self.assertIn(f"v1.0 (core v{expected_core_ver})", html_out)
        self.assertIn("@bottom-right", html_out)
        self.assertIn("counter(page)", html_out)
        self.assertIn("LICENSE.txt", html_out)
        self.assertIn("NOTICE.txt", html_out)

        # All 6 Mermaid diagrams rendered to vector SVGs and all 30 tables preserved
        self.assertEqual(len(re.findall(r"<svg\b", html_out)), 6)
        self.assertEqual(len(re.findall(r"<table\b", html_out)), 30)
        self.assertNotIn("```mermaid", html_out)

        # Currency values must remain intact alongside rendered LaTeX equations
        for money in ("$400", "$800", "$1,100", "-$50", "$2,225"):
            self.assertIn(money, html_out, f"Currency amount {money} was corrupted")
        self.assertNotIn("$L$", html_out)
        self.assertEqual(
            len(re.findall(r"\\(rightarrow|mathbf|epsilon|tau|xi|rho|frac|langle|rangle|ne\b)", html_out)),
            0,
            "Unrendered LaTeX commands leaked into HTML output",
        )

        # Relative repo links must be rewritten for standalone PDF consumption
        self.assertNotIn('href="../LICENSE"', html_out)
        self.assertNotIn('href="../NOTICE"', html_out)
        self.assertNotIn('href="../SECURITY.md"', html_out)

        # Every internal TOC / chapter anchor link must resolve to an existing heading id
        ids = set(re.findall(r'id="([^"]+)"', html_out))
        hrefs = re.findall(r'href="#([^"]+)"', html_out)
        self.assertGreaterEqual(len(hrefs), 11)
        missing = [target for target in hrefs if target not in ids]
        self.assertEqual(missing, [], f"Broken internal PDF anchor targets: {missing}")

    def test_validate_pdf_artifact_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # Missing file
            with self.assertRaises(RuntimeError):
                self.renderer.validate_pdf_artifact(tmp_path / "missing.pdf")

            # Too small
            small_pdf = tmp_path / "small.pdf"
            small_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
            with self.assertRaises(RuntimeError):
                self.renderer.validate_pdf_artifact(small_pdf)

            # Wrong magic header
            bad_sig = tmp_path / "bad_sig.pdf"
            bad_sig.write_bytes(b"NOTAPDF" + (b"x" * 20_000) + b"%%EOF\n")
            with self.assertRaises(RuntimeError):
                self.renderer.validate_pdf_artifact(bad_sig)

            # Missing EOF trailer
            truncated = tmp_path / "truncated.pdf"
            truncated.write_bytes(b"%PDF-1.7\n" + (b"x" * 20_000))
            with self.assertRaises(RuntimeError):
                self.renderer.validate_pdf_artifact(truncated)

            # Valid payload passes
            good = tmp_path / "good.pdf"
            good.write_bytes(b"%PDF-1.7\n" + (b"x" * 20_000) + b"\n%%EOF\n")
            self.assertGreater(self.renderer.validate_pdf_artifact(good), 20_000)

    def test_end_to_end_pdf_render_when_chromium_available(self) -> None:
        try:
            self.renderer.discover_chromium_browser()
        except FileNotFoundError:
            self.skipTest("No local Edge/Chrome/Chromium browser available in test environment")

        with tempfile.TemporaryDirectory() as tmp:
            out_pdf = Path(tmp) / "USER_MANUAL.pdf"
            result = self.renderer.render_manual_to_pdf(
                input_md=REPO_ROOT / "docs" / "USER_MANUAL.md",
                output_pdf=out_pdf,
                release_label="v1.0",
                page_size="Letter",
            )
            self.assertTrue(out_pdf.is_file())
            self.assertGreater(result["pdf_bytes"], 100_000)
            raw = out_pdf.read_bytes()
            self.assertTrue(raw.startswith(b"%PDF-"))
            self.assertIn(b"%%EOF", raw[-2048:])

    def test_render_manual_to_pdf_ignores_windows_temp_cleanup_locks_and_isolates_attempt_logs(self) -> None:
        """Regression test for Windows WinError 32 when Chromium helpers linger on browser.log."""
        from unittest import mock

        captured_tmp_kwargs: dict[str, object] = {}
        seen_log_paths: list[Path] = []
        orig_tempdir = tempfile.TemporaryDirectory

        def _spy_tempdir(*args, **kwargs):
            captured_tmp_kwargs.update(kwargs)
            return orig_tempdir(*args, **kwargs)

        def _fake_subprocess_run(cmd, *, stdout=None, **kwargs):
            if stdout is not None and hasattr(stdout, "name"):
                seen_log_paths.append(Path(stdout.name))
            # First attempt fails; second attempt succeeds and writes a valid PDF
            if len(seen_log_paths) == 1:
                return mock.Mock(returncode=1)
            for arg in cmd:
                if isinstance(arg, str) and arg.startswith("--print-to-pdf="):
                    pdf_target = Path(arg.split("=", 1)[1])
                    pdf_target.write_bytes(b"%PDF-1.7\n" + (b"x" * 20_000) + b"\n%%EOF\n")
            return mock.Mock(returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            out_pdf = Path(tmp) / "USER_MANUAL.pdf"
            with (
                mock.patch.object(self.renderer, "discover_chromium_browsers", return_value=[Path("/fake/chrome")]),
                mock.patch.object(self.renderer.tempfile, "TemporaryDirectory", side_effect=_spy_tempdir),
                mock.patch.object(self.renderer.subprocess, "run", side_effect=_fake_subprocess_run),
            ):
                result = self.renderer.render_manual_to_pdf(
                    input_md=REPO_ROOT / "docs" / "USER_MANUAL.md",
                    output_pdf=out_pdf,
                    release_label="v1.0",
                )

            self.assertTrue(captured_tmp_kwargs.get("ignore_cleanup_errors"))
            self.assertEqual(len(seen_log_paths), 2)
            self.assertNotEqual(seen_log_paths[0], seen_log_paths[1])
            self.assertGreater(result["pdf_bytes"], 20_000)

    def test_windows_macos_scripts_and_ci_stage_txt_pdf_and_preserve_repo_root_licenses(self) -> None:
        # Repo-root LICENSE and NOTICE must remain extensionless for PyPA & Gate 6 parity
        self.assertTrue((REPO_ROOT / "LICENSE").is_file())
        self.assertTrue((REPO_ROOT / "NOTICE").is_file())

        win_script = (REPO_ROOT / "packaging" / "build_windows_exe.ps1").read_text(encoding="utf-8")
        for expected in (
            '"--onedir"',
            "_internal",
            "ExtractToDirectory($ZipPath, $SmokeDir)",
            "${legalName}.txt",
            "render_manual_pdf.py",
            "USER_MANUAL.pdf",
            '"LICENSE.txt"',
            '"NOTICE.txt"',
            "%PDF-",
        ):
            self.assertIn(expected, win_script, f"build_windows_exe.ps1 missing {expected!r}")
        self.assertNotIn('"--onefile"', win_script, "build_windows_exe.ps1 should use --onedir instead of --onefile")

        mac_script = (REPO_ROOT / "packaging" / "build_macos_dmg.sh").read_text(encoding="utf-8")
        for expected in (
            "LICENSE.txt",
            "NOTICE.txt",
            "render_manual_pdf.py",
            "USER_MANUAL.pdf",
            "xattr -c",
            'lipo -info "$COMPILED_CLI"',
            "ditto -c -k --norsrc --noextattr",
            'n.startswith("__MACOSX/")',
            'codesign --verify --deep --strict "$ZIP_APP"',
            'shasum -a 256 "$DMG_NAME" "$ZIP_NAME"',
            'PACKAGE_DOCS_TEXT="USER_MANUAL.pdf, LICENSE.txt, and NOTICE.txt"',
            "See ${PACKAGE_DOCS_TEXT} in this package",
            "%PDF-",
        ):
            self.assertIn(expected, mac_script, f"build_macos_dmg.sh missing {expected!r}")
        self.assertNotIn("--sequesterRsrc", mac_script)

        workflow = (REPO_ROOT / ".github" / "workflows" / "build-binaries.yml").read_text(encoding="utf-8")
        macos_action = (REPO_ROOT / ".github" / "actions" / "build-macos-release" / "action.yml").read_text(
            encoding="utf-8"
        )
        combined_release = workflow + "\n" + macos_action
        self.assertGreaterEqual(combined_release.count("dist/*.zip"), 3, "Windows + macOS arm64/x86_64 must upload dist/*.zip")
        self.assertGreaterEqual(macos_action.count("dist/*.dmg"), 2, "macOS arm64 + x86_64 must upload dist/*.dmg")
        self.assertIn("prepare-release:", workflow)
        self.assertIn("packaging/release_version.py compute-next", workflow)
        self.assertIn("git tag -a", workflow)
        # Tag creation is atomic in publish-release (never in prepare-release, avoiding orphan tags on failed builds).
        prepare_section = workflow[workflow.index("  prepare-release:") : workflow.index("  build-python-dist:")]
        publish_section = workflow[workflow.index("  publish-release:") :]
        self.assertNotIn("git tag -a", prepare_section)
        self.assertNotIn("contents: write", prepare_section)
        self.assertIn("git tag -a", publish_section)
        self.assertIn("git ls-remote --exit-code --tags origin", publish_section)
        self.assertIn("build-python-dist:", workflow)
        self.assertIn("dist/*.whl", workflow)
        self.assertIn("dist/*.tar.gz", workflow)
        self.assertIn("ROLLBACK_CONTROL_BUILD_VERSION:", combined_release)
        # Single macOS Apple Silicon VM per profile builds arm64 (fail-closed) + Intel x86_64
        # (Rosetta 2, optional) on an explicit image: macos-26, or macos-15 on every second attempt,
        # so a re-run never waits for the same pool again. Acquisition aborts are recovered
        # out-of-band by macos-runner-recovery.yml (in-workflow needs: fallbacks get skipped when
        # GitHub emits a workflow-level Internal server error on acquisition timeout).
        self.assertIn("github.event_name != 'workflow_dispatch' || inputs.include_macos_intel == true", workflow)
        self.assertNotIn("runs-on: macos-15-intel", workflow)
        self.assertIn("build-macos:", workflow)
        self.assertNotIn("build-macos-fallback:", workflow)
        self.assertIn(
            "runs-on: ${{ (inputs.macos_runner || 'auto') != 'auto' && inputs.macos_runner || "
            "(contains(fromJSON('[\"2\",\"4\",\"6\",\"8\"]'), github.run_attempt) && 'macos-15' || 'macos-26') }}",
            workflow,
        )
        self.assertNotIn("- macos-latest", workflow)  # moves to a new macOS without notice (Rosetta 2, minimum version)
        self.assertIn('architecture: "x64"', macos_action)
        self.assertIn("arch -x86_64 bash packaging/build_macos_dmg.sh", macos_action)
        self.assertIn("--target-arch x86_64", macos_action)
        self.assertIn("rm -rf build dist", macos_action)
        self.assertIn("overwrite: true", macos_action)
        self.assertIn("continue-on-error: true", macos_action)
        self.assertIn("timeout-minutes: 35", workflow)
        self.assertIn("publish-release:", workflow)
        self.assertIn(
            "needs: [prepare-release, build-python-dist, build-windows, build-macos, build-linux]",
            workflow,
        )
        self.assertIn("needs.build-macos.result == 'success'", workflow)
        self.assertNotIn("needs.build-macos-x86_64.result == 'success'", workflow)
        self.assertIn("actions/checkout@v7", workflow)
        self.assertIn("actions/setup-python@v7", combined_release)
        self.assertIn("actions/upload-artifact@v7", combined_release)
        self.assertIn("actions/download-artifact@v8", workflow)
        self.assertIn("sha256sum -c SHA256SUMS.txt", workflow)
        self.assertIn("GH_REPO: ${{ github.repository }}", workflow)
        self.assertIn("gh release create", workflow)
        # Versioned releases are immutable: assets are never re-uploaded or replaced (that would reset
        # download counts), there is no rolling `latest` tag, and manual runs publish only from main.
        self.assertNotIn("gh release upload", workflow)
        self.assertNotIn("--clobber", workflow)
        self.assertNotIn("is_rolling", workflow)
        self.assertIn("Guard - never rebuild or replace assets of an existing versioned release", workflow)
        self.assertIn('gh release view "${RELEASE_TAG}"', workflow)
        self.assertIn("Refusing to modify ${RELEASE_TAG}", workflow)
        self.assertIn('if [ "${INPUT_PUBLISH}" = "true" ] && [ "${FULL_REF}" != "refs/heads/main" ]; then', workflow)

        # CI splits fast Linux + Windows verification (ci.yml, every PR & main) from explicit macos-15-intel
        # verification (ci-macos.yml, avoiding GitHub's congested macOS arm64 pool while build-binaries.yml
        # verifies native arm64 on every release; pre-merge on OS/packaging/workflow/CLI/storage PRs and
        # chained after Build & Publish on main so main never requests two concurrent macOS VMs at once),
        # paired with out-of-band ubuntu-latest recovery (macos-runner-recovery.yml) for runner-acquisition drops.
        ci_workflow = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_macos_workflow = (REPO_ROOT / ".github" / "workflows" / "ci-macos.yml").read_text(encoding="utf-8")
        ci_macos_action = (REPO_ROOT / ".github" / "actions" / "ci-verify-macos" / "action.yml").read_text(
            encoding="utf-8"
        )
        recovery_workflow = (
            REPO_ROOT / ".github" / "workflows" / "macos-runner-recovery.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("os: [ubuntu-latest, windows-latest]", ci_workflow)
        self.assertNotIn("verify-macos:", ci_workflow)
        self.assertIn("workflow_dispatch:", ci_macos_workflow)
        self.assertIn("macos_runner:", ci_macos_workflow)
        self.assertIn("workflow_run:", ci_macos_workflow)
        self.assertIn('"Build & Publish Standalone Binaries & Release Packages"', ci_macos_workflow)
        self.assertIn("github.event.workflow_run.head_sha", ci_macos_workflow)
        self.assertIn("paths:", ci_macos_workflow)
        for mac_path in (
            '"packaging/**"',
            '".github/workflows/**"',
            '"src/rollback_control/runtime_config.py"',
            '"src/rollback_control/cli.py"',
            '"src/rollback_control/storage/**"',
        ):
            self.assertIn(mac_path, ci_macos_workflow)
        self.assertIn("verify-macos:", ci_macos_workflow)
        self.assertNotIn("verify-macos-fallback:", ci_macos_workflow)
        self.assertIn("runs-on: ${{ inputs.macos_runner || 'macos-15-intel' }}", ci_macos_workflow)
        self.assertIn('python-version: "3.12"', ci_macos_workflow)
        self.assertIn('python-version: "3.13"', ci_macos_workflow)
        self.assertIn("packaging/check_runtime_defaults.py", ci_macos_action)
        self.assertIn("rollback_control verify --suite acceptance", ci_macos_action)

        # Out-of-band recovery workflow contracts: least privilege, no untrusted checkout,
        # strict max-1-retry loop guard, fail-closed on real failures, annotation verification,
        # and workflow-aware pool failover (ci-macos.yml: intel <-> arm64; build-binaries.yml: same run, next attempt).
        recovery_code = "\n".join(
            line for line in recovery_workflow.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertIn("runs-on: ubuntu-latest", recovery_code)
        self.assertIn("actions: write", recovery_code)
        self.assertIn("checks: read", recovery_code)
        self.assertNotIn("contents: write", recovery_code)
        self.assertNotIn("actions/checkout", recovery_code)
        self.assertIn('"CI — macOS (Tests, Lint, Typecheck & Config Validation)"', recovery_workflow)
        self.assertIn('"Build & Publish Standalone Binaries & Release Packages"', recovery_workflow)
        self.assertIn("github.event.workflow_run.run_attempt == 1", recovery_workflow)
        self.assertIn("github.event.workflow_run.event != 'workflow_dispatch'", recovery_workflow)
        self.assertIn("REAL_FAILURES=", recovery_workflow)
        self.assertIn("not acquired|internal server error", recovery_workflow)
        self.assertIn('if [ "${WORKFLOW_FILE}" = "build-binaries.yml" ]; then', recovery_workflow)
        self.assertIn('ALT_POOL="macos-15-intel"', recovery_workflow)
        self.assertIn('gh workflow run "${WORKFLOW_FILE}" --ref main -f "macos_runner=${ALT_POOL}"', recovery_workflow)
        self.assertIn('gh run rerun "${RUN_ID}"', recovery_workflow)
        # Outdated pull request runs are cancelled; runs on main each have their own group and never are.
        self.assertIn(
            "group: ci-macos-${{ github.event_name == 'pull_request' && github.ref || github.run_id }}",
            ci_macos_workflow,
        )

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("windows-x64-enterprise.zip", readme)
        self.assertIn("macos-arm64-enterprise.dmg", readme)
        self.assertIn("macos-x86_64-enterprise.dmg", readme)
        self.assertIn("https://github.com/rollback-control/rollback-control/releases/latest", readme)
        self.assertIn("releases/latest/download/SHA256SUMS.txt", readme)

    def test_render_manual_to_pdf_uses_arch_arm64_under_rosetta_2(self) -> None:
        """Regression test: macOS Intel x86_64 CI runs under Rosetta 2 on arm64; headless Chrome/Edge must run natively."""
        seen_cmds: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            for arg in cmd:
                if isinstance(arg, str) and arg.startswith("--print-to-pdf="):
                    Path(arg.split("=", 1)[1]).write_bytes(b"%PDF-1.7\n" + (b"x" * 20_000) + b"\n%%EOF\n")
            return mock.Mock(returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            out_pdf = Path(tmp) / "USER_MANUAL.pdf"
            with (
                mock.patch.object(self.renderer, "discover_chromium_browsers", return_value=[Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]),
                mock.patch.object(self.renderer, "_is_rosetta_translated", return_value=True),
                mock.patch.object(self.renderer.shutil, "which", return_value="/usr/bin/arch"),
                mock.patch.object(self.renderer.subprocess, "run", side_effect=_fake_run),
            ):
                result = self.renderer.render_manual_to_pdf(
                    input_md=REPO_ROOT / "docs" / "USER_MANUAL.md",
                    output_pdf=out_pdf,
                    release_label="v1.0",
                )
            self.assertGreater(result["pdf_bytes"], 20_000)
            browser_cmds = [c for c in seen_cmds if any(a.startswith("--print-to-pdf=") for a in c)]
            self.assertEqual(len(browser_cmds), 1)
            self.assertEqual(browser_cmds[0][:2], ["arch", "-arm64"])

    def test_every_automatic_release_builds_unified_enterprise_edition_and_ships_driver_licenses(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "build-binaries.yml").read_text(encoding="utf-8")
        macos_action = (REPO_ROOT / ".github" / "actions" / "build-macos-release" / "action.yml").read_text(
            encoding="utf-8"
        )
        # Main pushes / v* tags (and the manual default) build the unified standalone edition (SQLite + PostgreSQL + MySQL).
        self.assertIn("INPUT_PROFILE: ${{ inputs.profile || 'enterprise' }}", workflow)
        self.assertIn("""*) echo 'profiles=["enterprise"]' >> "${GITHUB_OUTPUT}" ;;""", workflow)
        self.assertIn('default: "enterprise"', workflow)
        self.assertEqual(workflow.count("profile: ${{ fromJSON(needs.prepare-release.outputs.profiles) }}"), 3)
        self.assertIn("BUILD_PROFILE: ${{ matrix.profile }}", workflow)
        self.assertIn("BUILD_PROFILE: ${{ inputs.profile }}", macos_action)
        self.assertNotIn("inputs.profile || 'offline'", workflow)
        self.assertIn("name: rollback-control-windows-x64-${{ matrix.profile }}", workflow)
        self.assertIn("name: rollback-control-macos-arm64-${{ inputs.profile }}", macos_action)
        self.assertIn("name: rollback-control-macos-x86_64-${{ inputs.profile }}", macos_action)
        # Publishing fails closed unless every edition exists on the primary platforms.
        self.assertIn('compgen -G "release-assets/*-windows-x64-${profile}.zip"', workflow)
        self.assertIn('compgen -G "release-assets/*-macos-arm64-${profile}.dmg"', workflow)
        # Neither edition publishes a bare .exe: Windows releases ship ZIP bundles only (with _internal/ + legal docs).
        self.assertNotIn("dist/*.exe", workflow)
        self.assertNotIn('-name "*.exe"', workflow)
        self.assertIn("Smart App Control", workflow)

        for script_name, smoke_pattern in (
            ("build_windows_exe.ps1", "^\\[PASS\\] Database Drivers: PostgreSQL ready .* \\| MySQL ready "),
            ("build_macos_dmg.sh", "^\\[PASS\\] Database Drivers: PostgreSQL ready .* \\| MySQL ready "),
            ("build_linux.sh", "^\\[PASS\\] Database Drivers: PostgreSQL ready .* \\| MySQL ready "),
        ):
            script = (REPO_ROOT / "packaging" / script_name).read_text(encoding="utf-8")
            self.assertIn("third_party_licenses.py", script, script_name)
            self.assertIn("THIRD_PARTY_LICENSES.txt", script, script_name)
            self.assertIn(smoke_pattern, script, f"{script_name}: enterprise smoke test must require loadable drivers")
            # Third-party [db] drivers must be installed as prebuilt wheels without --no-build-isolation
            # (prevents cryptography sdist/maturin failures on macOS x86_64).
            self.assertIn("--only-binary=:all:", script, script_name)
            self.assertNotIn('--no-build-isolation "${REPO_ROOT}[db]"', script, script_name)
            self.assertNotIn('"--no-build-isolation", $InstallTarget', script, script_name)

        licenses_dir = REPO_ROOT / "packaging" / "licenses"
        self.assertIn("GNU GENERAL PUBLIC LICENSE", (licenses_dir / "GPL-3.0.txt").read_text(encoding="utf-8"))
        self.assertIn("PostgreSQL", (licenses_dir / "PostgreSQL-libpq-COPYRIGHT.txt").read_text(encoding="utf-8"))

    def test_linux_release_is_published_and_connects_to_real_databases_without_installed_drivers(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "build-binaries.yml").read_text(encoding="utf-8")
        linux_job = workflow[workflow.index("  build-linux:") : workflow.index("  publish-release:")]
        publish_job = workflow[workflow.index("  publish-release:") :]

        # A release without the Linux package must never be published.
        self.assertIn("needs.build-linux.result == 'success'", publish_job)
        self.assertIn('compgen -G "release-assets/*-linux-x86_64-${profile}.tar.gz"', publish_job)
        # The Linux archive is a .tar.gz too, so the sdist check must name the sdist explicitly.
        self.assertIn('compgen -G "release-assets/rollback_control-*.tar.gz"', publish_job)
        self.assertNotIn('compgen -G "release-assets/*.tar.gz"', publish_job)
        self.assertIn("-linux-x86_64-${profile}.tar.gz", publish_job[publish_job.index("edition_section()") :])

        # The packaged app itself talks to the oldest supported servers, on distributions without Python or drivers.
        self.assertIn("bash packaging/build_linux.sh", linux_job)
        self.assertIn("image: postgres:15", linux_job)
        self.assertIn("image: mysql:8.0", linux_job)
        self.assertIn("smoke_test_databases.sh", linux_job)
        for image in ("almalinux:9", "debian:12-slim", "ubuntu:22.04"):
            self.assertIn(image, linux_job)

        script = (REPO_ROOT / "packaging" / "build_linux.sh").read_text(encoding="utf-8")
        for expected in ("--onedir", "LICENSE.txt", "NOTICE.txt", "USER_MANUAL.pdf", "INSTALL_LINUX.txt", "sha256sum"):
            self.assertIn(expected, script)
        for module in ("psycopg", "psycopg_binary", "psycopg_pool", "pymysql", "dbutils", "cryptography"):
            self.assertIn(f"--collect-all {module}\n", script)

        smoke = (REPO_ROOT / "packaging" / "smoke_test_databases.sh").read_text(encoding="utf-8")
        for expected in ("POSTGRES_DSN", "MYSQL_DSN", "S01", "S02", "S14", "S24", "S05", "run_traces/"):
            self.assertIn(expected, smoke)
        for name in ("build_linux.sh", "smoke_test_databases.sh"):
            self.assertNotIn(b"\r", (REPO_ROOT / "packaging" / name).read_bytes(), name)

    def test_publish_step_accepts_only_a_complete_release_of_the_same_commit(self) -> None:
        """Runs the real publish script with fake gh/git/jq: a re-run after a recovered release must pass."""
        bash = _find_bash()
        if bash is None:
            self.skipTest("bash is not available")
        workflow = (REPO_ROOT / ".github" / "workflows" / "build-binaries.yml").read_text(encoding="utf-8")
        step = workflow[workflow.index("      - name: Create annotated tag & immutable versioned GitHub Release") :]
        step = step[step.index("        run: |\n") + len("        run: |\n") : step.index("  verify-macos-after-recovery:")]
        script = textwrap.dedent(step)
        fakes = textwrap.dedent(
            """\
            gh() {
              echo "gh $*" >> calls.log
              case "$*" in
                "release view v9.9.9") [ "$FAKE_EXISTS" = "yes" ] ;;
                *isDraft*) echo "$FAKE_DRAFT" ;;
                *"--json assets"*) printf '%s\\n' $FAKE_ASSETS ;;
              esac
            }
            git() {
              echo "git $*" >> calls.log
              case "$*" in
                "ls-remote --exit-code"*) return 2 ;;
                "ls-remote origin refs/tags/v9.9.9 refs/tags/v9.9.9^{}")
                  [ -n "$FAKE_SHA" ] || return 128
                  printf 'tagobject\\trefs/tags/v9.9.9\\n%s\\trefs/tags/v9.9.9^{}\\n' "$FAKE_SHA" ;;
              esac
            }
            jq() { echo enterprise; }
            """
        )
        complete = "app.zip app.tar.gz SHA256SUMS.txt"
        published = {"FAKE_EXISTS": "yes", "FAKE_SHA": "abc", "FAKE_DRAFT": "false", "FAKE_ASSETS": complete}
        cases: tuple[tuple[str, dict[str, str], int, bool], ...] = (
            ("same commit, complete", {}, 0, False),
            ("extra published package", {"FAKE_ASSETS": complete + " intel.dmg"}, 0, False),
            ("other commit", {"FAKE_SHA": "def"}, 1, False),
            ("commit lookup failed", {"FAKE_SHA": ""}, 1, False),
            ("package missing", {"FAKE_ASSETS": "app.zip SHA256SUMS.txt"}, 1, False),
            ("no packages", {"FAKE_ASSETS": ""}, 1, False),
            ("draft", {"FAKE_DRAFT": "true"}, 1, False),
            ("new release", {"FAKE_EXISTS": "no"}, 0, True),
        )
        for name, changes, expected_exit, creates in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                assets = Path(tmp) / "release-assets"
                assets.mkdir()
                for asset in complete.split():
                    (assets / asset).write_bytes(b"x")
                (Path(tmp) / "step.sh").write_bytes((fakes + script).encode("utf-8"))
                env = {
                    **os.environ,
                    **published,
                    **changes,
                    "GITHUB_SHA": "abc",
                    "GITHUB_REPOSITORY": "o/r",
                    "GITHUB_STEP_SUMMARY": "summary.md",
                    "GH_REPO": "o/r",
                    "BUILD_PROFILES": '["enterprise"]',
                    "BASE_TAG": "v9.9.9",
                    "RELEASE_TAG": "v9.9.9",
                    "RELEASE_VERSION": "9.9.9",
                    "IS_PRERELEASE": "false",
                }
                result = subprocess.run(
                    [bash, "step.sh"], cwd=tmp, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60
                )
                calls = (Path(tmp) / "calls.log").read_text(encoding="utf-8")
                self.assertEqual(result.returncode, expected_exit, result.stdout + result.stderr)
                self.assertEqual("gh release create v9.9.9" in calls, creates, calls)
                self.assertEqual("git push origin refs/tags/v9.9.9" in calls, creates, calls)
                self.assertEqual("::error" in result.stdout, expected_exit != 0, result.stdout)

    def test_recovery_retries_a_release_inside_its_own_run(self) -> None:
        """Runs the real recovery decision with a fake gh: never a second release run, never an outdated commit."""
        bash = _find_bash()
        if bash is None:
            self.skipTest("bash is not available")
        workflow = (REPO_ROOT / ".github" / "workflows" / "macos-runner-recovery.yml").read_text(encoding="utf-8")
        step = workflow[workflow.index('          WORKFLOW_FILE="$(basename') :]
        fakes = textwrap.dedent(
            """\
            set -euo pipefail
            gh() {
              echo "gh $*" >> calls.log
              if [ "$1" = "api" ]; then [ -n "$FAKE_MAIN" ] || return 1; echo "$FAKE_MAIN"; fi
            }
            """
        )
        release, ci = ".github/workflows/build-binaries.yml", ".github/workflows/ci-macos.yml"
        retry = "gh run rerun 42 --failed"
        cases: tuple[tuple[str, dict[str, str], int, str | None], ...] = (
            ("release on main", {}, 0, retry),
            ("main has moved on", {"FAKE_MAIN": "def"}, 0, None),
            ("main lookup failed", {"FAKE_MAIN": ""}, 1, None),
            ("release tag", {"HEAD_BRANCH": "v9.9.9", "FAKE_MAIN": "def"}, 0, retry),
            (
                "macOS CI on main",
                {"WORKFLOW_PATH": ci, "RUN_EVENT": "workflow_run", "FAILED_POOL": "macos-15-intel"},
                0,
                "gh workflow run ci-macos.yml --ref main -f macos_runner=macos-15",
            ),
            (
                "macOS CI on a pull request",
                {"WORKFLOW_PATH": ci, "RUN_EVENT": "pull_request", "HEAD_BRANCH": "topic", "FAILED_POOL": "macos-15-intel"},
                0,
                "gh run rerun 42",
            ),
        )
        for name, changes, expected_exit, action in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "step.sh").write_bytes((fakes + textwrap.dedent(step)).encode("utf-8"))
                env = {
                    **os.environ,
                    "FAKE_MAIN": "abc",
                    "HEAD_SHA": "abc",
                    "HEAD_BRANCH": "main",
                    "RUN_EVENT": "push",
                    "RUN_ID": "42",
                    "RUN_URL": "https://example.invalid/42",
                    "WORKFLOW_PATH": release,
                    "FAILED_POOL": "macos-26",
                    "MATCHED_JOB_ID": "7",
                    "GH_REPO": "o/r",
                    "GITHUB_STEP_SUMMARY": "summary.md",
                    **changes,
                }
                result = subprocess.run(
                    [bash, "step.sh"], cwd=tmp, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60
                )
                log = Path(tmp) / "calls.log"
                calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
                self.assertEqual(result.returncode, expected_exit, result.stdout + result.stderr)
                self.assertEqual([c for c in calls if not c.startswith("gh api")], [action] if action else [], calls)

    def test_recovered_release_starts_macos_ci(self) -> None:
        workflow = (REPO_ROOT / ".github" / "workflows" / "build-binaries.yml").read_text(encoding="utf-8")
        job = workflow[workflow.index("  verify-macos-after-recovery:") :]
        self.assertIn("needs: publish-release", job)
        # Only re-runs started by the bot: other runs already chain through `workflow_run`.
        self.assertIn("github.event_name == 'push' &&", job)
        self.assertIn("github.triggering_actor == 'github-actions[bot]' &&", job)
        self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertIn("gh workflow run ci-macos.yml --ref main", job)
        self.assertIn("actions: write", job)
        self.assertNotIn("contents: write", job)
        self.assertNotIn("actions/checkout", job)

    def test_third_party_licenses_generator_is_complete_and_fails_closed(self) -> None:
        spec = importlib.util.spec_from_file_location("third_party_licenses", REPO_ROOT / "packaging" / "third_party_licenses.py")
        assert spec is not None and spec.loader is not None
        tpl = importlib.util.module_from_spec(spec)
        sys.modules["third_party_licenses"] = tpl
        spec.loader.exec_module(tpl)

        names = [name for name, _ in tpl.BUNDLED_DISTRIBUTIONS]
        expected = ["psycopg", "psycopg-binary", "psycopg-pool", "PyMySQL", "cryptography", "DBUtils", "cffi", "typing_extensions"]
        self.assertEqual(names, expected + (["tzdata"] if sys.platform == "win32" else []))  # psycopg needs tzdata on Windows only

        fake = tpl.DistributionLicense(
            name="psycopg", purpose="PostgreSQL driver", version="9.9", license_id="LGPL-3.0-only",
            source_url="https://github.com/psycopg/psycopg", texts=(("LICENSE.txt", "GNU LESSER GENERAL PUBLIC LICENSE"),),
        )
        text = tpl.render([fake])
        self.assertIn("psycopg 9.9 - LGPL-3.0-only - PostgreSQL driver", text)
        self.assertIn("source: https://github.com/psycopg/psycopg", text)
        self.assertIn("GNU LESSER GENERAL PUBLIC LICENSE", text)
        self.assertIn("GNU GENERAL PUBLIC LICENSE", text)  # GPL v3 text appended for the LGPL
        self.assertIn("Regents of the University of California", text)  # libpq PostgreSQL License
        for native_or_runtime in (
            "Python Software Foundation", "Massachusetts Institute of Technology", "The OpenLDAP Public License",
            "Student Information Processing Board", "Carnegie Mellon University", "Version 2.1, February 1999",
        ):
            self.assertIn(native_or_runtime, text)
        self.assertIn("You may replace these libraries", text)
        self.assertNotIn("—", text)  # ASCII dashes only: renders correctly in any Windows editor

        # Fail-closed: a bundled distribution that is not installed stops the build.
        with self.assertRaises(SystemExit) as ctx:
            tpl.collect("definitely-not-an-installed-distribution-xyz", "test")
        self.assertIn("is not installed", str(ctx.exception))

        # A real installed distribution (always present: the project itself) yields its license file.
        own = tpl.collect("rollback_control", "self")
        self.assertTrue(own.texts)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "THIRD_PARTY_LICENSES.txt"
            with mock.patch.object(tpl, "BUNDLED_DISTRIBUTIONS", (("rollback_control", "self"),)):
                self.assertEqual(tpl.main(["--output", str(out), "--crlf"]), 0)
            self.assertIn(b"\r\n", out.read_bytes())


if __name__ == "__main__":
    unittest.main()
