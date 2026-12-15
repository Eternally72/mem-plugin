"""Use only disposable databases with synthetic notes in retrieval tests."""

import os
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.fixture(params=["sqlite", "postgresql"])
def database_url(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'memory.sqlite3'}"
        return
    url = os.getenv("MEM_PLUGIN_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("set MEM_PLUGIN_TEST_POSTGRES_URL for the disposable pgvector test database")
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    config = Config()
    migrations = Path(__file__).resolve().parents[2] / "migrations"
    config.set_main_option("script_location", str(migrations))
    admin = create_engine(
        make_url(url).set(drivername="postgresql+psycopg"), isolation_level="AUTOCOMMIT"
    )
    name = f"memory_{uuid4().hex}"
    try:
        with admin.connect() as connection:
            connection.execute(text(f"CREATE DATABASE {name}"))
        isolated = admin.url.set(database=name)
        engine = create_engine(isolated)
        try:
            with engine.connect() as connection:
                connection.execute(text("CREATE EXTENSION vector"))
                connection.commit()
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
            yield isolated.render_as_string(hide_password=False)
        finally:
            engine.dispose()
            with admin.connect() as connection:
                connection.execute(text(f"DROP DATABASE {name}"))
    finally:
        admin.dispose()
