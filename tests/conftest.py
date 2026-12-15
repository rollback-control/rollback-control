"""pytest configuration: every test runs isolated from the developer's own settings."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from isolation import isolated_environment


@pytest.fixture(autouse=True)
def _isolated_from_developer_settings() -> Iterator[None]:
    with isolated_environment():
        yield
