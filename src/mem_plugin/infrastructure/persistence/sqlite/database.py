"""Local database with private files and serialized, multi-process transactions."""

import hashlib
import json
import math
import os
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

from mem_plugin.engine.errors import MemoryStorageError
from mem_plugin.infrastructure.search.lexical import normalize, terms

_MEMORY_APPLICATION_ID = 0x4D454D31
_TRACE_APPLICATION_ID = 0x4D454D32
_MEMORY_SCHEMA_VERSION = 4
_TRACE_SCHEMA_VERSION = 1


def _timestamp(value):
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _now():
    return _timestamp(datetime.now(UTC))


def _add_seconds(value, seconds):
    if value is None:
        return None
    return _timestamp(datetime.fromisoformat(value) + timedelta(seconds=seconds))


def _contains(document, query):
    if isinstance(query, dict):
        return isinstance(document, dict) and all(
            key in document and _contains(document[key], value) for key, value in query.items()
        )
    if isinstance(query, list):
        return isinstance(document, list) and all(
            any(_contains(item, value) for item in document) for value in query
        )
    if isinstance(document, bool) or isinstance(query, bool):
        return document is query
    return document == query


def _cosine_distance(left, right):
    a, b = json.loads(left), json.loads(right)
    dot = math.fsum(x * y for x, y in zip(a, b, strict=True))
    return 1 - max(-1.0, min(1.0, dot / (math.hypot(*a) * math.hypot(*b))))


def _bind(value):
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return _timestamp(value)
    if isinstance(value, list):
        return json.dumps([str(item) if isinstance(item, UUID) else item for item in value])
    return value


def _engine(path):
    engine = create_engine(
        URL.create("sqlite", database=str(path)),
        connect_args={
            "timeout": 15,
            "isolation_level": None,
            "detect_types": sqlite3.PARSE_DECLTYPES,
        },
        hide_parameters=True,
    )

    @event.listens_for(engine, "connect")
    def configure(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")
        connection.create_function("now", 0, _now)
        connection.create_function("clock_timestamp", 0, _now)
        connection.create_function("add_seconds", 2, _add_seconds, deterministic=True)
        connection.create_function("normalize_label", 1, normalize, deterministic=True)
        connection.create_function(
            "memory_terms", 1, lambda s: " ".join(terms(s)), deterministic=True
        )
        connection.create_function("casefold", 1, str.casefold, deterministic=True)
        connection.create_function(
            "json_contains",
            2,
            lambda doc, query: _contains(json.loads(doc), json.loads(query)),
            deterministic=True,
        )
        connection.create_function(
            "content_hash",
            1,
            lambda value: hashlib.sha256(value.encode()).hexdigest(),
            deterministic=True,
        )
        connection.create_function("cosine_distance", 2, _cosine_distance, deterministic=True)

    @event.listens_for(engine, "begin")
    def begin(connection):
        # Acquire the write reservation before reading rows that may be changed.
        # SQLite cannot upgrade a stale read snapshot to a write transaction.
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def bind_values(_conn, _cursor, statement, parameters, _context, executemany):
        def convert(values):
            return tuple(_bind(value) for value in values)

        return statement, [convert(row) for row in parameters] if executemany else convert(
            parameters
        )

    return engine


def _private_file(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise OSError("SQLite database must be a regular file")
        if mode & 0o077:
            raise MemoryStorageError("SQLite database files require owner-only access")
    finally:
        os.close(fd)


def _apply_sql(driver, schema_name):
    sql = Path(__file__).with_name(schema_name).read_text(encoding="utf-8")
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            driver.execute(statement)
            statement = ""


def _needs_index(driver):
    supported = driver.execute("SELECT 1 FROM pragma_module_list WHERE name='fts5'").fetchone()
    installed = driver.execute("SELECT 1 FROM sqlite_schema WHERE name='memory_fts'").fetchone()
    if installed and not supported:
        raise MemoryStorageError("this database requires SQLite with FTS5 enabled")
    return bool(supported and not installed)


def _initialize(engine, path, application_id, schema_name):
    _private_file(path)
    memory = application_id == _MEMORY_APPLICATION_ID
    target_version = _MEMORY_SCHEMA_VERSION if memory else _TRACE_SCHEMA_VERSION
    with closing(engine.raw_connection()) as connection:
        driver = connection.driver_connection
        if driver.execute("PRAGMA user_version").fetchone() == (target_version,):
            if driver.execute("PRAGMA application_id").fetchone() != (application_id,):
                raise MemoryStorageError("SQLite database belongs to another application")
            if not memory or not _needs_index(driver):
                return
        driver.execute("BEGIN IMMEDIATE")
        try:
            version = driver.execute("PRAGMA user_version").fetchone()[0]
            identity = driver.execute("PRAGMA application_id").fetchone()[0]
            if (version, identity) == (target_version, application_id):
                if not memory or not _needs_index(driver):
                    return
            elif memory and (version, identity) == (1, application_id):
                driver.execute("ALTER TABLE memory_embeddings RENAME TO memory_embeddings_v1")
                driver.execute("DROP INDEX memory_embeddings_access")
                _apply_sql(driver, "embedding_schema.sql")
                driver.execute("INSERT INTO memory_embeddings SELECT * FROM memory_embeddings_v1")
                driver.execute("DROP TABLE memory_embeddings_v1")
            elif memory and version in (2, 3) and identity == application_id:
                pass  # Existing embedding schema.
            elif (
                version
                or identity
                or driver.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
            ):
                raise MemoryStorageError("SQLite database has an incompatible schema")
            else:
                _apply_sql(driver, schema_name)
                if memory:
                    _apply_sql(driver, "embedding_schema.sql")
            if memory and version < 4:
                _apply_sql(driver, "session_schema.sql")
            if memory and _needs_index(driver):
                _apply_sql(driver, "lexical_schema.sql")
            driver.execute(f"PRAGMA application_id={application_id}")
            driver.execute(f"PRAGMA user_version={target_version}")
            driver.commit()
        finally:
            if driver.in_transaction:
                driver.rollback()


class SQLiteDatabase:
    def __init__(self, path: Path):
        if sqlite3.sqlite_version_info < (3, 38):
            raise MemoryStorageError("SQLite 3.38 or newer is required")
        sqlite3.register_converter("MEM_UUID_TEXT", lambda value: UUID(value.decode()))
        sqlite3.register_converter(
            "MEM_TIMESTAMP_TEXT", lambda value: datetime.fromisoformat(value.decode())
        )
        sqlite3.register_converter("MEM_JSON_TEXT", json.loads)
        sqlite3.register_converter(
            "MEM_UUID_LIST_TEXT", lambda value: [UUID(item) for item in json.loads(value)]
        )
        sqlite3.register_converter("MEM_BOOL", lambda value: value == b"1")
        self.path = path
        self.trace_path = path.with_name(path.name + ".traces.sqlite3")
        self.engine = _engine(self.path)
        # Nested spans are durable without waiting on the business transaction's write lock.
        self.trace_engine = _engine(self.trace_path)

    def check_schema(self):
        try:
            _initialize(self.engine, self.path, _MEMORY_APPLICATION_ID, "schema.sql")
            _initialize(
                self.trace_engine, self.trace_path, _TRACE_APPLICATION_ID, "trace_schema.sql"
            )
        except (OSError, sqlite3.Error, SQLAlchemyError):
            raise MemoryStorageError("SQLite database is not ready; check file access") from None

    def close(self):
        self.trace_engine.dispose()
        self.engine.dispose()
