"""Shortcut discovery helpers for the taskbar pin manager."""

import os
import re
import threading
import time
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

from core.utils.win32.aumid import get_aumid_from_shortcut
from core.utils.win32.bindings.ole32 import CoInitialize, CoUninitialize
from core.utils.win32.bindings.shell32 import read_shortcut

_DEFAULT_READ_SHORTCUT = read_shortcut
_DEFAULT_GET_AUMID = get_aumid_from_shortcut
_INDEX_TTL_S = 2.0


class _StartMenuIndex:
    """Lazy, mtime-validated Start Menu shortcut index for O(1) positive and negative lookups."""

    def __init__(self, roots: tuple[Path, ...], root_mtimes: tuple[int, ...], checked_at: float) -> None:
        self.roots = roots
        self.root_mtimes = root_mtimes
        self.checked_at = checked_at
        self._lnk_files: tuple[Path, ...] | None = None
        self._by_stem: dict[str, tuple[str, str]] | None = None
        self._by_aumid: dict[str, tuple[str, str]] | None = None
        self._by_target: dict[str, list[tuple[str, str, str]]] | None = None
        self._by_lower_stem: dict[str, list[tuple[str, str]]] | None = None

    def lnk_files(self) -> tuple[Path, ...]:
        if self._lnk_files is None:
            found: list[Path] = []
            for base_path in self.roots:
                if not base_path.exists():
                    continue
                try:
                    found.extend(base_path.rglob("*.lnk"))
                except Exception:
                    continue
            self._lnk_files = tuple(found)
        return self._lnk_files

    def by_stem(self) -> dict[str, tuple[str, str]]:
        if self._by_stem is None:
            mapping: dict[str, tuple[str, str]] = {}
            for shortcut_file in self.lnk_files():
                stem = canonical_display_key(shortcut_file.stem)
                if stem and stem not in mapping:
                    mapping[stem] = (str(shortcut_file), shortcut_file.stem)
            self._by_stem = mapping
        return self._by_stem

    def by_aumid(self) -> dict[str, tuple[str, str]]:
        if self._by_aumid is None:
            mapping: dict[str, tuple[str, str]] = {}
            hr = CoInitialize()
            try:
                for lnk_file in self.lnk_files():
                    try:
                        shortcut_aumid = get_aumid_from_shortcut(str(lnk_file))
                        if shortcut_aumid and shortcut_aumid not in mapping:
                            mapping[shortcut_aumid] = (str(lnk_file), lnk_file.stem)
                    except Exception:
                        continue
            finally:
                if hr >= 0:
                    CoUninitialize()
            self._by_aumid = mapping
        return self._by_aumid

    def by_target(self) -> tuple[dict[str, list[tuple[str, str, str]]], dict[str, list[tuple[str, str]]]]:
        if self._by_target is None or self._by_lower_stem is None:
            target_map: dict[str, list[tuple[str, str, str]]] = {}
            stem_map: dict[str, list[tuple[str, str]]] = {}
            hr = CoInitialize()
            try:
                for lnk_file in self.lnk_files():
                    try:
                        shortcut = read_shortcut(str(lnk_file))
                        target = shortcut.target if shortcut else ""
                        if not target:
                            continue
                        norm_target = normalize_path(target)
                        lnk_str = str(lnk_file)
                        shortcut_name = lnk_file.stem
                        lower_name = shortcut_name.lower()
                        target_map.setdefault(norm_target, []).append((lnk_str, shortcut_name, lower_name))
                        stem_map.setdefault(lower_name, []).append((lnk_str, shortcut_name))
                    except Exception:
                        continue
            finally:
                if hr >= 0:
                    CoUninitialize()
            self._by_target = target_map
            self._by_lower_stem = stem_map
        return self._by_target, self._by_lower_stem


_index_lock = threading.Lock()
_cached_index: _StartMenuIndex | None = None
_cached_index_fns: tuple[object, object] | None = None


def _roots_mtime_signature(roots: tuple[Path, ...]) -> tuple[int, ...]:
    mtimes: list[int] = []
    for root in roots:
        try:
            mtimes.append(os.stat(root).st_mtime_ns)
        except OSError:
            mtimes.append(-1)
    return tuple(mtimes)


