import http.client
import json
import logging
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, cast

from core.utils.system import app_data_path
from core.utils.win32.bindings.crypt32 import CryptProtectData, CryptUnprotectData

_CLIENT_ID = "Ov23li0KAXuxNzbEl9Jy"
_SCOPE = "notifications"
_TOKEN_FILE = app_data_path("services/github/token")
# DPAPI label of the token
_TOKEN_ENTROPY = b"yasb.github.notifications.v1"
_DEFAULT_EXPIRES_IN = 900


def get_saved_token() -> str:
    """Read a saved OAuth token from disk. Returns empty string if not found."""
    try:
        if _TOKEN_FILE.exists():
            return CryptUnprotectData(_TOKEN_FILE.read_bytes(), _TOKEN_ENTROPY).decode("utf-8").strip()
    except Exception as e:
        logging.error("GitHubAuth: Failed to read saved token: %s", e)
    return ""


def save_token(token: str) -> bool:
    """Persist an OAuth token to disk, encrypted with DPAPI so only this Windows user can read it."""
    tmp_path: str | None = None
    try:
        encrypted = CryptProtectData(token.encode("utf-8"), _TOKEN_ENTROPY)
        _TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{_TOKEN_FILE.name}.",
            suffix=".tmp",
            dir=_TOKEN_FILE.parent,
        )
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, _TOKEN_FILE)
        tmp_path = None
        logging.info("GitHubAuth token saved successfully.")
        return True
    except Exception as e:
        logging.error("GitHubAuth failed to save token: %s", e)
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def request_device_code() -> dict[str, Any]:
    """
    Request a device code from GitHub OAuth Device Flow.
    Returns dict with: device_code, user_code, verification_uri, expires_in, interval.
    Raises RuntimeError on network/API/parse error.
    """
    data = urllib.parse.urlencode({"client_id": _CLIENT_ID, "scope": _SCOPE}).encode("utf-8")
    req = urllib.request.Request(
        "https://github.com/login/device/code",
        data=data,
        headers={"Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except OSError, http.client.HTTPException:
            body = ""
        logging.error("GitHubAuth HTTP %s: %s", e.code, body)
        raise RuntimeError(f"GitHub returned HTTP {e.code}.\nDetails: {body}") from e
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
        logging.error("GitHubAuth network error: %s", e)
        raise RuntimeError("Network error.\nCheck your internet connection.") from e
    except ValueError as e:
        logging.error("GitHubAuth invalid response: %s", e)
        raise RuntimeError("GitHub returned an invalid response.") from e
    if not isinstance(parsed, dict):
        logging.error("GitHubAuth unexpected response type: %s", type(parsed).__name__)
        raise RuntimeError("GitHub returned an invalid response.")
    return cast(dict[str, Any], parsed)


def poll_for_token(
    device_code: str,
    interval: int,
    on_success: Callable[[str], None],
    on_error: Callable[[str], None],
    stop_flag: Callable[[], bool],
    save_fn: Callable[[str], Any] | None = None,
    expires_in: int | None = None,
) -> None:
    """
    Poll GitHub for an access token after the user has authorized the device.
    Runs in a background thread.

    - on_success(token) is called when the user approves.
    - on_error(message) is called on any unrecoverable error.
    - stop_flag() should return True to cancel polling early.
    """
    poll_interval = max(int(interval), 5)
    lifetime = (
        expires_in
        if isinstance(expires_in, int) and not isinstance(expires_in, bool) and expires_in > 0
        else _DEFAULT_EXPIRES_IN
    )
    deadline = time.monotonic() + lifetime
    post_data_base = {
        "client_id": _CLIENT_ID,
        "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
    }

    while not stop_flag():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if not stop_flag():
                on_error("Device code expired.\nPlease try again.")
            return
        time.sleep(min(poll_interval, remaining))
        if stop_flag():
            return
        if time.monotonic() >= deadline:
            if not stop_flag():
                on_error("Device code expired.\nPlease try again.")
            return
        try:
            encoded = urllib.parse.urlencode(post_data_base).encode("utf-8")
            req = urllib.request.Request(
                "https://github.com/login/oauth/access_token",
                data=encoded,
                headers={"Accept": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))

            if stop_flag():
                return

            if not isinstance(parsed, dict):
                on_error("GitHub returned an invalid response.")
                return
            result = cast(dict[str, Any], parsed)

            error = result.get("error")
            if error == "authorization_pending":
                continue
            elif error == "slow_down":
                raw_interval = result.get("interval")
                parsed_interval = 0
                if raw_interval is not None and not isinstance(raw_interval, bool):
                    try:
                        parsed_interval = int(raw_interval)
                    except ValueError, TypeError:
                        parsed_interval = 0
                poll_interval = max(parsed_interval, poll_interval + 5)
                continue
            elif error == "expired_token":
                on_error("Device code expired.\nPlease try again.")
                return
            elif error == "access_denied":
                on_error("Authorization was denied.")
                return
            elif error:
                on_error(f"Authorization failed: {error}")
                return

            token = result.get("access_token")
            if isinstance(token, str) and token:
                if stop_flag():
                    return
                _save = save_fn if save_fn is not None else save_token
                if _save(token) is False:
                    if not stop_flag():
                        on_error("Could not save GitHub sign-in token.")
                    return
                if stop_flag():
                    return
                on_success(token)
                return

            on_error("GitHub did not return an access token.")
            return

        except urllib.error.HTTPError as e:
            if stop_flag():
                return
            try:
                body = e.read().decode("utf-8", errors="replace")
            except OSError, http.client.HTTPException:
                body = ""
            logging.error("GitHubAuth polling HTTP %s: %s", e.code, body)
            on_error(f"GitHub returned HTTP {e.code}.")
            return
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            if stop_flag():
                return
            logging.error("GitHubAuth polling network error: %s", e)
            on_error("Network error.\nCheck your internet connection.")
            return
        except ValueError as e:
            if stop_flag():
                return
            logging.error("GitHubAuth polling invalid response: %s", e)
            on_error("GitHub returned an invalid response.")
            return
        except Exception as e:
            if stop_flag():
                return
            logging.error("GitHubAuth polling error: %s", e)
            on_error(f"Unexpected error: {e}")
            return
