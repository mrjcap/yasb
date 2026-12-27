import contextlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from pathlib import Path
from threading import Event
from typing import Any

from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.services.quick_launch.providers.resources.icons import ICON_BOOKMARK
from core.utils.shell_utils import shell_open

# Chromium-based browser data dirs relative to %LOCALAPPDATA%
_CHROMIUM_PATHS: dict[str, str] = {
    "chrome": os.path.join("Google", "Chrome", "User Data"),
    "edge": os.path.join("Microsoft", "Edge", "User Data"),
    "brave": os.path.join("BraveSoftware", "Brave-Browser", "User Data"),
    "vivaldi": os.path.join("Vivaldi", "Application", "User Data"),
    "chromium": os.path.join("Chromium", "User Data"),
}

# Firefox-based browser profile dirs relative to %APPDATA%
_FIREFOX_PATHS: dict[str, str] = {
    "firefox": os.path.join("Mozilla", "Firefox", "Profiles"),
    "zen": os.path.join("zen", "Profiles"),
}


class BookmarksProvider(BaseProvider):
    """Search and open browser bookmarks."""

    name = "bookmarks"
    display_name = "Browser Bookmarks"
    input_placeholder = "Search bookmarks..."
    icon = ICON_BOOKMARK

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._lock = threading.Lock()
        self._bookmarks: list[dict[str, Any]] = []
        self._last_mtime: dict[str, tuple[float, float]] = {}
        self._loaded = False

    def _get_sources(self) -> list[tuple[str, str]]:
        """Return [(browser_name, filepath), ...] for bookmark files."""
        browser = self.config.get("browser", "all")

        if browser == "all":
            return self._get_all_sources()

        local = os.environ.get("LOCALAPPDATA", "")

        ff_rel = _FIREFOX_PATHS.get(browser)
        if ff_rel:
            return self._get_firefox_sources(browser, ff_rel)

        rel = _CHROMIUM_PATHS.get(browser)
        if rel:
            profile = self.config.get("profile", "Default")
            bf = os.path.join(local, rel, profile, "Bookmarks")
            if os.path.isfile(bf):
                return [(browser, bf)]
        return []

    def _get_all_sources(self) -> list[tuple[str, str]]:
        """Collect bookmark files from every supported browser found."""
        local = os.environ.get("LOCALAPPDATA", "")
        sources: list[tuple[str, str]] = []

        for browser_name, rel in _CHROMIUM_PATHS.items():
            bf = os.path.join(local, rel, "Default", "Bookmarks")
            if os.path.isfile(bf):
                sources.append((browser_name, bf))

        for name, rel in _FIREFOX_PATHS.items():
            sources.extend(self._get_firefox_sources(name, rel))
        return sources

    @staticmethod
    def _get_firefox_sources(browser_name: str, rel: str) -> list[tuple[str, str]]:
        appdata = os.environ.get("APPDATA", "")
        root = os.path.join(appdata, rel)
        sources: list[tuple[str, str]] = []
        if os.path.isdir(root):
            for p in os.listdir(root):
                db = os.path.join(root, p, "places.sqlite")
                if os.path.isfile(db):
                    sources.append((browser_name, db))
        return sources

    @staticmethod
    def _source_mtime(fpath: str) -> tuple[float, float]:
        main_mtime = os.path.getmtime(fpath)
        wal_path = fpath + "-wal"
        try:
            wal_mtime = os.path.getmtime(wal_path)
        except OSError:
            wal_mtime = 0.0
        return (main_mtime, wal_mtime)

    def _needs_reload(self, sources: list[tuple[str, str]]) -> bool:
        if not self._loaded:
            return True
        current_paths = {fpath for _, fpath in sources}
        if current_paths != set(self._last_mtime.keys()):
            return True
        for _, fpath in sources:
            try:
                if self._source_mtime(fpath) != self._last_mtime.get(fpath):
                    return True
            except OSError:
                return True
        return False

    def _load_bookmarks(self, cancel_event: Event | None = None) -> bool:
        if cancel_event and cancel_event.is_set():
            return False

        sources = self._get_sources()
        with self._lock:
            if not self._needs_reload(sources):
                return True

        bookmarks: list[dict[str, Any]] = []
        new_mtimes: dict[str, tuple[float, float]] = {}
        all_ok = True
        for browser_name, fpath in sources:
            if cancel_event and cancel_event.is_set():
                return False
            try:
                mtime = self._source_mtime(fpath)
            except OSError:
                all_ok = False
                continue

            if browser_name in _FIREFOX_PATHS:
                ok, parsed = self._parse_firefox(fpath, cancel_event=cancel_event)
            else:
                ok, parsed = self._parse_chromium(fpath)

            if cancel_event and cancel_event.is_set():
                return False

            if ok:
                for bm in parsed:
                    bm["browser"] = browser_name
                bookmarks.extend(parsed)
                new_mtimes[fpath] = mtime
            else:
                all_ok = False

        if cancel_event and cancel_event.is_set():
            return False

        with self._lock:
            self._bookmarks = bookmarks
            self._last_mtime = new_mtimes
            self._loaded = all_ok
        return True

    def _parse_chromium(self, filepath: str) -> tuple[bool, list[dict[str, Any]]]:
        results: list[dict[str, Any]] = []
        try:
            with open(filepath, encoding="utf-8") as fh:
                data = json.load(fh)
            for root_name in ("bookmark_bar", "other", "synced"):
                node = data.get("roots", {}).get(root_name)
                if node:
                    self._walk_node(node, results, "")
            return True, results
        except Exception as e:
            logging.warning("Bookmarks: chromium parse error: %s", e)
            return False, []

    def _walk_node(self, node: dict[str, Any], out: list[dict[str, Any]], folder: str) -> None:
        ntype = node.get("type")
        if ntype == "url":
            out.append(
                {
                    "title": node.get("name", ""),
                    "url": node.get("url", ""),
                    "folder": folder,
                }
            )
        elif ntype == "folder":
            name = node.get("name", "")
            sub = f"{folder}/{name}" if folder else name
            for child in node.get("children", []):
                self._walk_node(child, out, sub)

    def _query_firefox_sqlite(
        self, sqlite_path: str, cancel_event: Event | None = None
    ) -> list[tuple[str | None, str]]:
        uri = Path(os.path.abspath(sqlite_path)).as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
            if cancel_event is not None:
                conn.set_progress_handler(lambda: 1 if cancel_event.is_set() else 0, 100)
            return conn.execute(
                "SELECT b.title, p.url "
                "FROM moz_bookmarks b JOIN moz_places p ON b.fk = p.id "
                "WHERE b.type = 1 AND p.url NOT LIKE 'place:%'"
            ).fetchall()

    def _parse_firefox(self, db_path: str, cancel_event: Event | None = None) -> tuple[bool, list[dict[str, Any]]]:
        if cancel_event and cancel_event.is_set():
            return False, []
        results: list[dict[str, Any]] = []
        rows: list[tuple[str | None, str]] | None = None
        # Try direct read-only SQLite first (WAL supports concurrent readers without copying 100 MB+ places.sqlite).
        try:
            rows = self._query_firefox_sqlite(db_path, cancel_event=cancel_event)
        except sqlite3.OperationalError:
            rows = None
        except Exception as e:
            if not (cancel_event and cancel_event.is_set()):
                logging.warning("Bookmarks: firefox parse error: %s", e)
            return False, []

        if cancel_event and cancel_event.is_set():
            return False, []

        tmp: str | None = None
        if rows is None:
            try:
                fd, tmp = tempfile.mkstemp(suffix=".sqlite", prefix="yasb_ff_bm_")
                os.close(fd)
                shutil.copy2(db_path, tmp)
                for suffix in ("-wal", "-shm"):
                    companion = db_path + suffix
                    if os.path.isfile(companion):
                        try:
                            shutil.copy2(companion, tmp + suffix)
                        except OSError:
                            pass
                if cancel_event and cancel_event.is_set():
                    return False, []
                rows = self._query_firefox_sqlite(tmp, cancel_event=cancel_event)
            except Exception as e:
                if not (cancel_event and cancel_event.is_set()):
                    logging.warning("Bookmarks: firefox parse error: %s", e)
                return False, []
            finally:
                if tmp:
                    for suffix in ("", "-shm", "-wal"):
                        try:
                            os.remove(tmp + suffix)
                        except OSError:
                            pass

        if cancel_event and cancel_event.is_set():
            return False, []
        for title, url in rows:
            results.append({"title": title or url, "url": url, "folder": ""})
        return True, results

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        query = self.get_query_text(text)
        if not self._load_bookmarks(cancel_event=cancel_event):
            return []

        with self._lock:
            bookmarks = list(self._bookmarks)

        if not bookmarks:
            return [
                ProviderResult(
                    title="No bookmarks found",
                    description="Check browser setting in Quick Launch config",
                    icon_path=ICON_BOOKMARK,
                    provider=self.name,
                )
            ]

        if not query:
            return [self._to_result(bm) for bm in bookmarks[:50]]

        ql = query.lower()
        matches: list[dict[str, Any]] = []
        for bm in bookmarks:
            if cancel_event and cancel_event.is_set():
                return []
            if (
                ql in (bm.get("title") or "").lower()
                or ql in (bm.get("url") or "").lower()
                or ql in (bm.get("folder") or "").lower()
            ):
                matches.append(bm)

        if not matches:
            return [
                ProviderResult(
                    title=f"No bookmarks matching {query}",
                    description="Try a different search",
                    icon_path=ICON_BOOKMARK,
                    provider=self.name,
                )
            ]

        return [self._to_result(bm) for bm in matches]

    def _to_result(self, bm: dict[str, Any]) -> ProviderResult:
        title = bm.get("title") or bm.get("url", "")
        url = bm.get("url", "")
        folder = bm.get("folder", "")
        browser = bm.get("browser", "")
        parts: list[str] = []
        if browser:
            parts.append(browser.capitalize())
        if folder:
            parts.append(folder)
        parts.append(url)
        desc = "  \u2022  ".join(parts)
        return ProviderResult(
            title=title,
            description=desc,
            icon_path=ICON_BOOKMARK,
            provider=self.name,
            action_data={"url": url},
        )

    def execute(self, result: ProviderResult) -> bool:
        url = result.action_data.get("url", "")
        if url:
            shell_open(url)
        return True
