"""
Automated Test Suite Runner for rollback_control.
Uses Python standard library unittest.
"""

import os
import sys
import unittest

from isolation import isolated_environment

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

def main():
    loader = unittest.TestLoader()
    suite = loader.discover("tests", pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    with isolated_environment():
        result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1

if __name__ == "__main__":
    sys.exit(main())
