"""The Addons window's settings, shared with yasbc and YASB."""

import contextlib
import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, cast

from core.utils.system import app_data_path

SETTINGS_FILE = "addons/settings.json"


@dataclass(frozen=True, slots=True)
class Settings:
    count_installs: bool = True
    check_updates: bool = True
    notice_seen: bool = False


def load() -> Settings:
    """The saved settings, or the defaults."""
    try:
        data = json.loads(app_data_path(SETTINGS_FILE).read_bytes())
    except OSError, ValueError:
        return Settings()
    if not isinstance(data, dict):
        return Settings()
    saved = cast(dict[str, Any], data)
    names = {field.name for field in fields(Settings)}
    return Settings(**{name: value for name, value in saved.items() if name in names and isinstance(value, bool)})


def save(settings: Settings) -> bool:
    """Writes the settings; False when that fails."""
    try:
        target = app_data_path(SETTINGS_FILE)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Write to a unique temp file then rename, so concurrent writers never collide on the same staging path
        fd, tmp_name = tempfile.mkstemp(prefix=f"{target.name}.", suffix=".partial", dir=target.parent)
    except OSError:
        return False
    staging = Path(tmp_name)
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(json.dumps(asdict(settings), indent=2))
        for attempt in range(4):
            try:
                os.replace(staging, target)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.005 * (attempt + 1))
    except OSError:
        with contextlib.suppress(OSError):
            staging.unlink(missing_ok=True)
        return False
    except BaseException:
        with contextlib.suppress(OSError):
            staging.unlink(missing_ok=True)
        raise
    return True
