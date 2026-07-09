"""Pytest fixtures.

Integration tests need a Postgres reachable via DATABASE_URL (a DEDICATED test database — the
fixture TRUNCATEs tables around each test); they are skipped when DATABASE_URL is unset.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio

from eventhorizon.db import BindingStore


@pytest_asyncio.fixture
async def store():
    """A connected BindingStore against a clean test database (skips if DATABASE_URL unset)."""
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.skip("DATABASE_URL not set; skipping Postgres integration test")
    s = BindingStore(dsn)
    await s.connect(retries=2, delay=1.0)
    await s._db.execute("TRUNCATE thread_bindings, settings")
    try:
        yield s
    finally:
        await s._db.execute("TRUNCATE thread_bindings, settings")
        await s.close()
