"""The servers set in the widget and those added in its popup."""

import json
import logging
import os
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, ClassVar, cast

from PyQt6.QtCore import QObject, pyqtSignal

from core.services.server_monitor.worker import build_url
from core.utils.system import app_data_path

logger = logging.getLogger("server_monitor")

SERVERS_FILE = "services/server_monitor/servers.json"


@dataclass(frozen=True)
class Server:
    name: str
    url: str
    saved: bool = False


def parse_servers(servers: list[Any], ssl_check: bool, saved: bool = False) -> list[Server]:
    entries: list[Server] = []
    for server in servers:
        entry = cast(dict[str, Any], server) if isinstance(server, dict) else {"url": server}
        url, name = entry.get("url"), entry.get("name")
        if isinstance(url, str) and url.strip():
            name = name.strip() if isinstance(name, str) else ""
            entries.append(Server(name or url.strip(), build_url(url, ssl_check), saved))
    return entries


class SavedServers(QObject):
    changed = pyqtSignal()

    _instance: ClassVar[SavedServers | None] = None

    @classmethod
    def instance(cls) -> SavedServers:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        super().__init__()
        self.servers: list[Server] = []
        path = app_data_path(SERVERS_FILE)
        if not path.exists():
            return
        try:
            raw: Any = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self.servers = list(dict.fromkeys(parse_servers(cast(list[Any], raw), ssl_check=True, saved=True)))
        except (OSError, ValueError, TypeError) as e:
            logger.warning("Could not read %s: %s", path, e)

    def save(self, old: Server, server: Server) -> None:
        """Replaces old, or adds one."""
        servers = [server if saved == old else saved for saved in self.servers]
        updated = servers if old in self.servers else [*servers, server]
        self._set_servers(list(dict.fromkeys(updated)))

    def remove(self, server: Server) -> None:
        self._set_servers([saved for saved in self.servers if saved != server])

    def _set_servers(self, servers: list[Server]) -> None:
        self.servers = servers
        data = [{"name": server.name, "url": server.url} for server in servers]
        path = app_data_path(SERVERS_FILE)
        tmp_path: str | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=".servers.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = handle.name
                json.dump(data, handle, indent=2, ensure_ascii=False)
            os.replace(tmp_path, path)
            tmp_path = None
        except OSError as e:
            logger.error("Could not write %s: %s", path, e)
        finally:
            if tmp_path is not None:
                with suppress(OSError):
                    os.unlink(tmp_path)
        self.changed.emit()
