"""Shared fixtures.

Note: the per-test helpers live in the test modules themselves; only the two a
module actually needs are declared here, so nothing rots unnoticed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fake_clipbox import FakeClipBox

FAKE_BASE = "https://fake.invalid"


@pytest.fixture
def anyio_backend() -> str:
    """Run every anyio test on asyncio only.

    anyio is already a transitive dependency of httpx2, so this avoids adding
    pytest-asyncio just for a backend we do not use.
    """
    return "asyncio"


@pytest.fixture
def server() -> FakeClipBox:
    return FakeClipBox()