def _get_start_menu_index() -> _StartMenuIndex:
    global _cached_index, _cached_index_fns
    roots = _start_menu_search_roots()
    fns = (read_shortcut, get_aumid_from_shortcut)
    now = time.monotonic()
    with _index_lock:
        idx = _cached_index
        if idx is not None and _cached_index_fns == fns and idx.roots == roots:
            if now - idx.checked_at < _INDEX_TTL_S:
                # Re-stat the 2 root folders (~15 us) so newly added files invalidate immediately.
                mtimes = _roots_mtime_signature(roots)
                if mtimes == idx.root_mtimes:
                    return idx
            else:
                mtimes = _roots_mtime_signature(roots)
                if mtimes == idx.root_mtimes:
                    idx.checked_at = now
                    return idx
        else:
            mtimes = _roots_mtime_signature(roots)
        idx = _StartMenuIndex(roots, mtimes, now)
        _cached_index = idx
        _cached_index_fns = fns
        return idx


def clear_shortcut_index() -> None:
    """Clear the cached Start Menu shortcut index."""
    global _cached_index, _cached_index_fns
    with _index_lock:
        _cached_index = None
        _cached_index_fns = None


@lru_cache(maxsize=1)
def _start_menu_search_roots() -> tuple[Path, ...]:
    """Locate the Start Menu program directories we should scan."""

    roots: list[Path] = []
    for env_var in ("APPDATA", "PROGRAMDATA"):
        base_dir = os.environ.get(env_var)
        if not base_dir:
            continue
        base_path = Path(base_dir) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if base_path.exists():
            roots.append(base_path)
    return tuple(roots)


def normalize_path(path_str: str) -> str:
    """Return a case-insensitive path suitable for cache keys."""

    try:
        return os.path.normcase(str(Path(path_str).resolve()))
    except Exception:
        return os.path.normcase(os.path.abspath(path_str))


def normalized_targets(exe_path: str | None) -> list[str]:
    """
    Produce path variants for versioned apps (Electron, Scoop, etc).
    """

    if not exe_path:
        return []

    try:
        path_obj = Path(exe_path)
        parent = path_obj.parent
        normalized = normalize_path(exe_path)

        # Electron apps: ...\\app-1.2.3\\app.exe -> ...\\appname\\app.exe
        if parent.name.lower().startswith("app-"):
            grandparent = parent.parent
            stable_path = grandparent / path_obj.name
            normalized_stable = os.path.normcase(str(stable_path))
            return [normalized, normalized_stable]

        # Scoop apps: ...\\scoop\\apps\\appname\\1.2.3.4\\app.exe -> ...\\appname\\current\\app.exe
        grandparent = parent.parent
        if grandparent and re.match(r"^\d+[\d.]*$", parent.name):
            path_str_lower = str(path_obj).lower()
            if "\\scoop\\apps\\" in path_str_lower or "/scoop/apps/" in path_str_lower:
                stable_path = grandparent / "current" / path_obj.name
                normalized_stable = os.path.normcase(str(stable_path))
                return [normalized, normalized_stable]

        return [normalized]

    except Exception:
        return [normalize_path(exe_path)]


def canonical_display_key(name: str | None) -> str | None:
    """Canonicalise a display string for reliable comparison."""

    if not name:
        return None
    value = name.strip().lower()
    if not value:
        return None
    value = value.replace("-", " ").replace("_", " ")
    value = re.sub(r"\s+", " ", value)
    return value


def extract_appname_from_cmdline(command_line: str | None) -> str | None:
    """Extract an AppName token from a command line if present."""

    if not command_line:
        return None

    match = re.search(r"AppName=(?:\"([^\"]+)\"|([^\s].*?))(?=\s[-/]|$)", command_line)
    if not match:
        return None

    value = match.group(1) or match.group(2)
    if not value:
        return None
    return value.strip()


