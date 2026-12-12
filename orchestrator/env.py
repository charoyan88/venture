"""Path of the env file (~/.config/venture/.env, override: VENTURE_ENV).

It is where a user may keep secrets; every agent profile is denied reading it. Nothing loads it.
"""

import os
from pathlib import Path

DEFAULT_ENV_PATH = "~/.config/venture/.env"


def env_path() -> Path:
    return Path(os.environ.get("VENTURE_ENV") or DEFAULT_ENV_PATH).expanduser()
