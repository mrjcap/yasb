import json
import logging
import os
import sqlite3
import urllib.parse
from contextlib import closing, suppress
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast


class RecentWorkspace(TypedDict):
    type: str
    path: str
    display_path: str
    is_remote: bool
    remote_authority: NotRequired[str | None]


def _uri_to_windows_path(uri: str) -> str:
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme.lower() != "file":
        return ""
    netloc = urllib.parse.unquote(parsed.netloc)
    path = urllib.parse.unquote(parsed.path)
    if netloc and netloc.lower() != "localhost":
        return f"\\\\{netloc}{path}".replace("/", "\\")
    if path.startswith("//"):
        return path.replace("/", "\\")
    if path.startswith("/"):
        path = path[1:]
    if ":" in path:
        drive_part, rest = path.split(":", 1)
        drive_part = drive_part.capitalize()
        path = f"{drive_part}:{rest}"
    return path


def _is_remote_uri(uri: str | None) -> bool:
    return isinstance(uri, str) and uri.startswith("vscode-remote://")


def _remote_uri_display_path(uri: str) -> str:
    parsed = urllib.parse.urlparse(uri)
    authority = urllib.parse.unquote(parsed.netloc)
    path = urllib.parse.unquote(parsed.path)

    if authority.lower().startswith("wsl+"):
        distro = authority[4:]
        return f"WSL: {distro} - {path}" if distro else f"WSL - {path}"

    return f"{authority} - {path}" if authority else (path or uri)


def _recent_uri_to_workspace(
    uri: str, workspace_type: str, remote_authority: str | None = None
) -> RecentWorkspace | None:
    if _is_remote_uri(uri):
        return {
            "type": workspace_type,
            "path": uri,
            "display_path": _remote_uri_display_path(uri),
            "is_remote": True,
            "remote_authority": remote_authority,
        }

    local_path = _uri_to_windows_path(uri)
    if local_path and os.path.exists(local_path):
        return {
            "type": workspace_type,
            "path": local_path,
            "display_path": local_path,
            "is_remote": False,
        }

    return None


def _add_recent_uri(
    result_list: list[RecentWorkspace], uri: str, workspace_type: str, remote_authority: str | None = None
) -> None:
    workspace_data = _recent_uri_to_workspace(uri, workspace_type, remote_authority)
    if workspace_data:
        result_list.append(workspace_data)


def load_recent_workspaces(state_file_path: str) -> list[RecentWorkspace]:
    if not state_file_path or not os.path.isfile(state_file_path):
        return []
    try:
        uri = f"{Path(os.path.abspath(state_file_path)).as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM ItemTable WHERE key = 'history.recentlyOpenedPathsList'")
            result = cursor.fetchone()
            result_list: list[RecentWorkspace] = []
            if result and result[0]:
                paths_data: list[Any] = json.loads(result[0]).get("entries", [])
                for raw_entry in paths_data:
                    if isinstance(raw_entry, dict):
                        entry = cast(dict[str, Any], raw_entry)
                        remote_auth = entry.get("remoteAuthority")
                        folder_uri = entry.get("folderUri")
                        if isinstance(folder_uri, str) and folder_uri:
                            _add_recent_uri(result_list, folder_uri, "folder", remote_auth)
                        file_uri = entry.get("fileUri")
                        if isinstance(file_uri, str) and file_uri:
                            _add_recent_uri(result_list, file_uri, "file", remote_auth)
                        workspace = entry.get("workspace")
                        if isinstance(workspace, dict):
                            config_path = cast(dict[str, Any], workspace).get("configPath")
                            if isinstance(config_path, str) and config_path:
                                _add_recent_uri(result_list, config_path, "workspace", remote_auth)
                    else:
                        logging.error("Unexpected entry type: %s", type(raw_entry).__name__)
            return result_list
    except Exception as e:
        logging.error("Error loading recent VS Code workspaces: %s", e)
        return []


def get_history_modified_time(state_file_path: str) -> float:
    try:
        mtime = os.path.getmtime(state_file_path)
    except OSError:
        return 0
    with suppress(OSError):
        mtime = max(mtime, os.path.getmtime(state_file_path + "-wal"))
    return mtime
