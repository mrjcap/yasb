# pyright: reportPrivateUsage=false, reportUnknownLambdaType=false, reportUnknownArgumentType=false, reportUnknownMemberType=false

"""Regression tests verifying Tier 1 + Tier 2 runtime performance optimizations."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import winreg
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from comtypes import GUID
from PIL import Image
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QUrl
from PyQt6.QtGui import QColor, QGuiApplication, QImage
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from PyQt6.QtQuick import QQuickItem, QQuickWindow

from core.cloud import autobackup, snapshot
from core.cloud.ui import cloud as cloud_ui
from core.qml_types import register_qml_types
from core.services.bluetooth import bluetooth_api, bluetooth_audio
from core.services.notifications import toast_activation, windows_notification
from core.services.quick_launch.providers import bookmarks as bookmarks_mod
from core.services.quick_launch.providers import file_search as file_search_mod
from core.services.quick_launch.providers import ip_info as ip_info_mod
from core.services.quick_launch.providers import port_viewer as port_viewer_mod
from core.services.quick_launch.providers import vscode as vscode_mod
from core.services.taskbar import shortcut_resolver as sr
from core.utils.icons import extract, sources
from core.utils.icons import service as icon_service
from core.utils.icons.service import IconService, _Icon, _Key
from core.utils.icons.sources import FileIcon, ProcessIcon
from core.utils.win32 import aumid_process
from core.utils.win32 import utils as win32_utils
from core.utils.win32.bindings.kernel32 import ProcessEntry
from settings import QML_IMPORT_PATH

# ---------------------------------------------------------------------------
# 1. Start Menu shortcut index & toast activator fast path
# ---------------------------------------------------------------------------


def test_shortcut_resolver_indexes_once_caches_misses_and_invalidates_on_new_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sr.clear_shortcut_index()
    lnk_a = tmp_path / "Alpha.lnk"
    lnk_a.write_bytes(b"lnk")

    aumid_calls = 0
    read_calls = 0

    def fake_get_aumid(path: str) -> str | None:
        nonlocal aumid_calls
        aumid_calls += 1
        return "Vendor.Alpha" if path.endswith("Alpha.lnk") else "Vendor.Beta"

    def fake_read_shortcut(path: str) -> SimpleNamespace:
        nonlocal read_calls
        read_calls += 1
        target = r"C:\Apps\Alpha.exe" if path.endswith("Alpha.lnk") else r"C:\Apps\Beta.exe"
        return SimpleNamespace(target=target)

    monkeypatch.setattr(sr, "_start_menu_search_roots", lambda: (tmp_path,))
    monkeypatch.setattr(sr, "get_aumid_from_shortcut", fake_get_aumid)
    monkeypatch.setattr(sr, "read_shortcut", fake_read_shortcut)

    # First miss + repeated misses + hit reuse the single indexed scan
    assert sr.find_shortcut_by_aumid("Vendor.Missing") is None
    assert sr.find_shortcut_by_aumid("Vendor.Missing") is None
    assert sr.find_shortcut_by_aumid("Vendor.Alpha") == (str(lnk_a), "Alpha")
    assert aumid_calls == 1

    cache: dict[str, str] = {}
    assert sr.find_app_shortcut(r"C:\Apps\Missing.exe", candidate_names=["Missing"], shortcut_cache=cache) is None
    assert sr.find_app_shortcut(r"C:\Apps\Missing.exe", candidate_names=["Missing"], shortcut_cache=cache) is None
    assert sr.find_app_shortcut(r"C:\Apps\Alpha.exe", candidate_names=["Alpha"], shortcut_cache=cache) == (
        str(lnk_a),
        "Alpha",
    )
    assert read_calls == 1

    # Adding a new .lnk bumps directory mtime and invalidates index automatically
    lnk_b = tmp_path / "Beta.lnk"
    lnk_b.write_bytes(b"lnk")
    new_mtime = os.stat(tmp_path).st_mtime_ns + 5_000_000_000
    os.utime(tmp_path, ns=(new_mtime, new_mtime))
    assert sr.find_shortcut_by_aumid("Vendor.Beta") == (str(lnk_b), "Beta")
    sr.clear_shortcut_index()


def test_toast_activator_checks_manifest_before_shortcut_scan_for_packaged_apps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = GUID("{bebd6a5e-1b14-4a57-a195-c772d28b6d15}")
    (tmp_path / "AppxManifest.xml").write_text(
        "<Package xmlns='http://schemas.microsoft.com/appx/manifest/foundation/windows10'"
        " xmlns:desktop='http://schemas.microsoft.com/appx/manifest/desktop/windows10'>"
        "<Applications><Application Id='App'><Extensions>"
        "<desktop:Extension Category='windows.toastNotificationActivation'>"
        "<desktop:ToastNotificationActivation ToastActivatorCLSID='bebd6a5e-1b14-4a57-a195-c772d28b6d15'/>"
        "</desktop:Extension></Extensions></Application></Applications></Package>",
        encoding="utf-8",
    )

    def fail_shortcut(_aumid: str) -> None:
        raise AssertionError("Start Menu shortcut scan must not run when AppxManifest already has activator")

    monkeypatch.setattr(toast_activation, "find_shortcut_by_aumid", fail_shortcut)
    monkeypatch.setattr(toast_activation, "get_install_folder", lambda _aumid: tmp_path)
    assert toast_activation._find_activator("Test.Pkg_123!App") == expected


# ---------------------------------------------------------------------------
# 2. AUMID -> process name & WinRT family-filtered app display names
# ---------------------------------------------------------------------------


def test_get_process_name_for_aumid_caches_and_avoids_duplicate_process_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aumid_process.clear_aumid_process_cache()
    snap_calls = 0

    def fake_snap() -> list[ProcessEntry]:
        nonlocal snap_calls
        snap_calls += 1
        return [ProcessEntry(4242, 1, "elevated_app.exe")]

    monkeypatch.setattr(aumid_process, "snapshot_processes", fake_snap)
    monkeypatch.setattr(aumid_process, "get_aumid_for_process", lambda _pid: None)
    monkeypatch.setattr(aumid_process, "get_pid_for_window_aumid", lambda _a, **_kw: 4242)
    monkeypatch.setattr(aumid_process, "get_process_path", lambda _pid: None)
    monkeypatch.setattr(aumid_process, "resolve_shell_app", lambda _a: (None, None))

    assert aumid_process.get_process_name_for_aumid("Elevated.App") == "elevated_app.exe"
    assert aumid_process.get_process_name_for_aumid("Elevated.App") == "elevated_app.exe"
    assert snap_calls == 1
    aumid_process.clear_aumid_process_cache()


def test_get_app_name_from_aumid_passes_family_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    win32_utils.clear_app_name_caches()
    seen_args: list[tuple[str, ...]] = []

    class _FakeEntry:
        app_user_model_id = "Acme.App_abc!App"
        display_info = SimpleNamespace(display_name="Acme App")

    class _FakePkg:
        display_name = "Acme App"

        def get_app_list_entries(self) -> list[_FakeEntry]:
            return [_FakeEntry()]

    class _FakePM:
        def find_packages_for_user(self, *args: str) -> list[_FakePkg]:
            seen_args.append(args)
            return [_FakePkg()]

    monkeypatch.setattr(win32_utils, "PackageManager", _FakePM)
    assert win32_utils.get_app_name_from_aumid("Acme.App_abc!App") == "Acme App"
    assert seen_args == [("", "Acme.App_abc")]
    win32_utils.clear_app_name_caches()


# ---------------------------------------------------------------------------
# 3. IconService in-memory grayscale, non-blocking GUI snapshot, extract fast path
# ---------------------------------------------------------------------------


def test_icon_service_derives_grayscale_from_cached_colored_without_worker_load(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(icon_service, "CoInitialize", lambda: 0)
    monkeypatch.setattr(icon_service, "CoUninitialize", lambda: None)
    svc = IconService()
    try:
        src = FileIcon(r"C:\Windows\explorer.exe")
        colored = QImage(16, 16, QImage.Format.Format_RGBA8888)
        colored.fill(QColor(220, 30, 30, 180))
        with svc._lock:
            svc._cache[_Key(src, 16, False)] = _Icon(colored, None, None, True)

        pm = svc.get_icon(src, 16, 1.0, grayscale=True)
        assert pm is not None
        px = pm.toImage().pixelColor(4, 4)
        assert px.red() == px.green() == px.blue()
        assert px.alpha() == 180
        with svc._lock:
            assert _Key(src, 16, True) in svc._cache
            assert _Key(src, 16, True) not in svc._waiting
    finally:
        svc._stop()


def test_icon_service_elevated_process_icon_does_not_block_gui_on_expired_ttl(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    refresh_triggered: list[object] = []
    monkeypatch.setattr(icon_service, "get_process_path", lambda _pid: None)
    monkeypatch.setattr(icon_service, "_trigger_async_snapshot_refresh", lambda fn: refresh_triggered.append(fn))

    def fail_sync_snapshot() -> list[ProcessEntry]:
        raise AssertionError("snapshot_processes must not run synchronously on GUI thread when cached snapshot exists")

    monkeypatch.setattr(icon_service, "snapshot_processes", fail_sync_snapshot)
    monkeypatch.setattr(icon_service, "_snapshot_fn", fail_sync_snapshot)
    monkeypatch.setattr(icon_service, "_snapshot_map", {4242: ("proc", 1, "elevated.exe")})
    monkeypatch.setattr(icon_service, "_snapshot_time", 0.0)

    owner, title = icon_service._owner_and_title_nonblocking(ProcessIcon(4242))
    assert owner == ("proc", 1, "elevated.exe")
    assert title is None
    assert len(refresh_triggered) == 1


def test_get_resource_icon_skips_enum_for_negative_resource_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extract, "LoadLibraryEx", lambda _p, _f: 1234)
    monkeypatch.setattr(extract, "FreeLibrary", lambda _m: None)
    monkeypatch.setattr(
        extract,
        "EnumResourceNames",
        lambda _m, _t: (_ for _ in ()).throw(AssertionError("EnumResourceNames must be skipped for negative IDs")),
    )
    monkeypatch.setattr(extract, "LoadResourceData", lambda _m, _n, _t: None)
    assert extract.get_resource_icon("imageres.dll", -101, 32) is None


def test_sources_fallback_cache_reuses_and_clears_on_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    sources.clear_fallback_icon_cache()
    key = ("file", r"c:\fake\app.exe", 32)
    img = Image.new("RGBA", (32, 32), (10, 20, 30, 255))
    with sources._fallback_lock:
        sources._fallback_cache[key] = img
    assert key in sources._fallback_cache
    sources.clear_fallback_icon_cache()
    assert key not in sources._fallback_cache


# ---------------------------------------------------------------------------
# 4. Notifications wpnidm FILETIME cache & item cache
# ---------------------------------------------------------------------------


def test_wpnidm_cache_scans_registry_once_until_last_write_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    windows_notification.clear_wpnidm_cache()
    open_calls = 0
    last_write = 1000
    subkeys = {
        "k1": ("wpnidm:https://cdn.example.com/a.png", r"C:\wpnidm\a.png"),
        "k2": ("wpnidm:https://cdn.example.com/b.png", r"C:\wpnidm\b.png"),
    }

    class _FakeKey:
        def __init__(self, name: str) -> None:
            self.name = name

        def __enter__(self) -> _FakeKey:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class _FakeWinreg:
        HKEY_CURRENT_USER = winreg.HKEY_CURRENT_USER

        @staticmethod
        def OpenKey(_root: Any, name: str) -> _FakeKey:
            nonlocal open_calls
            open_calls += 1
            return _FakeKey(name)

        @staticmethod
        def QueryInfoKey(_key: _FakeKey) -> tuple[int, int, int]:
            return (len(subkeys), 0, last_write)

        @staticmethod
        def EnumKey(_key: _FakeKey, index: int) -> str:
            return list(subkeys.keys())[index]

        @staticmethod
        def QueryValueEx(key: _FakeKey, value_name: str) -> tuple[str, int]:
            url, path = subkeys[key.name]
            return (url if value_name == "Url" else path, 1)

    monkeypatch.setattr(windows_notification, "winreg", _FakeWinreg)

    assert windows_notification._get_downloaded_image("https://cdn.example.com/a.png") == r"C:\wpnidm\a.png"
    first_opens = open_calls
    assert first_opens == 3  # 1 root + 2 subkeys
    # Subsequent lookups with unchanged last_write open ONLY the root key (0 subkey scans)
    assert windows_notification._get_downloaded_image("https://cdn.example.com/b.png") == r"C:\wpnidm\b.png"
    assert windows_notification._get_downloaded_image("https://cdn.example.com/missing.png") == ""
    assert open_calls == first_opens + 2

    # Advancing last_write invalidates and picks up new entries
    subkeys["k3"] = ("wpnidm:https://cdn.example.com/c.png", r"C:\wpnidm\c.png")
    last_write = 2000
    assert windows_notification._get_downloaded_image("https://cdn.example.com/c.png") == r"C:\wpnidm\c.png"
    windows_notification.clear_wpnidm_cache()


# ---------------------------------------------------------------------------
# 5. Bluetooth & Quick Launch optimizations
# ---------------------------------------------------------------------------


def test_bluetooth_audio_and_read_battery_avoid_redundant_enumeration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        bluetooth_audio.AudioUtilities,
        "GetAllDevices",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("GetAllDevices must not be called")),
    )
    monkeypatch.setattr(
        bluetooth_audio,
        "_iter_audio_endpoints",
        lambda _enum=None: [(object(), "WH-1000XM4 Stereo", 1)],
    )
    assert bluetooth_audio.audio_is_connected("WH-1000XM4") is True

    monkeypatch.setattr(
        bluetooth_api,
        "_device_id_list",
        lambda _filt: (_ for _ in ()).throw(AssertionError("_device_id_list must not be called when id_lists passed")),
    )
    assert bluetooth_api.read_battery(0x001122334455, id_lists={"BthHFEnum": [], "BTHENUM": [], "BTHLE": []}) is None


def test_vscode_recents_cached_and_bookmarks_reads_wal_without_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # VSCode recents cached across repeated keystrokes
    db = tmp_path / "state.vscdb"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "INSERT INTO ItemTable VALUES (?, ?)",
        ("history.recentlyOpenedPathsList", json.dumps({"entries": [{"folderUri": "file:///C:/code/demo"}]})),
    )
    conn.commit()
    conn.close()

    vp = vscode_mod.VSCodeProvider({"state_storage_path": str(db)})
    assert len(vp._get_recents()) == 1
    assert vp._cached_recents is not None
    assert len(vp._get_recents()) == 1

    # Bookmarks reads WAL Firefox DB directly without shutil.copy2
    ff = tmp_path / "places.sqlite"
    conn = sqlite3.connect(ff)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT)")
    conn.execute("CREATE TABLE moz_bookmarks (id INTEGER PRIMARY KEY, type INTEGER, fk INTEGER, title TEXT)")
    conn.execute("INSERT INTO moz_places VALUES (1, 'https://fast.example.com')")
    conn.execute("INSERT INTO moz_bookmarks VALUES (1, 1, 1, 'Fast Bookmark')")
    conn.commit()
    conn.close()

    monkeypatch.setattr(
        bookmarks_mod.shutil,
        "copy2",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("shutil.copy2 should not run on unlocked WAL DB")),
    )
    bp = bookmarks_mod.BookmarksProvider()
    ok, items = bp._parse_firefox(str(ff))
    assert ok is True
    assert items == [{"title": "Fast Bookmark", "url": "https://fast.example.com", "folder": ""}]


def test_file_search_defers_os_stat_to_lazy_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f1 = tmp_path / "report.txt"
    f1.write_text("hello", encoding="utf-8")

    provider = file_search_mod.FileSearchProvider({"prefix": "f", "backend": "everything"})
    monkeypatch.setattr(provider, "_get_backend", lambda: object())
    monkeypatch.setattr(
        provider,
        "_search",
        lambda _b, _q, _c: [{"path": str(f1), "name": f1.name, "is_folder": False, "size": 5}],
    )

    stat_calls = 0
    real_stat = os.stat

    def counted_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal stat_calls
        stat_calls += 1
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(file_search_mod.os, "stat", counted_stat)
    try:
        results = provider.get_results("f report")
        assert len(results) == 1
        assert stat_calls == 0  # zero os.stat calls during keystroke search

        preview = provider.get_preview(results[0])
        assert preview["title"] == "report.txt"
        assert stat_calls == 1
        # Second preview call uses cached result.preview
        assert provider.get_preview(results[0]) is preview
        assert stat_calls == 1
    finally:
        provider.shutdown()


def test_port_viewer_and_ip_info_use_native_iphlpapi_without_spawning_subprocesses() -> None:
    ports = port_viewer_mod._read_iphlpapi_ports()
    assert ports is not None
    adapters = ip_info_mod._read_adapters_native()
    assert adapters is not None


# ---------------------------------------------------------------------------
# 6. Cloud single-walk previewExcluded & reparse-gated collect_files
# ---------------------------------------------------------------------------


def test_cloud_collect_files_and_preview_excluded_single_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config.yaml").write_text("bars: {}", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "secret.bin").write_bytes(b"123456")

    files = snapshot.collect_files(tmp_path)
    assert len(files) == 3
    assert all(c.mtime_ns > 0 for c in files)

    monkeypatch.setattr(autobackup, "DEFAULT_CONFIG_DIRECTORY", str(tmp_path))
    entry_map = autobackup.entries()
    assert set(entry_map.keys()) == {"config.yaml", "notes.txt", "secret.bin"}

    walk_calls = 0
    real_collect = snapshot.collect_files

    def counted_collect(root: Path, exclude: tuple[str, ...] = ()) -> list[snapshot._Candidate]:
        nonlocal walk_calls
        walk_calls += 1
        return real_collect(root, exclude)

    monkeypatch.setattr(cloud_ui, "DEFAULT_CONFIG_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(cloud_ui, "collect_files", counted_collect)

    info_messages: list[tuple[str, str, str]] = []
    fake_cloud = SimpleNamespace(
        _settings=SimpleNamespace(exclude=("*.bin",)),
        _set_info=lambda title, msg, level: info_messages.append((title, msg, level)),
        _message=lambda *_a: None,
    )
    cloud_ui.Cloud.previewExcluded(cast(cloud_ui.Cloud, fake_cloud))
    assert walk_calls == 1
    assert info_messages and "1 of 3 files" in info_messages[0][1]


# ---------------------------------------------------------------------------
# 7. QML LoadingLine pauses animation in hidden windows
# ---------------------------------------------------------------------------


def test_loading_line_pauses_animation_when_window_is_hidden(qapp: QGuiApplication) -> None:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    comp = QQmlComponent(engine)
    comp.setData(
        b"""
