"""The app database: `Store` on contracts/schema.sql."""

from contracts.config import StorageConfig
from contracts.interfaces import Clock, Store
from dealfinder.store import aside
from dealfinder.store.database import connect
from dealfinder.store.lookup import Lookup
from dealfinder.store.sqlite import SqliteStore


def create_store(storage: StorageConfig, clock: Clock) -> Store:
    """Open the database, creating it if absent. ConfigError if it cannot be used."""
    db = connect(storage.db_path)
    aside.ensure(db)
    return SqliteStore(db, clock, storage.retention_days)


__all__ = ["Lookup", "create_store"]
