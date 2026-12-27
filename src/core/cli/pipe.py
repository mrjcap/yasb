"""The named pipes yasbc and the bar talk over, and how their messages are encoded."""

import json
import os
from typing import Any, cast

from core.utils.win32.bindings.kernel32 import ReadFile, WriteFile

_PIPE_PREFIX = "\\\\.\\pipe\\"


def _pipe_name(env_key: str, default: str) -> str:
    override = os.environ.get(env_key, "").strip()
    if override.startswith(_PIPE_PREFIX) and len(override) > len(_PIPE_PREFIX):
        return override
    return default


CLI_SERVER_PIPE_NAME = _pipe_name("YASB_CLI_PIPE_NAME", r"\\.\pipe\yasb_pipe_cli")
LOG_SERVER_PIPE_NAME = _pipe_name("YASB_LOG_PIPE_NAME", r"\\.\pipe\yasb_pipe_log")
BUFSIZE = 65536


def encode_message(msg_dict: dict[str, str]) -> bytes | None:
    try:
        return json.dumps(msg_dict).encode("utf-8")
    except Exception as e:
        print(f"JSON encode error: {e}")
        print(f"Data: {msg_dict}")
        return None


def decode_messages(data: bytes) -> list[dict[str, str]] | None:
    """Decode one or more NUL-delimited JSON objects from a pipe read buffer."""
    if not data:
        return None
    messages: list[dict[str, str]] = []
    try:
        for line in data.split(b"\0"):
            if not line.strip():
                continue
            raw_object: Any = json.loads(line.decode("utf-8").strip())
            if not isinstance(raw_object, dict):
                continue
            json_object = cast(dict[str, Any], raw_object)
            if json_object.get("type") == "DATA":
                payload: Any = json_object.get("data")
                if isinstance(payload, str):
                    messages.append({"type": "DATA", "data": payload})
                elif payload is not None:
                    messages.append({"type": "DATA", "data": str(payload)})
            else:
                messages.append({str(k): str(v) for k, v in json_object.items()})
        return messages or None
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        print(f"JSON decode error: {e}")
        print(f"Data: {data}")
        return None


def write_message(handle: int, msg_dict: dict[str, str]):
    data = encode_message(msg_dict)
    if data is None:
        return False
    return WriteFile(handle, data)


def read_messages(handle: int) -> list[dict[str, str]] | None:
    success, data = ReadFile(handle, BUFSIZE)
    if not success or len(data) == 0:
        return None
    return decode_messages(data)


def read_message(handle: int) -> dict[str, str] | None:
    parsed = read_messages(handle)
    if not parsed:
        return None
    data_lines: list[str] = []
    for msg in parsed:
        if msg.get("type") == "DATA":
            data_lines.append(msg.get("data", ""))
        else:
            return msg
    return {"type": "DATA", "data": "\n".join(data_lines)}
