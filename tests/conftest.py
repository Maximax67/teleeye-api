"""Test configuration.

* Provides the environment variables ``app.core.settings`` requires at import time.
* ``db_url`` runs a test against every supported backend: SQLite and a real PostgreSQL
  (embedded via ``pip install pixeltable-pgserver``; the Postgres variant is skipped when
  that package is not installed).
"""

import importlib
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_DEFAULT_ENV = {
    "ALLOWED_ORIGINS": "http://localhost",
    "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
    "API_URL": "http://localhost:8000",
    "JWT_SECRET": "test-secret-test-secret-test-secret",
    "AES_TOKEN": "test-aes-token-test-aes-token-0000",
    "MAILER_URL": "http://localhost:9/mail",
    "MAILER_TOKEN": "x",
}
for _key, _value in _DEFAULT_ENV.items():
    os.environ.setdefault(_key, _value)


@pytest.fixture(scope="session")
def _pg_base_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    try:
        pgserver: Any = importlib.import_module("pixeltable_pgserver")
    except ImportError:
        pytest.skip("pixeltable-pgserver is not installed")

    server = pgserver.get_server(tmp_path_factory.mktemp("pgdata"))
    uri: str = server.get_uri()
    # postgresql://postgres:@/postgres?host=/dir -> postgresql+asyncpg://postgres@/postgres?host=/dir
    yield re.sub(r"^postgresql://([^:@/]+):?[^@]*@", r"postgresql+asyncpg://\1@", uri)
    server.cleanup()


@pytest.fixture(params=["sqlite", "postgres"])
def db_url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    """URL of an empty database, once per supported backend."""
    if request.param == "sqlite":
        return f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"

    return str(request.getfixturevalue("_pg_base_url"))