def extract_title_from_cmdline(command_line: str | None) -> str | None:
    """Extract a title hint from command line arguments."""

    if not command_line:
        return None

    patterns = [
        r"(?:--title\s+|--title=)(?:\"([^\"]+)\"|([^\s].*?))(?:\s[-/]|$)",
        r"(?:-title\s+)(?:\"([^\"]+)\"|([^\s].*?))(?:\s[-/]|$)",
        r"Title=(?:\"([^\"]+)\"|([^\s].*?))(?:\s[-/]|$)",
    ]

    for pattern in patterns:
        match = re.search(pattern, command_line, re.IGNORECASE)
        if match:
            value = match.group(1) or match.group(2)
            if value:
                return value.strip()
    return None


def find_shortcut_by_name(
    candidate_names: Iterable[str | None],
    *,
    shortcut_name_cache: dict[str, str],
) -> tuple[str, str] | None:
    """Find a Start Menu shortcut whose filename matches any candidate name."""

    normalized: list[str] = []
    for name in candidate_names:
        canonical = canonical_display_key(name)
        if canonical:
            normalized.append(canonical)

    if not normalized:
        return None

    # Check cached entries first
    for name in normalized:
        cached_path = shortcut_name_cache.get(name)
        if cached_path and os.path.exists(cached_path):
            return cached_path, Path(cached_path).stem
        if cached_path and not os.path.exists(cached_path):
            shortcut_name_cache.pop(name, None)

    by_stem = _get_start_menu_index().by_stem()
    for name in normalized:
        hit = by_stem.get(name)
        if hit is not None and os.path.exists(hit[0]):
            shortcut_name_cache[name] = hit[0]
            return hit

    return None


def find_shortcut_by_aumid(aumid: str) -> tuple[str, str] | None:
    """
    Find a shortcut in Start Menu that has the specified AUMID embedded.
    This is the same method Windows uses for taskbar pinning.

    Args:
        aumid: The AppUserModelID to search for

    Returns:
        Tuple of (shortcut_path, shortcut_name) if found, None otherwise
    """
    if not aumid:
        return None

    hit = _get_start_menu_index().by_aumid().get(aumid)
    if hit is not None and os.path.exists(hit[0]):
        return hit
    return None


def find_app_shortcut(
    exe_path: str,
    *,
    candidate_names: Iterable[str | None],
    shortcut_cache: dict[str, str],
) -> tuple[str, str] | None:
    """Find a shortcut that targets the provided executable."""

    if not exe_path:
        return None

    try:
        if Path(exe_path).name.lower() == "explorer.exe":
            return None
    except Exception:
        if os.path.basename(exe_path).lower() == "explorer.exe":
            return None

    target_variants = normalized_targets(exe_path)
    if not target_variants:
        return None

    # Check cache first to avoid repeated filesystem scans
    for key in target_variants:
        cached_shortcut_path = shortcut_cache.get(key)
        if cached_shortcut_path:
            if os.path.exists(cached_shortcut_path):
                return cached_shortcut_path, Path(cached_shortcut_path).stem
            shortcut_cache.pop(key, None)

    best_match_path: str | None = None
    best_match_name: str | None = None
    best_score = -1
    candidate_terms = [c.lower() for c in candidate_names if c]

    exe_name = Path(exe_path).stem.lower()
    target_map, stem_map = _get_start_menu_index().by_target()

    seen_paths: set[str] = set()
    candidates: list[tuple[str, str, str]] = []
    for variant in target_variants:
        for entry in target_map.get(variant, ()):
            if entry[0] not in seen_paths:
                seen_paths.add(entry[0])
                candidates.append(entry)
    for lnk_str, shortcut_name in stem_map.get(exe_name, ()):
        if lnk_str not in seen_paths:
            seen_paths.add(lnk_str)
            candidates.append((lnk_str, shortcut_name, exe_name))

    for lnk_str, shortcut_name, lower_name in candidates:
        if not os.path.exists(lnk_str):
            continue
        score = 0
        for idx, term in enumerate(candidate_terms):
            if lower_name == term:
                score = max(score, 100 - idx * 10)
            elif term and term in lower_name:
                score = max(score, 70 - idx * 10)

        if best_match_path is None or score > best_score:
            best_match_path = lnk_str
            best_match_name = shortcut_name
            best_score = score
        if best_score >= 100:
            break

    if best_match_path is not None and best_match_name is not None:
        for key in target_variants:
            shortcut_cache[key] = best_match_path
        return best_match_path, best_match_name

    return None
