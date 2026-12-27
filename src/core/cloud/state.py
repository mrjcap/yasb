"""What the automatic backup remembers between runs."""

import json
import os
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from core.cloud.constants import AUTOBACKUP_STATE_FILE
from core.cloud.session import cloud_dir


@dataclass(frozen=True, slots=True)
class State:
    last_seen: str = ""
    last_backed_up: str = ""
    files: dict[str, str] = field(default_factory=dict[str, str])


def state_path() -> Path:
    return cloud_dir() / AUTOBACKUP_STATE_FILE


def read_state() -> State:
    """The stored signatures, or empty ones.

    Empty also covers an unreadable file. Worst case is one redundant backup, where guessing
    would mean silently never backing up again.
    """
    try:
        data = json.loads(state_path().read_bytes())
    except OSError, ValueError:
        return State()
    if not isinstance(data, dict):
        return State()
    data = cast(dict[str, Any], data)
    seen, backed, files = data.get("last_seen"), data.get("last_backed_up"), data.get("files")
    return State(
        last_seen=seen if isinstance(seen, str) else "",
        last_backed_up=backed if isinstance(backed, str) else "",
        files=cast(dict[str, str], files) if isinstance(files, dict) else {},
    )


def write_state(last_seen: str, last_backed_up: str, files: dict[str, str] | None = None) -> bool:
    path = state_path()
    payload = json.dumps(
        {
            "last_seen": last_seen,
            "last_backed_up": last_backed_up,
            "files": files if files is not None else {},
        },
        indent=2,
    )
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
        os.replace(tmp_path, path)
        tmp_path = None
        return True
    except OSError:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        return False
