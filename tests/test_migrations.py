"""The Alembic history builds the schema the models describe (PostgreSQL only).

Run this after changing a model: it fails until a revision matches. ``alembic check``
alone does not see primary key changes or new enum values, so those are compared here.

Needs ``alembic/``, pixeltable-pgserver and psycopg2-binary; skipped without them.
"""

import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import Enum, create_engine, inspect, make_url, text

import app.db.models  # noqa: F401  (registers every table on Base.metadata)
from app.db.base import Base

ROOT = Path(__file__).parent.parent
BEFORE_THREAD_POINTERS = "79d92a6db6ff"  # read_messages still keyed by (user, chat)


def test_alembic_upgrade_matches_models(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    if not (ROOT / "alembic" / "env.py").exists():
        pytest.skip("no alembic/ directory")
    pytest.importorskip("psycopg2")

    server = make_url(request.getfixturevalue("_pg_base_url")).set(
        drivername="postgresql+psycopg2"
    )
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS alembic_check"))
        conn.execute(text("CREATE DATABASE alembic_check"))
    admin.dispose()
    url = server.set(database="alembic_check")

    # the project's alembic.ini, pointed at the scratch database
    ini = tmp_path / "alembic.ini"
    ini.write_text(
        "\n".join(
            "sqlalchemy.url = " + url.render_as_string(False).replace("%", "%%")
            if line.startswith("sqlalchemy.url")
            else line.replace("%(here)s", str(ROOT))
            for line in (ROOT / "alembic.ini").read_text().splitlines()
        )
    )

    def alembic(*args: str) -> None:
        done = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,  # the assert below shows the output
        )
        assert done.returncode == 0, done.stdout + done.stderr

    engine = create_engine(url)

    # a database that already has data when the new revisions arrive
    alembic("upgrade", BEFORE_THREAD_POINTERS)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, email, username, is_banned, password_hash,"
                " email_verified, role)"
                " VALUES (1, 'a@example.com', 'a', false, 'x', true, 'ADMIN')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO telegram_chats (id, type, title, is_forum)"
                " VALUES (-1, 'SUPERGROUP', 'Forum', true)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO read_messages (user_id, chat_id, message_thread_id,"
                " message_id) VALUES (1, -1, 1, 7)"
            )
        )

    alembic("upgrade", "head")
    alembic("check")  # nothing left for autogenerate to add

    with engine.begin() as conn:
        # the old pointer survived, and the same chat can now hold one per topic
        conn.execute(
            text(
                "INSERT INTO read_messages (user_id, chat_id, message_thread_id,"
                " message_id) VALUES (1, -1, 3, 9)"
            )
        )
        rows = conn.execute(
            text("SELECT message_thread_id, message_id FROM read_messages ORDER BY 1")
        ).all()
        assert [tuple(r) for r in rows] == [(1, 7), (3, 9)]

        labels: dict[str, set[str]] = {}
        for name, label in conn.execute(
            text(
                "SELECT t.typname, e.enumlabel FROM pg_enum e"
                " JOIN pg_type t ON t.oid = e.enumtypid"
            )
        ):
            labels.setdefault(name, set()).add(label)

    schema = inspect(engine)
    for table in Base.metadata.sorted_tables:
        key = schema.get_pk_constraint(table.name)["constrained_columns"]
        assert set(key) == {c.name for c in table.primary_key.columns}, table.name
        for column in table.columns:
            if isinstance(column.type, Enum):
                missing = set(column.type.enums) - labels.get(
                    str(column.type.name), set()
                )
                assert not missing, f"enum {column.type.name} lacks {missing}"

    # all the way down and up again: nothing (an enum type, say) may be left behind
    alembic("downgrade", "base")
    with engine.connect() as conn:
        left = conn.execute(
            text("SELECT typname FROM pg_type WHERE typtype = 'e'")
        ).all()
        assert [r[0] for r in left] == []
    alembic("upgrade", "head")
    alembic("check")

    engine.dispose()