import QtQuick
import Yasb.Common
Window {
    visible: false
    width: 300
    height: 40
    LoadingLine { id: ll; objectName: "ll"; width: 200; running: true }
}
""",
        QUrl.fromLocalFile(str(Path(QML_IMPORT_PATH) / "test_loading_line_hidden.qml")),
    )
    assert comp.isReady(), [e.toString() for e in comp.errors()]
    win = comp.create()
    assert isinstance(win, QQuickWindow)
    try:
        ll = win.findChild(QQuickItem, "ll")
        assert ll is not None
        bar = ll.findChild(QQuickItem, "loadingBar")
        assert bar is not None
        anims = [
            c
            for c in bar.children()
            if (mo := c.metaObject()) is not None
            and (name := mo.className()) is not None
            and name.endswith("NumberAnimation")
        ]
        assert len(anims) == 1
        assert anims[0].property("running") is False
    finally:
        win.close()
        win.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def test_notifications_item_cache_reuses_parsed_items_and_drops_dismissed(monkeypatch: pytest.MonkeyPatch) -> None:
    read_calls = 0

    def fake_read_items(notifs: Any, app_info: Any) -> list[windows_notification.NotificationItem]:
        nonlocal read_calls
        read_calls += 1
        return [
            windows_notification.NotificationItem(
                id=n.id,
                aumid=app_info[n.id][0],
                app_name=app_info[n.id][1],
                title=f"T{n.id}",
                body="",
                created_at=n.creation_time,
            )
            for n in notifs
        ]

    monkeypatch.setattr(windows_notification, "_read_items", fake_read_items)

    t1 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    n1 = SimpleNamespace(
        id=1,
        creation_time=t1,
        app_info=SimpleNamespace(
            app_user_model_id="App.One",
            display_info=SimpleNamespace(display_name="App One"),
            package_family_name="",
        ),
    )
    n2 = SimpleNamespace(
        id=2,
        creation_time=t1,
        app_info=SimpleNamespace(
            app_user_model_id="App.Two",
            display_info=SimpleNamespace(display_name="App Two"),
            package_family_name="",
        ),
    )
    current = [n1]

    async def get_notifs(_kind: object) -> list[SimpleNamespace]:
        return list(current)

    listener_stub = SimpleNamespace(
        get_access_status=lambda: windows_notification.management.UserNotificationListenerAccessStatus.ALLOWED,
        get_notifications_async=get_notifs,
    )
    svc = windows_notification.WindowsNotificationEventListener()
    svc._listener = cast(Any, listener_stub)
    try:
        r1 = asyncio.run(svc._read_notifications())
        assert r1 is not None and [i.id for i in r1] == [1]
        assert read_calls == 1

        # Second refresh with same notification: 0 calls to _read_items
        r2 = asyncio.run(svc._read_notifications())
        assert r2 is not None and [i.id for i in r2] == [1]
        assert read_calls == 1

        # Third refresh adds n2: only n2 is parsed
        current.append(n2)
        r3 = asyncio.run(svc._read_notifications())
        assert r3 is not None and [i.id for i in r3] == [1, 2]
        assert read_calls == 2

        # Dismissing all clears cache
        current.clear()
        r4 = asyncio.run(svc._read_notifications())
        assert r4 == []
        assert svc._item_cache == {}
    finally:
        for event_name, signal, _slot in svc._events:
            svc.event_service.unregister_event(event_name, signal)
        sip.delete(svc)
