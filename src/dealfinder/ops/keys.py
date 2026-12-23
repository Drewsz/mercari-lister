"""Takes the keys out of an inherited pipe.

macOS shows the environment a process was started with (`ps eww`) even after the process has
changed it, so the scripts write the keys to a pipe and pass only its descriptor's number. The
environment itself is read when there is no pipe: in a container.
"""

import os

from contracts.config import ENV_ANTHROPIC_KEY, ENV_TELEGRAM_TOKEN
from contracts.errors import ConfigError

ENV_KEY_FD = "DEALFINDER_KEY_FD"


def take_keys() -> tuple[str, str]:
    """(Telegram token, Claude key), "" for a missing one. Works once: the pipe is emptied and
    closed and the variables are removed, so no child process can get them."""
    fd = os.environ.pop(ENV_KEY_FD, "")
    token = os.environ.pop(ENV_TELEGRAM_TOKEN, "")
    api_key = os.environ.pop(ENV_ANTHROPIC_KEY, "")
    if fd:
        try:
            with os.fdopen(int(fd), "rb") as pipe:
                lines = pipe.read().decode("ascii").split("\n")
            token, api_key = lines[0], lines[1]
        except (OSError, ValueError, IndexError):
            raise ConfigError("the keys could not be read from the start script") from None
    return token.strip(), api_key.strip()
