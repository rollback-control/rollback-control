"""
Tests verifying complete execution of priority demonstrations S14 and S24.
"""

import tempfile
import unittest

from rollback_control.scenarios.s14_compensation import run_s14_demo
from rollback_control.scenarios.s24_stale_invalidation import run_s24_demo


class TestS14S24Scenarios(unittest.TestCase):
    def test_s14_execution(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            res = run_s14_demo(verbose=False, output_dir=tmp_dir)
        self.assertEqual(res["status"], "PASSED")
        self.assertEqual(res["host_final_version"], 9)
        self.assertEqual(res["host_final_balance"], 1100)
        self.assertEqual(res["lost_updates_detected"], 0)
        self.assertTrue(res["completion_notification_blocked"])
        self.assertEqual(res["retained_obligation_state"], "CONFLICT_BLOCKED")

    def test_s24_execution(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            res = run_s24_demo(verbose=False, output_dir=tmp_dir)
        self.assertEqual(res["status"], "PASSED")
        self.assertEqual(res["host_final_version"], 10)
        self.assertEqual(res["host_final_balance"], 950)
        self.assertTrue(res["stale_notification_suppressed"])
        self.assertEqual(res["delivered_notification_count"], 0)
        self.assertEqual(res["outbox_final_state"], "STALE_BLOCKED")

if __name__ == "__main__":
    unittest.main()
