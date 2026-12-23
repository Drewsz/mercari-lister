"""Private folders, the seller salt and the single-instance lock."""

import fcntl
import logging
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from contracts.config import StorageConfig
from contracts.errors import ConfigError, DealfinderError

SALT_BYTES = 32
_log = logging.getLogger(__name__)


class AlreadyRunning(DealfinderError):
    """Another copy of the app holds the lock."""


def prepare_folders(storage: StorageConfig, config_dir: Path) -> None:
    """Create the data and log folders, readable by the owner only."""
    files = (
        storage.db_path,
        storage.ledger_path,
        storage.limiter_state_path,
        storage.seller_salt_path,
    )
    keep = {
        p for base in (Path.home(), config_dir.resolve()) for p in (base.resolve(), *base.parents)
    }
    for folder in {*(f.parent for f in files), storage.log_dir}:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.resolve() in keep:
            _log.warning("a storage path points straight at %s: use a folder of its own", folder)
        else:
            folder.chmod(0o700)


def load_salt(path: Path) -> bytes:
    """Read the seller salt, making it on the first run. An existing file is never replaced: a
    new salt would break relist matching."""
    if not path.exists():
        # Written in full under another name, then linked: never half a salt, never overwritten.
        draft = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        draft.unlink(missing_ok=True)
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(secrets.token_bytes(SALT_BYTES))
                f.flush()
                os.fsync(f.fileno())
            os.link(draft, path)
            _log.info("made a new seller salt")
        except FileExistsError:
            pass  # another process was first; use its salt
        finally:
            draft.unlink()
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        path.chmod(0o600)
    salt = path.read_bytes()
    if len(salt) != SALT_BYTES:
        raise ConfigError(f"{path} is damaged: expected {SALT_BYTES} bytes, found {len(salt)}")
    return salt


@contextmanager
def single_instance(lock_path: Path) -> Iterator[None]:
    """The kernel frees the lock when the process ends, however it ends. Children do not get it."""
    with lock_path.open("a", encoding="utf-8") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning("another copy of the app is already running") from None
        yield
