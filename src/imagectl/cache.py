"""Where imagectl keeps downloads that outlive one checkout."""

from __future__ import annotations

import os
from pathlib import Path

APP_DIR = "imagectl"


def root() -> Path:
    # the XDG spec says a relative value is invalid and must be ignored
    configured = Path(os.environ.get("XDG_CACHE_HOME", ""))
    base = configured if configured.is_absolute() else Path.home() / ".cache"
    return base / APP_DIR
