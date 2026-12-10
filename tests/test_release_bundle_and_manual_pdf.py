"""Tests for cross-platform USER_MANUAL.pdf rendering and Windows/macOS release archive contracts."""

from __future__ import annotations

import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RENDERER_PATH = REPO_ROOT / "packaging" / "render_manual_pdf.py"


def _load_renderer_module():
    spec = importlib.util.spec_from_file_location("render_manual_pdf", RENDERER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["render_manual_pdf"] = module
    spec.loader.exec_module(module)
    return module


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
        self.assertIn("Official Standalone User Manual", html_out)
        self.assertIn("v1.0 (core v0.1.0a1)", html_out)
        self.assertIn("@bottom-right", html_out)
        self.assertIn("counter(page)", html_out)
        self.assertIn("LICENSE.txt", html_out)
        self.assertIn("NOTICE.txt", html_out)

        # All 6 Mermaid diagrams rendered to vector SVGs and all 23 tables preserved
        self.assertEqual(len(re.findall(r"<svg\b", html_out)), 6)
        self.assertEqual(len(re.findall(r"<table\b", html_out)), 23)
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

    def test_windows_macos_scripts_and_ci_stage_txt_pdf_and_preserve_repo_root_licenses(self) -> None:
        # Repo-root LICENSE and NOTICE must remain extensionless for PyPA & Gate 6 parity
        self.assertTrue((REPO_ROOT / "LICENSE").is_file())
        self.assertTrue((REPO_ROOT / "NOTICE").is_file())

        win_script = (REPO_ROOT / "packaging" / "build_windows_exe.ps1").read_text(encoding="utf-8")
        for expected in (
            "${legalName}.txt",
            "render_manual_pdf.py",
            "USER_MANUAL.pdf",
            '"LICENSE.txt"',
            '"NOTICE.txt"',
            "%PDF-",
        ):
            self.assertIn(expected, win_script, f"build_windows_exe.ps1 missing {expected!r}")

        mac_script = (REPO_ROOT / "packaging" / "build_macos_dmg.sh").read_text(encoding="utf-8")
        for expected in (
            "LICENSE.txt",
            "NOTICE.txt",
            "render_manual_pdf.py",
            "USER_MANUAL.pdf",
            "ditto -c -k --sequesterRsrc",
            'shasum -a 256 "$DMG_NAME" "$ZIP_NAME"',
            "See USER_MANUAL.pdf, LICENSE.txt, and NOTICE.txt",
            "%PDF-",
        ):
            self.assertIn(expected, mac_script, f"build_macos_dmg.sh missing {expected!r}")

        workflow = (REPO_ROOT / ".github" / "workflows" / "build-binaries.yml").read_text(encoding="utf-8")
        self.assertGreaterEqual(workflow.count("dist/*.zip"), 3, "Windows + 2 macOS jobs must upload dist/*.zip")
        self.assertGreaterEqual(workflow.count("dist/*.dmg"), 2, "Both macOS jobs must upload dist/*.dmg")


if __name__ == "__main__":
    unittest.main()
