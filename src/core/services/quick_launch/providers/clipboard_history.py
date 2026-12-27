import io
import logging
import threading
import time
from threading import Event
from typing import Any

from core.services.quick_launch.base_provider import (
    BaseProvider,
    ProviderMenuAction,
    ProviderMenuActionResult,
    ProviderResult,
)
from core.services.quick_launch.providers.resources.icons import (
    ICON_CLEAR,
    ICON_CLIPBOARD,
    ICON_CLIPBOARD_IMAGE,
    ICON_CLIPBOARD_TEXT,
    ICON_WARNING,
)
from core.utils.shell_utils import shell_open

_HISTORY_TIMEOUT = 5.0

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    from winrt.windows.applicationmodel.datatransfer import (
        Clipboard,
        ClipboardHistoryItemsResultStatus,
    )
except Exception:
    Clipboard = None
    ClipboardHistoryItemsResultStatus = None

try:
    from winrt.windows.storage.streams import Buffer, InputStreamOptions
except Exception:
    Buffer = None
    InputStreamOptions = None


class ClipboardHistoryProvider(BaseProvider):
    """Browse and restore Windows Clipboard History entries."""

    name = "clipboard_history"
    display_name = "Clipboard History"
    input_placeholder = "Search clipboard history..."
    icon = ICON_CLIPBOARD

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        cfg = config or {}
        self._max_items: int = max(1, int(cfg.get("max_items", 30)))
        self._lock = threading.Lock()
        self._generation = 0
        self._history_items: dict[str, Any] = {}
        self._cached_status: str | None = None
        self._cached_entries: list[dict[str, Any]] | None = None

    def on_deactivate(self) -> None:
        with self._lock:
            self._generation += 1
            self._cached_status = None
            self._cached_entries = None
            self._history_items = {}

    @staticmethod
    def _trim(value: str, max_chars: int = 120) -> str:
        value = " ".join(value.splitlines()).strip()
        return value if len(value) <= max_chars else value[: max_chars - 1] + "..."

    @staticmethod
    def _format_time(timestamp: Any, fmt: str = "%m/%d/%Y %I:%M %p") -> str:
        try:
            dt = timestamp.datetime if hasattr(timestamp, "datetime") else timestamp
            return dt.strftime(fmt) if hasattr(dt, "strftime") else ""
        except Exception:
            return ""

    @staticmethod
    def _text_stats(text: str) -> tuple[int, int, int]:
        """Return (chars, words, lines) for a text string."""
        chars = len(text)
        words = len(text.split())
        lines = text.count("\n") + 1
        return chars, words, lines

    @staticmethod
    def _format_bytes(size: int) -> str:
        if size < 1024:
            return f"{size} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size / (1024 * 1024):.1f} MB"

    @staticmethod
    def _get_formats(content: Any) -> list[str]:
        try:
            return list(content.available_formats)
        except Exception:
            return []

    @staticmethod
    def _read_stream_bytes(stream_ref: Any) -> bytes:
        if Buffer is None or InputStreamOptions is None:
            return b""
        stream = stream_ref.open_read_async().get()
        try:
            buf = Buffer(stream.size)
            stream.read_async(buf, buf.capacity, InputStreamOptions.READ_AHEAD).get()
            return bytes(buf)
        finally:
            stream.close()

    def _read_image_bytes(self, stream_ref: Any) -> tuple[bytes, tuple[int, int]]:
        """Read bitmap stream into memory. Returns (raw_bytes, (w, h))."""
        try:
            blob = self._read_stream_bytes(stream_ref)
            if not blob:
                return b"", (0, 0)
            if Image is not None:
                with Image.open(io.BytesIO(blob)) as img:
                    return blob, img.size
            return blob, (0, 0)
        except Exception as exc:
            logging.warning("Clipboard image read failed: %s", exc)
            return b"", (0, 0)

    @staticmethod
    def _get_history_items_mta():
        """Call the blocking WinRT API from an MTA thread to avoid STA restriction."""
        if Clipboard is None:
            raise RuntimeError("Clipboard history API unavailable")
        return Clipboard.get_history_items_async().get()

    def _load_history(self, cancel_event: Event | None = None) -> tuple[str, list[dict[str, Any]]]:
        if Clipboard is None or ClipboardHistoryItemsResultStatus is None:
            return "unavailable", []

        if cancel_event and cancel_event.is_set():
            return "cancelled", []

        with self._lock:
            gen = self._generation

        done = threading.Event()
        holder: dict[str, Any] = {}

        def _fetch() -> None:
            try:
                holder["result"] = self._get_history_items_mta()
            except BaseException as exc:
                holder["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=_fetch, name="clipboard-history-mta", daemon=True)
        thread.start()
        deadline = time.monotonic() + _HISTORY_TIMEOUT
        while not done.is_set():
            if cancel_event and cancel_event.is_set():
                return "cancelled", []
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logging.warning("Clipboard history query timed out")
                return "error", []
            done.wait(timeout=min(0.05, remaining))
        if "error" in holder:
            logging.warning("Clipboard history query failed: %s", holder["error"])
            return "error", []
        result = holder["result"]

        if cancel_event and cancel_event.is_set():
            return "cancelled", []

        status = result.status
        if status == ClipboardHistoryItemsResultStatus.ACCESS_DENIED:
            return "denied", []
        if status == ClipboardHistoryItemsResultStatus.CLIPBOARD_HISTORY_DISABLED:
            return "disabled", []
        if status != ClipboardHistoryItemsResultStatus.SUCCESS:
            return "error", []

        new_history_items: dict[str, Any] = {}
        entries: list[dict[str, Any]] = []

        for item in list(result.items)[: self._max_items]:
            if cancel_event and cancel_event.is_set():
                return "cancelled", []
            item_id = str(item.id)
            content = item.content
            ts_full = self._format_time(item.timestamp)
            ts_short = self._format_time(item.timestamp, "%I:%M %p")
            formats = self._get_formats(content)
            entry: dict[str, Any] = {"id": item_id, "timestamp": ts_short}
            new_history_items[item_id] = item

            # Text
            if "Text" in formats:
                try:
                    text = content.get_text_async().get()
                    if cancel_event and cancel_event.is_set():
                        return "cancelled", []
                    if text:
                        chars, words, lines = self._text_stats(text)
                        full_text = text.strip()
                        if len(full_text) > 1500:
                            full_text = full_text[:1499] + "..."
                        stats = f"{words} words, {chars} chars, {lines} lines"
                        has_html = "HTML Format" in formats
                        fmt_label = "Rich Text" if has_html else "Plain Text"
                        entry.update(
                            kind="text",
                            title=self._trim(text, 90),
                            description=f"{fmt_label} - {words} words",
                            icon=ICON_CLIPBOARD_TEXT,
                            preview={
                                "kind": "text",
                                "title": f"{fmt_label} - {stats}",
                                "subtitle": f"{ts_full}\nFormats: {', '.join(formats)}",
                                "text": full_text,
                            },
                        )
                        entries.append(entry)
                        continue
                except Exception:
                    pass

            # Image
            if "Bitmap" in formats:
                try:
                    if cancel_event and cancel_event.is_set():
                        return "cancelled", []
                    stream_ref = content.get_bitmap_async().get()
                    if stream_ref:
                        blob, (w, h) = self._read_image_bytes(stream_ref)
                        if cancel_event and cancel_event.is_set():
                            return "cancelled", []
                        dim = f"{w}x{h}" if w and h else "Unknown"
                        size_label = f" - {self._format_bytes(len(blob))}" if blob else ""
                        entry.update(
                            kind="image",
                            title=f"Image - {dim}",
                            description=f"Bitmap{size_label}",
                            icon=ICON_CLIPBOARD_IMAGE,
                            preview={
                                "kind": "image",
                                "title": f"Image - {dim}{size_label}",
                                "subtitle": f"{ts_full}\nDimension: {dim}\nFormats: {', '.join(formats)}",
                                "image_data": blob,
                            },
                        )
                        entries.append(entry)
                        continue
                except Exception:
                    pass

            # Unknown format
            entry.update(
                kind="unknown",
                title="Clipboard item",
                description="Unsupported format",
                icon=ICON_CLIPBOARD,
                preview={},
            )
            entries.append(entry)

        if cancel_event and cancel_event.is_set():
            return "cancelled", []

        with self._lock:
            if gen != self._generation:
                return "cancelled", []
            self._history_items = new_history_items
            self._cached_status = "success"
            self._cached_entries = list(entries)

        return "success", entries

    def _status_result(self, status: str) -> list[ProviderResult]:
        messages = {
            "disabled": (
                "Clipboard history is disabled",
                "Open Settings > System > Clipboard to enable",
                "Press Enter to open Windows Clipboard settings.",
            ),
            "denied": (
                "Clipboard access denied",
                "Try again while YASB is focused",
                "Windows denied clipboard history access in this context.",
            ),
            "unavailable": (
                "Clipboard API unavailable",
                "WinRT DataTransfer package missing or unsupported OS",
                "The WinRT clipboard API is not available.",
            ),
        }
        title, desc, _ = messages.get(
            status,
            (
                "Unable to read clipboard history",
                "Try again in a moment",
                "",
            ),
        )
        result = ProviderResult(
            title=title,
            description=desc,
            icon_path=ICON_WARNING,
            provider=self.name,
        )
        if status == "disabled":
            result.action_data = {"action": "open_settings"}
        return [result]

    def _clear_results(self) -> list[ProviderResult]:
        return [
            ProviderResult(
                title="Clear clipboard history",
                description="Delete all saved history items",
                icon_path=ICON_CLEAR,
                provider=self.name,
                action_data={"action": "clear_history"},
            )
        ]

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        query = self.get_query_text(text).strip()
        query_lower = query.lower()

        # Clear commands
        if query_lower in {"clear", "clear all", "clear history"}:
            return self._clear_results()

        # Use per-popup session cache if already loaded, otherwise load once
        with self._lock:
            cached_status = self._cached_status
            cached_entries = list(self._cached_entries) if self._cached_entries is not None else None

        if cached_status == "success" and cached_entries is not None:
            status, items = cached_status, cached_entries
        else:
            status, items = self._load_history(cancel_event=cancel_event)
            if status == "cancelled":
                return []

        if status != "success":
            return self._status_result(status)

        if not items:
            return [
                ProviderResult(
                    title="Clipboard history is empty",
                    description="Copy something to start",
                    icon_path=ICON_CLIPBOARD,
                    provider=self.name,
                )
            ]

        # Filter by query
        results: list[ProviderResult] = []
        for entry in items:
            if cancel_event and cancel_event.is_set():
                return []
            title = entry["title"]
            desc = entry["description"]
            if query_lower and query_lower not in f"{title} {desc}".lower():
                continue
            ts = entry.get("timestamp")
            time_part = f" · {ts}" if ts else ""
            results.append(
                ProviderResult(
                    title=title,
                    description=f"{desc}{time_part}",
                    icon_path=entry.get("icon", ICON_CLIPBOARD),
                    provider=self.name,
                    id=entry["id"],
                    preview=entry.get("preview", {}),
                    action_data={"action": "restore", "item_id": entry["id"]},
                )
            )

        if not results:
            return [
                ProviderResult(
                    title="No clipboard matches",
                    description="Try a different search term",
                    icon_path=ICON_CLIPBOARD,
                    provider=self.name,
                )
            ]

        # Append clear action when showing unfiltered list
        if not query:
            clear = self._clear_results()
            results = results[: self.max_results - len(clear)] + clear

        return results

    def execute(self, result: ProviderResult) -> bool:
        if Clipboard is None:
            return False

        action = result.action_data.get("action")
        try:
            if action == "clear_history":
                Clipboard.clear_history()
                with self._lock:
                    self._generation += 1
                    self._history_items = {}
                    self._cached_status = None
                    self._cached_entries = None
                return False

            if action == "open_settings":
                shell_open("ms-settings:clipboard")
                return True

            if action == "restore":
                item_id = str(result.action_data.get("item_id", ""))
                with self._lock:
                    item = self._history_items.get(item_id)
                if item:
                    Clipboard.set_history_item_as_content(item)
                    return True
        except Exception as exc:
            logging.warning("Clipboard execute failed: %s", exc)
            return False

        return False

    def get_context_menu_actions(self, result: ProviderResult) -> list[ProviderMenuAction]:
        action = result.action_data.get("action")
        if action != "restore":
            return []
        actions = [ProviderMenuAction(id="copy", label="Copy to clipboard")]
        if Clipboard is not None:
            actions.append(ProviderMenuAction(id="delete", label="Delete from history", separator_before=True))
        return actions

    def execute_context_menu_action(self, action_id: str, result: ProviderResult) -> ProviderMenuActionResult:
        item_id = str(result.action_data.get("item_id", ""))

        if action_id == "copy":
            with self._lock:
                item = self._history_items.get(item_id)
            if item and Clipboard is not None:
                try:
                    Clipboard.set_history_item_as_content(item)
                except Exception as exc:
                    logging.warning("Clipboard copy failed: %s", exc)
            return ProviderMenuActionResult(close_popup=True)

        if action_id == "delete":
            with self._lock:
                item = self._history_items.pop(item_id, None)
                self._generation += 1
                self._cached_status = None
                self._cached_entries = None
            if item and Clipboard is not None:
                try:
                    Clipboard.delete_item_from_history(item)
                except Exception as exc:
                    logging.warning("Clipboard delete failed: %s", exc)
            return ProviderMenuActionResult(refresh_results=True)

        return ProviderMenuActionResult()
