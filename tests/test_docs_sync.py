"""Keep the Markdown documentation in sync with the codebase.

Every fact checked here is derived from the code at test time (schema DDLs, manifests, CLI parser,
interactive menu, playbook actions, test modules), so a doc that drifts fails CI instead of
silently misleading readers of the public repository.
"""

from __future__ import annotations

import argparse
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from rollback_control import cli  # noqa: E402
from rollback_control.adapters.manifests import API_MANIFESTS  # noqa: E402
from rollback_control.runtime_config import _VALID_PLAYBOOK_ACTIONS  # noqa: E402
from rollback_control.storage import schema  # noqa: E402

DOC_FILES = ("README.md", "AGENTS.md", "CONTRIBUTING.md", "SECURITY.md", "docs/USER_MANUAL.md")


def _read(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


class TestDocsSync(unittest.TestCase):
    def test_schema_counts_quoted_in_docs_match_every_dialect(self) -> None:
        counts = set()
        for ddl in (schema.SQLITE_DDL, schema.POSTGRES_DDL, schema.MYSQL_DDL):
            counts.add(
                (
                    len(re.findall(r"CREATE TABLE", ddl)),
                    len(re.findall(r"CREATE TRIGGER", ddl)),
                    len(re.findall(r"CREATE (?:UNIQUE )?INDEX", ddl)),
                )
            )
        self.assertEqual(len(counts), 1, f"SQLite/PostgreSQL/MySQL DDLs diverge: {counts}")
        tables, triggers, indexes = counts.pop()
        patterns = {
            tables: r"\b(\d+)(?:-table\b| tables\b)",
            triggers: r"\b(\d+)(?:-trigger\b| (?:DB-level )?immutability triggers\b| triggers\b)",
            indexes: r"\b(\d+)(?:-index\b| (?:secondary )?indexes\b)",
        }
        for rel_path in DOC_FILES:
            text = _read(rel_path)
            for expected, pattern in patterns.items():
                for quoted in re.findall(pattern, text):
                    self.assertEqual(int(quoted), expected, f"{rel_path} quotes {quoted} (pattern {pattern!r})")

    def test_manifest_count_quoted_in_docs_matches_registry(self) -> None:
        for rel_path in DOC_FILES:
            for quoted in re.findall(r"\b(\d+) (?:declared )?(?:provider capability )?manifests\b", _read(rel_path)):
                self.assertEqual(int(quoted), len(API_MANIFESTS), rel_path)

    def test_documented_interactive_menu_matches_cli(self) -> None:
        cli_src = (REPO_ROOT / "src" / "rollback_control" / "cli.py").read_text(encoding="utf-8")
        start = cli_src.index('print("  [1] Initialize Custom External Workspace Directory (init)")')
        real_menu = re.findall(r'print\("  (\[[0-9A-Z]\] [^"]+)"\)', cli_src[start : cli_src.index('"  [Q] Quit"', start) + 20])
        self.assertEqual(real_menu[-1], "[Q] Quit")
        for rel_path in ("README.md", "docs/USER_MANUAL.md"):
            blocks = re.findall(r"INTERACTIVE CONSOLE — (\S+)\n(.*?)```", _read(rel_path), flags=re.S)
            self.assertTrue(blocks, f"{rel_path} has no interactive console example")
            for version_label, block in blocks:
                self.assertEqual(version_label, "vX.Y.Z", f"{rel_path} console banner must stay version-neutral")
                doc_menu = [line.strip() for line in block.splitlines() if re.match(r"\s+\[[0-9A-Z]\] ", line)]
                self.assertEqual(doc_menu, real_menu, rel_path)

    def test_documented_cli_subcommands_match_parser(self) -> None:
        parser = cli._build_parser()
        subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        real = list(subparsers.choices)
        for rel_path in ("README.md", "AGENTS.md"):
            listed = re.findall(r"\((init, validate-config[^)]*)\)", _read(rel_path))
            self.assertTrue(listed, rel_path)
            for group in listed:
                self.assertEqual([c.strip() for c in group.split(",")], real, rel_path)

    def test_documented_playbook_actions_match_validator(self) -> None:
        readme = _read("README.md")
        quoted_count = re.search(r"using (\d+) declarative actions", readme)
        self.assertIsNotNone(quoted_count)
        assert quoted_count is not None
        self.assertEqual(int(quoted_count.group(1)), len(_VALID_PLAYBOOK_ACTIONS))
        following = readme[quoted_count.end() :].split("\n\n", 1)[0]
        bullets = [line for line in following.splitlines() if line.startswith("- ")]
        documented = set(re.findall(r"`([a-z_]+)`", "\n".join(bullets)))
        self.assertEqual(documented, _VALID_PLAYBOOK_ACTIONS)

    def test_readme_test_module_list_matches_tests_directory(self) -> None:
        readme = _read("README.md")
        tree = readme[readme.index("├── tests/") : readme.index("├── docs/")]
        documented = sorted(re.findall(r"(test_[a-z0-9_]+\.py)", tree))
        actual = sorted(p.name for p in (REPO_ROOT / "tests").glob("test_*.py"))
        self.assertEqual(documented, actual)

    def test_docs_do_not_hard_code_test_counts(self) -> None:
        stale = re.compile(r"\b\d+ tests\b|badge/tests-\d+|\b\d+ (?:test_\*\.py )?modules\b")
        for rel_path in DOC_FILES:
            self.assertIsNone(stale.search(_read(rel_path)), f"{rel_path} hard-codes a test count")

    def test_relative_markdown_links_resolve(self) -> None:
        for rel_path in DOC_FILES:
            doc = REPO_ROOT / rel_path
            for target in re.findall(r"\]\(([^)\s]+)\)", _read(rel_path)):
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                path_part = target.split("#", 1)[0]
                self.assertTrue((doc.parent / path_part).exists(), f"{rel_path}: broken link {target}")


if __name__ == "__main__":
    unittest.main()
