import json
import logging
import os
import sys
import tempfile
import threading
from typing import Any, cast

from PyQt6.QtGui import QGuiApplication

from core.services.quick_launch.base_provider import (
    BaseProvider,
    ProviderMenuAction,
    ProviderMenuActionResult,
    ProviderResult,
)
from core.services.quick_launch.providers.resources.icons import ICON_EMOJI
from core.utils.system import app_data_path

_emoji_data: list[dict[str, Any]] | None = None
from settings import IS_FROZEN

_DATA_FILE = (
    os.path.join(os.path.dirname(sys.executable), "lib", "emoji.json")
    if IS_FROZEN
    else os.path.join(os.path.dirname(__file__), "resources", "emoji.json")
)

_PINNED_FILE = str(app_data_path("services/quick_launch/emoji_pins.json"))


def _load_emoji_data() -> list[dict[str, Any]]:
    """Load emoji data from the bundled JSON file."""
    global _emoji_data
    if _emoji_data is not None:
        return _emoji_data
    data: list[dict[str, Any]]
    try:
        with open(_DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logging.error("Failed to load emoji data: %s", e)
        data = []
    _emoji_data = data
    return data


class EmojiProvider(BaseProvider):
    """Search and copy emojis to clipboard."""

    name = "emoji"
    display_name = "Emoji Search"
    input_placeholder = "Search emojis..."
    icon = ICON_EMOJI

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._pinned_lock = threading.Lock()
        self._pinned: dict[str, str] = self._load_pinned()

    def _load_pinned(self) -> dict[str, str]:
        try:
            if os.path.isfile(_PINNED_FILE):
                with open(_PINNED_FILE, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {
                        str(emoji): str(name)
                        for emoji, name in cast(dict[object, object], data).items()
                        if isinstance(emoji, str) and emoji.strip() and isinstance(name, str)
                    }
        except Exception as e:
            logging.warning("Failed to load pinned emojis: %s", e)
        return {}

    def _save_pinned(self, snapshot: dict[str, str] | None = None):
        if snapshot is None:
            with self._pinned_lock:
                snapshot = dict(self._pinned)
        tmp_path: str | None = None
        try:
            parent = os.path.dirname(os.path.abspath(_PINNED_FILE))
            os.makedirs(parent, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".emoji_pins_", suffix=".tmp", dir=parent)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=2)
                f.flush()
            os.replace(tmp_path, _PINNED_FILE)
            tmp_path = None
        except Exception as e:
            logging.warning("Failed to save pinned emojis: %s", e)
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def pin_emoji(self, emoji: str, name: str):
        if not emoji:
            return
        with self._pinned_lock:
            self._pinned[emoji] = name or emoji
            snapshot = dict(self._pinned)
            self._save_pinned(snapshot)

    def unpin_emoji(self, emoji: str):
        if not emoji:
            return
        with self._pinned_lock:
            if emoji not in self._pinned:
                return
            self._pinned.pop(emoji, None)
            snapshot = dict(self._pinned)
            self._save_pinned(snapshot)

    def is_pinned(self, emoji: str) -> bool:
        if not emoji:
            return False
        with self._pinned_lock:
            return emoji in self._pinned

    def match(self, text: str) -> bool:
        text = text.strip()
        if self.prefix and text.startswith(self.prefix):
            return True
        return False

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        query = self.get_query_text(text).strip().lower()
        if not query:
            results: list[ProviderResult] = []
            with self._pinned_lock:
                pinned_items = list(self._pinned.items())[: self.max_results]
            for emoji_char, name in pinned_items:
                results.append(
                    ProviderResult(
                        title=name,
                        description="Pinned emoji - press Enter to copy",
                        icon_char=emoji_char,
                        provider=self.name,
                        action_data={"emoji": emoji_char, "name": name},
                        css_class="emoji-result",
                    )
                )
            results.append(
                ProviderResult(
                    title="Emoji Search",
                    description="Type a name to search emojis - e.g. smile, heart, fire",
                    icon_path=ICON_EMOJI,
                    provider=self.name,
                )
            )
            return results

        emojis = _load_emoji_data()
        if not emojis:
            return [
                ProviderResult(
                    title="Emoji data not available",
                    description="The emoji.json data file could not be loaded",
                    icon_path=ICON_EMOJI,
                    provider=self.name,
                )
            ]

        with self._pinned_lock:
            pinned_keys = frozenset(self._pinned)
        pinned_results: list[ProviderResult] = []
        regular_results: list[ProviderResult] = []
        limit = self.max_results
        for entry in emojis:
            if self._matches(query, entry):
                emoji_char = entry.get("emoji", "")
                name = entry.get("name", "")
                group = entry.get("group", "")
                pinned = emoji_char in pinned_keys
                result = ProviderResult(
                    title=name,
                    description=f"{group}{' - pinned' if pinned else ''} - press Enter to copy",
                    icon_char=emoji_char,
                    provider=self.name,
                    action_data={"emoji": emoji_char, "name": name, "pinned": pinned},
                    css_class="emoji-result",
                )
                if pinned:
                    pinned_results.append(result)
                else:
                    regular_results.append(result)
                    if len(regular_results) >= limit:
                        break
        return (pinned_results + regular_results)[:limit]

    @staticmethod
    def _matches(query: str, entry: dict[str, Any]) -> bool:
        name = entry.get("name", "").lower()
        aliases = entry.get("aliases", [])
        tags = entry.get("tags", [])
        if query in name:
            return True
        for alias in aliases:
            if query in alias.lower():
                return True
        for tag in tags:
            if query in tag.lower():
                return True
        return False

    def execute(self, result: ProviderResult) -> bool:
        emoji = result.action_data.get("emoji", "")
        if emoji:
            clipboard = QGuiApplication.clipboard()
            if clipboard:
                clipboard.setText(emoji)
        return True

    def get_context_menu_actions(self, result: ProviderResult) -> list[ProviderMenuAction]:
        emoji = result.action_data.get("emoji", "")
        if not emoji:
            return []
        pinned = self.is_pinned(emoji)
        return [
            ProviderMenuAction(id="copy", label="Copy"),
            ProviderMenuAction(id="toggle_pin", label="Unpin emoji" if pinned else "Pin emoji"),
        ]

    def execute_context_menu_action(self, action_id: str, result: ProviderResult) -> ProviderMenuActionResult:
        emoji = result.action_data.get("emoji", "")
        name = result.action_data.get("name", result.title)
        if not emoji:
            return ProviderMenuActionResult()

        if action_id == "copy":
            clipboard = QGuiApplication.clipboard()
            if clipboard:
                clipboard.setText(emoji)
            return ProviderMenuActionResult()

        if action_id == "toggle_pin":
            with self._pinned_lock:
                if emoji in self._pinned:
                    self._pinned.pop(emoji, None)
                else:
                    self._pinned[emoji] = name or emoji
                snapshot = dict(self._pinned)
                self._save_pinned(snapshot)
            return ProviderMenuActionResult(refresh_results=True)

        return ProviderMenuActionResult()
