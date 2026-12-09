"""Select the configured SQL backend at the composition boundary."""

from pathlib import Path


def open_database(url: str):
    if url.startswith("sqlite:////"):
        from mem_plugin.infrastructure.persistence.sqlite.database import SQLiteDatabase

        return SQLiteDatabase(Path(url.removeprefix("sqlite:///")))
    from mem_plugin.infrastructure.persistence.postgres.database import Database

    return Database(url)
