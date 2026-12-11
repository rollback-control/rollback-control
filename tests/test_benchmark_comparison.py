import contextlib
import io
import tempfile
import unittest

from rollback_control.benchmarks.comparison import run_executed_comparison


class TestBenchmarkComparison(unittest.TestCase):
    def test_token_refresh_keeps_provider_key_and_reports_observed_counts(self):
        console = io.StringIO()
        with tempfile.TemporaryDirectory() as output, contextlib.redirect_stdout(console):
            result = run_executed_comparison(output_dir=output)
        cases = result["executed_comparisons"]
        refresh = cases[0]
        self.assertEqual(refresh["controller_refunded_amount"], 400)
        self.assertEqual(refresh["baseline_refunded_amount"], 400)
        self.assertTrue(refresh["invariant_preserved"])
        self.assertFalse(refresh["baseline_defective"])
        defects = sum(case["baseline_defective"] for case in cases)
        preserved = sum(case["invariant_preserved"] for case in cases)
        self.assertEqual(result["summary"]["baseline_defects_observed_count"], defects)
        self.assertIn(f"Controller invariants preserved: {preserved}/{len(cases)}.", console.getvalue())
        self.assertIn(f"Baseline cases with observed defects: {defects}/{len(cases)}.", console.getvalue())
