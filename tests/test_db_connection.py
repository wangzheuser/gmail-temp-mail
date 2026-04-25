from __future__ import annotations

from app.db import Database


def test_sqlite_connections_configure_busy_timeout(tmp_path):
    database = Database(str(tmp_path / "app.db"))

    with database.connect() as connection:
        row = connection.execute("PRAGMA busy_timeout").fetchone()

    assert int(row[0]) >= 30000
