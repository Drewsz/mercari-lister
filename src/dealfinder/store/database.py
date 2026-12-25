"""Opening the file, transactions, and wiping what was deleted."""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import contracts
from contracts.errors import ConfigError, NotFound, StoreError

SCHEMA_VERSION = 3
# From this version to the next. Each keeps every row.
MIGRATIONS = {2: "ALTER TABLE sold_samples ADD COLUMN title TEXT"}
SCHEMA = Path(contracts.__file__).with_name("schema.sql")

log = logging.getLogger(__name__)


def connect(path: Path) -> sqlite3.Connection:
    """A database we do not recognise is refused before anything in it is changed."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, autocommit=True)  # transactions are ours, see transaction()
    except (OSError, sqlite3.Error) as e:
        raise ConfigError(f"cannot open the database {path}: {e}") from e
    try:
        db.row_factory = sqlite3.Row
        if _is_empty(db):
            _create(db)
        _check(db, path)
        _migrate(db)
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA journal_mode = WAL")
        # A commit must survive a power cut, or an alert could go out twice. On macOS only
        # fullfsync gets the data out of the drive's own cache.
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA fullfsync = ON")
        db.execute("PRAGMA secure_delete = ON")
    except (sqlite3.Error, StoreError) as e:
        db.close()
        raise ConfigError(f"cannot use the database {path}: {e}") from e
    except BaseException:
        db.close()
        raise
    return db


def _version(db: sqlite3.Connection) -> int:
    return int(db.execute("PRAGMA user_version").fetchone()[0])


def _is_empty(db: sqlite3.Connection) -> bool:
    objects = db.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0]
    return _version(db) == 0 and objects == 0


def _create(db: sqlite3.Connection) -> None:
    """All or nothing: after a crash half-way the file is still empty and the next start retries."""
    with transaction(db):
        if _is_empty(db):  # again, now that we hold the lock
            db.executescript(SCHEMA.read_text(encoding="utf-8"))


def _check(db: sqlite3.Connection, path: Path) -> None:
    # The spend ledger's path sits next to ours in the config, so they are easily mixed up.
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'listings'").fetchone():
        raise ConfigError(f"{path} is another program's or the ledger's database; not touched")
    version = _version(db)
    if version != SCHEMA_VERSION and version not in MIGRATIONS:
        raise ConfigError(
            f"{path} has schema version {version}, this app needs {SCHEMA_VERSION} and cannot"
            " convert it; not touched. Move the file away to start with a new one"
        )


def _migrate(db: sqlite3.Connection) -> None:
    """One step at a time, each all or nothing with its new version number."""
    while (version := _version(db)) in MIGRATIONS:
        with transaction(db):
            if _version(db) == version:  # again, now that we hold the lock
                db.execute(MIGRATIONS[version])
                db.execute(f"PRAGMA user_version = {version + 1}")
        log.info("database converted from version %d to %d", version, version + 1)


@contextmanager
def translated_errors() -> Iterator[None]:
    """SQLite's errors become ours."""
    try:
        yield
    except sqlite3.IntegrityError as e:
        if e.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
            raise NotFound("unknown listing or alert") from e
        raise ValueError(f"refused by the database: {e}") from e
    except sqlite3.Error as e:
        raise StoreError(f"database error: {e}") from e


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on any exception."""
    with translated_errors():
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise


def scrub(db: sqlite3.Connection) -> None:
    """Remove deleted text from the files themselves.

    secure_delete zeroes freed cells and pages, but copies that SQLite left behind when it moved
    rows between pages escape it, so the file is rebuilt; and the WAL holds old versions of pages
    until it is truncated. On failure the rows are gone but traces remain, and the next purge
    tries again, whether or not it finds new rows to delete."""
    try:
        db.execute("VACUUM")
        busy = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    except sqlite3.Error as e:
        log.warning("purge: could not wipe deleted text, will retry at the next purge: %s", e)
        return
    if busy:
        log.warning("purge: database in use elsewhere, will wipe deleted text at the next purge")
