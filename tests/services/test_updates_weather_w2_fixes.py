# pyright: reportPrivateUsage=false

import copy
import ctypes
import gc
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, QTimer, QUrl
from PyQt6.QtGui import QGuiApplication

from core.services.updates import monitor as monitor_module
from core.services.updates import scoop, terminal, windows, winget
from core.services.updates.monitor import SKIPPED_FILE, AvailableUpdates, SourceFeed
from core.services.weather import forecast as forecast_module
from core.services.weather import location as location_module
from core.services.weather.api import CURRENT_FIELDS, DAILY_FIELDS, HOURLY_FIELDS
from core.services.weather.forecast import RETRY_MS, ForecastFeed, WeatherForecast
from core.utils.system import app_data_path
from core.utils.win32.constants import WAIT_OBJECT_0
from tests.support.qt import wait

BERLIN = {
    "name": "Berlin",
    "latitude": 52.52,
    "longitude": 13.41,
    "country": "Germany",
    "admin1": "Land Berlin",
    "timezone": "Europe/Berlin",
}
MUNICH = {
    "name": "Munich",
    "latitude": 48.14,
    "longitude": 11.58,
    "country": "Germany",
    "admin1": "Bavaria",
    "timezone": "Europe/Berlin",
}


def _until(condition: Callable[[], Any], steps: int = 300) -> None:
    for _ in range(steps):
        if condition():
            return
        wait(10)
    assert condition()


def _sample_forecast(days: int = 2) -> dict[str, Any]:
    dates = [f"2026-11-{3 + day:02d}" for day in range(days)]
    times = [f"{day}T{hour:02d}:00" for day in dates for hour in range(24)]
    current: dict[str, Any] = dict.fromkeys(CURRENT_FIELDS.values(), 0)
    current.update(time="2026-11-03T14:15", temperature_2m=12.4, is_day=1, weather_code=0)
    daily: dict[str, Any] = {field: [0] * days for field in DAILY_FIELDS.values()}
    daily.update(
        time=dates,
        sunrise=[f"{day}T07:01" for day in dates],
        sunset=[f"{day}T16:40" for day in dates],
    )
    hourly: dict[str, Any] = {field: [0] * len(times) for field in HOURLY_FIELDS.values()}
    hourly.update(time=times)
    return {"current": current, "daily": daily, "hourly": hourly}


def _reset_source_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_installing: set[str] = set()
    monkeypatch.setattr(SourceFeed, "_feeds", {})
    monkeypatch.setattr(SourceFeed, "_installing_sources", empty_installing)
    monkeypatch.setattr(SourceFeed, "_active_check_gen", {})
    monkeypatch.setattr(SourceFeed, "_check_waiters", {})
    monkeypatch.setattr(SourceFeed, "_check_gen_counter", 0)


# ---------------------------------------------------------------------------
# UW-01 & UW-02: SourceFeed check/install coordination and evicted feed guard
# ---------------------------------------------------------------------------


def test_uw01_install_coordinates_across_different_interval_feeds(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_source_feed(monkeypatch)
    first_started = threading.Event()
    release_first = threading.Event()
    terminal_done = threading.Event()
    check_calls = 0
    install_calls = 0

    class _Proc:
        def wait(self) -> int:
            terminal_done.wait(timeout=5)
            return 0

    def fake_check() -> dict[str, Any]:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 1:
            first_started.set()
            release_first.wait(timeout=5)
            return {"updates": [{"id": "Git.Git", "name": "Git", "installedVersion": "1", "availableVersion": "2"}]}
        return {"updates": []}

    def fake_install(_ids: list[str]) -> _Proc:
        nonlocal install_calls
        install_calls += 1
        return _Proc()

    mod = SimpleNamespace(NAME="winget", installed=lambda: True, check=fake_check, install=fake_install)
    monkeypatch.setattr(monitor_module, "SOURCES", {"winget": mod})
    monkeypatch.setattr(monitor_module, "FIRST_CHECK_MS", {"winget": 600_000})

    u1, u2 = QObject(), QObject()
    feed1 = SourceFeed.join(("winget", 600_000), u1)
    feed2 = SourceFeed.join(("winget", 1_200_000), u2)
    try:
        feed1.fetch()
        assert first_started.wait(timeout=2)
        # Second feed with different interval coalesces onto the single active check
        feed2.fetch()
        assert check_calls == 1
        assert feed1.loading and feed2.loading

        # Installing on feed1 invalidates both feeds' in-flight checks and blocks concurrent install/check
        feed1.install(["Git.Git"])
        assert install_calls == 1
        assert feed1.installing is True
        assert feed1.loading is False
        assert feed2.loading is False
        feed2.fetch()
        feed2.install(["Git.Git"])
        assert check_calls == 1
        assert install_calls == 1

        # Closing terminal triggers ONE coalesced post-install check updating both feeds
        terminal_done.set()
        _until(lambda: check_calls == 2 and not feed1.installing and not feed1.loading and not feed2.loading)
        assert feed1.updates == []
        assert feed2.updates == []

        # Late pre-install check #1 must be dropped without overwriting either feed
        release_first.set()
        wait(50)
        assert feed1.updates == []
        assert feed2.updates == []
    finally:
        terminal_done.set()
        release_first.set()
        feed1.leave(u1)
        feed2.leave(u2)


def test_uw01_install_launch_error_cleans_up_lock_and_rearms_timer(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_source_feed(monkeypatch)

    def fail_install(_ids: list[str]) -> Any:
        raise OSError("cannot launch")

    def empty_check() -> dict[str, Any]:
        return {"updates": []}

    mod = SimpleNamespace(NAME="winget", installed=lambda: True, check=empty_check, install=fail_install)
    monkeypatch.setattr(monitor_module, "SOURCES", {"winget": mod})
    monkeypatch.setattr(monitor_module, "FIRST_CHECK_MS", {"winget": 600_000})

    user = QObject()
    feed = SourceFeed.join(("winget", 600_000), user)
    try:
        feed.install(["Git.Git"])
        assert feed.installing is False
        assert "winget" not in SourceFeed._installing_sources
        assert feed.error != ""
        assert feed._timer.isActive()
    finally:
        feed.leave(user)


def test_uw02_evicted_feed_never_spawns_orphan_check_when_terminal_closes(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_source_feed(monkeypatch)
    terminal_done = threading.Event()
    check_calls = 0

    class _Proc:
        def wait(self) -> int:
            terminal_done.wait(timeout=5)
            return 0

    def fake_check() -> dict[str, Any]:
        nonlocal check_calls
        check_calls += 1
        return {"updates": []}

    def fake_install(_ids: list[str]) -> _Proc:
        return _Proc()

    mod = SimpleNamespace(NAME="winget", installed=lambda: True, check=fake_check, install=fake_install)
    monkeypatch.setattr(monitor_module, "SOURCES", {"winget": mod})
    monkeypatch.setattr(monitor_module, "FIRST_CHECK_MS", {"winget": 600_000})

    user = QObject()
    feed = SourceFeed.join(("winget", 600_000), user)
    feed.install(["Git.Git"])
    assert feed.installing is True

    # Evict feed via leave() while keeping DeferredDelete unprocessed so sip.isdeleted(feed) is still False
    feed.leave(user)
    assert feed._evicted is True
    assert not sip.isdeleted(feed)

    terminal_done.set()
    _until(lambda: "winget" not in SourceFeed._installing_sources)
    wait(50)
    assert check_calls == 0


def test_uw02_interval_change_mid_install_hands_off_recheck_to_new_feed(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_source_feed(monkeypatch)
    terminal_done = threading.Event()
    check_calls = 0

    class _Proc:
        def wait(self) -> int:
            terminal_done.wait(timeout=5)
            return 0

    def fake_check() -> dict[str, Any]:
        nonlocal check_calls
        check_calls += 1
        return {"updates": []}

    def fake_install(_ids: list[str]) -> _Proc:
        return _Proc()

    mod = SimpleNamespace(NAME="winget", installed=lambda: True, check=fake_check, install=fake_install)
    monkeypatch.setattr(monitor_module, "SOURCES", {"winget": mod})
    monkeypatch.setattr(monitor_module, "FIRST_CHECK_MS", {"winget": 600_000})

    user = QObject()
    feed1 = SourceFeed.join(("winget", 600_000), user)
    feed1.install(["Git.Git"])

    # User switches interval mid-install: old feed evicted, new feed joined
    feed1.leave(user)
    feed2 = SourceFeed.join(("winget", 1_200_000), user)
    try:
        feed2.fetch()
        assert check_calls == 0  # blocked while feed1's install terminal is open

        terminal_done.set()
        _until(lambda: check_calls == 1 and not feed2.loading)
        assert "winget" not in SourceFeed._installing_sources
    finally:
        terminal_done.set()
        feed2.leave(user)


# ---------------------------------------------------------------------------
# UW-03: winget mutable CreateProcessW buffer, exit code check, stuck reader
# ---------------------------------------------------------------------------


def _make_fake_winget_kernel32(exit_code: int, *, stuck_reader: bool = False) -> Any:
    class _FakeKernel32:
        def __init__(self) -> None:
            self._pipe = 0
            self.command_arg: Any = None
            self.out_read_closed = False
            self.release_reader = threading.Event()

        def CreatePipe(self, r_ptr: Any, w_ptr: Any, _sa: Any, _sz: int) -> int:
            self._pipe += 1
            r_ptr._obj.value = 0x1001 if self._pipe == 1 else 0x1003
            w_ptr._obj.value = 0x1002 if self._pipe == 1 else 0x1004
            return 1

        def CreatePseudoConsole(self, _sz: Any, _i: Any, _o: Any, _f: int, con_ptr: Any) -> int:
            con_ptr._obj.value = 0x2001
            return 0

        def InitializeProcThreadAttributeList(self, buf: Any, _c: int, _f: int, sz_ptr: Any) -> int:
            if buf is None:
                sz_ptr._obj.value = 64
                return 0
            return 1

        def UpdateProcThreadAttribute(self, *_args: Any) -> int:
            return 1

        def DeleteProcThreadAttributeList(self, _buf: Any) -> None:
            pass

        def CreateProcessW(self, _app: Any, cmd: Any, *rest: Any) -> int:
            self.command_arg = cmd
            proc_ptr = rest[-1]
            proc_ptr._obj.hProcess = 0x3001
            proc_ptr._obj.hThread = 0x3002
            return 1

        def ReadFile(self, _h: Any, _buf: Any, _n: int, _cnt: Any, _ov: Any) -> int:
            if stuck_reader:
                self.release_reader.wait(timeout=5)
            return 0

        def WaitForSingleObject(self, _h: Any, _ms: int) -> int:
            return WAIT_OBJECT_0

        def GetExitCodeProcess(self, _h: Any, code_ptr: Any) -> int:
            code_ptr._obj.value = exit_code
            return 1

        def TerminateProcess(self, _h: Any, _code: int) -> int:
            return 1

        def ClosePseudoConsole(self, _h: Any) -> None:
            pass

        def CancelIoEx(self, _h: Any, _ov: Any) -> int:
            return 1

        def CloseHandle(self, h: Any) -> int:
            val = h.value if hasattr(h, "value") else h
            if val == 0x1003:
                self.out_read_closed = True
            return 1

    return _FakeKernel32()


def test_uw03_winget_nonzero_exit_raises_and_uses_mutable_command_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _make_fake_winget_kernel32(exit_code=0x8A15000F)
    monkeypatch.setattr(winget, "kernel32", fake)

    with pytest.raises(RuntimeError, match="0x8A15000F"):
        winget.check()
    # CreateProcessW requires a mutable LPWSTR buffer, never an immutable Python str
    assert isinstance(fake.command_arg, ctypes.Array)


@pytest.mark.parametrize("ok_code", [0, 0x8A150014, 0x8A15002B])
def test_uw03_winget_expected_no_updates_exit_codes_succeed(monkeypatch: pytest.MonkeyPatch, ok_code: int) -> None:
    fake = _make_fake_winget_kernel32(exit_code=ok_code)
    monkeypatch.setattr(winget, "kernel32", fake)
    assert winget.check() == {"updates": []}


def test_uw03_winget_stuck_reader_raises_without_closing_active_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _make_fake_winget_kernel32(exit_code=0, stuck_reader=True)
    monkeypatch.setattr(winget, "kernel32", fake)
    real_join = threading.Thread.join

    def fast_join(thread: threading.Thread, timeout: float | None = None) -> None:
        real_join(thread, timeout=0.02 if timeout == 5 else timeout)

    monkeypatch.setattr(threading.Thread, "join", fast_join)
    try:
        with pytest.raises(RuntimeError, match="output stream did not close"):
            winget._capture("winget upgrade", timeout_s=1)
        assert fake.out_read_closed is False
    finally:
        fake.release_reader.set()


# ---------------------------------------------------------------------------
# UW-04: Scoop timeout kills grandchild process tree without hanging pipes
# ---------------------------------------------------------------------------


def test_uw04_scoop_timeout_kills_grandchild_process_tree_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    # Spawn a real grandchild python process that inherits stdout/stderr and sleeps 30s
    monkeypatch.setattr(scoop, "TIMEOUT_S", 1)
    cmd = [
        sys.executable,
        "-c",
        "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); time.sleep(30)",
    ]
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        scoop._run_process_tree(cmd, timeout_s=0.4)
    elapsed = time.monotonic() - t0
    assert elapsed < 4.0, f"_run_process_tree hung for {elapsed:.2f}s waiting on grandchild pipe"


def test_uw04_scoop_nonzero_exit_via_process_tree_raises_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scoop, "executable", lambda: sys.executable)
    with pytest.raises(RuntimeError, match="failed \\(exit code 3\\)"):
        scoop._run("-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)")


# ---------------------------------------------------------------------------
# UW-05: PowerShell Unicode single-quote injection & package id validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("delim", ["'", "\u2018", "\u2019", "\u201a", "\u201b"])
def test_uw05_quote_neutralizes_all_powershell_single_quote_delimiters(delim: str) -> None:
    payload = f"pkg{delim}; Write-Output INJECTED #"
    quoted = terminal.quote(payload)
    assert quoted == f"'pkg{delim}{delim}; Write-Output INJECTED #'"

    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is not None:
        script = f"[Console]::OutputEncoding = [Text.Encoding]::UTF8; Write-Output {quoted}"
        res = subprocess.run(
            [shell, "-NoLogo", "-NoProfile", "-Command", script],
            capture_output=True,
            encoding="utf-8",
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert res.returncode == 0
        assert res.stdout.splitlines() == [payload]


@pytest.mark.parametrize("bad_id", ["", "foo bar", "-flag", "pkg\nwhoami", "pkg\x00x"])
def test_uw05_winget_install_rejects_invalid_ids(bad_id: str) -> None:
    with pytest.raises(ValueError):
        winget.install([bad_id])


@pytest.mark.parametrize("bad_app", ["", "foo\u2019; calc", "../evil", "-flag", "app name", "app;whoami"])
def test_uw05_scoop_install_rejects_invalid_app_names(bad_app: str) -> None:
    with pytest.raises(ValueError):
        scoop.install([bad_app])


# ---------------------------------------------------------------------------
# UW-06: Malformed forecast preserves valid data & schedules RETRY_MS
# ---------------------------------------------------------------------------


def _mut_empty_daily_time(d: dict[str, Any]) -> None:
    d["daily"]["time"] = []


def _mut_empty_current_time(d: dict[str, Any]) -> None:
    d["current"]["time"] = ""


def _mut_invalid_daily_date(d: dict[str, Any]) -> None:
    d["daily"]["time"] = ["not-a-date"]


def _mut_non_str_hourly_time(d: dict[str, Any]) -> None:
    d["hourly"]["time"] = [123]


@pytest.mark.parametrize(
    "mutator",
    [
        _mut_empty_daily_time,
        _mut_empty_current_time,
        _mut_invalid_daily_date,
        _mut_non_str_hourly_time,
    ],
    ids=["empty_daily_time", "empty_current_time", "invalid_daily_date", "non_str_hourly_time"],
)
def test_uw06_malformed_forecast_preserves_good_data_and_retries(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, mutator: Callable[[dict[str, Any]], None]
) -> None:
    monkeypatch.setattr(ForecastFeed, "_feeds", {})
    app_data_path(location_module.LOCATION_FILE).unlink(missing_ok=True)
    location_module.save_location("weather", BERLIN)

    good = _sample_forecast(days=2)
    location_module.save_weather_cache("weather", good, "metric")

    user = QObject()
    feed = ForecastFeed.join(("weather", "metric", 2, 3_600_000), user)
    try:
        assert feed.data == good
        saved_at = feed.fetched_at
        bad = copy.deepcopy(good)
        mutator(bad)
        feed._request = 10
        feed._receive(10, bad, "")

        assert feed.data == good
        assert feed.fetched_at == saved_at
        assert feed.error != ""
        assert feed._timer.isActive() and feed._timer.interval() == RETRY_MS
        cached, _, _ = location_module.load_weather_cache("weather", units="metric", min_days=2)
        assert cached == good
    finally:
        feed.leave(user)


# ---------------------------------------------------------------------------
# UW-07: ForecastFeed.move() single-emit (no flicker) & re-entrant eviction
# ---------------------------------------------------------------------------


def test_uw07_move_emits_once_with_loading_true_and_guards_fetch_eviction(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ForecastFeed, "_feeds", {})
    app_data_path(location_module.LOCATION_FILE).unlink(missing_ok=True)
    fetches: list[QUrl] = []

    def fake_get_json(_n: Any, url: QUrl, _done: Callable[[Any, str], None]) -> None:
        fetches.append(url)

    monkeypatch.setattr(forecast_module, "get_json", fake_get_json)

    user = QObject()
    feed = ForecastFeed.join(("weather", "metric", 2, 3_600_000), user)
    snapshots: list[tuple[bool, bool]] = []
    feed.changed.connect(lambda: snapshots.append((feed.data is None, feed.loading)))
    try:
        ForecastFeed.move("weather", BERLIN)
        assert snapshots == [(True, True)], f"Expected single loading emit without flicker, got {snapshots}"
        assert len(fetches) == 1
    finally:
        feed.leave(user)

    # Re-entrant eviction inside direct fetch()'s changed.emit() must not call get_json
    fetches.clear()
    user2 = QObject()
    feed2 = ForecastFeed.join(("weather", "metric", 2, 3_600_000), user2)
    feed2.changed.connect(lambda: feed2.leave(user2))
    feed2.fetch()
    assert feed2._users == 0
    assert fetches == []


# ---------------------------------------------------------------------------
# UW-08: Windows Update bounded BeginSearch timeout & COM release on any error
# ---------------------------------------------------------------------------


def test_uw08_begin_search_timeout_aborts_and_releases_com_before_co_uninitialize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {"uninit": False, "released_after": [], "aborted": False, "cleaned": False}

    class _TrackedJob:
        IsCompleted = False

        def RequestAbort(self) -> None:
            state["aborted"] = True

        def CleanUp(self) -> None:
            state["cleaned"] = True

        def __del__(self) -> None:
            if state["uninit"]:
                state["released_after"].append("job")

    class _TrackedSearcher:
        def BeginSearch(self, _q: str, _cb: Any, _st: Any) -> _TrackedJob:
            return _TrackedJob()

        def EndSearch(self, _job: Any) -> Any:
            raise AssertionError("EndSearch should not be called on timeout")

        def __del__(self) -> None:
            if state["uninit"]:
                state["released_after"].append("searcher")

    class _TrackedSession:
        def CreateUpdateSearcher(self) -> _TrackedSearcher:
            return _TrackedSearcher()

        def __del__(self) -> None:
            if state["uninit"]:
                state["released_after"].append("session")

    def fake_dispatch(_prog: str) -> _TrackedSession:
        return _TrackedSession()

    monkeypatch.setattr(windows, "CoInitialize", lambda: 0)
    monkeypatch.setattr(windows, "CoUninitialize", lambda: state.__setitem__("uninit", True))
    monkeypatch.setattr(windows, "create_dispatch", fake_dispatch)
    monkeypatch.setattr(windows, "SEARCH_TIMEOUT_S", 0.03)
    monkeypatch.setattr(windows, "_POLL_INTERVAL_S", 0.01)

    with pytest.raises(RuntimeError, match="timed out") as exc_info:
        windows.check()

    gc.collect()
    assert state["aborted"] is True
    assert state["cleaned"] is True
    assert state["uninit"] is True
    assert state["released_after"] == []
    assert exc_info.value.__cause__ is None


def test_uw08_non_com_exception_releases_com_proxies_before_co_uninitialize(monkeypatch: pytest.MonkeyPatch) -> None:
    state: dict[str, Any] = {"uninit": False, "released_after": []}

    class _BadIdentity:
        @property
        def UpdateID(self) -> str:
            raise ValueError("unexpected property error")

        def __del__(self) -> None:
            if state["uninit"]:
                state["released_after"].append("identity")

    class _FakeUpdate:
        Identity = _BadIdentity()
        KBArticleIDs = SimpleNamespace(Count=0)
        Categories = SimpleNamespace(Count=0)

        def __del__(self) -> None:
            if state["uninit"]:
                state["released_after"].append("update")

    class _FakeFound:
        Count = 1

        def Item(self, _i: int) -> _FakeUpdate:
            return _FakeUpdate()

    class _FakeSearcher:
        def Search(self, _q: str) -> Any:
            return SimpleNamespace(Updates=_FakeFound())

        def __del__(self) -> None:
            if state["uninit"]:
                state["released_after"].append("searcher")

    class _FakeSession:
        def CreateUpdateSearcher(self) -> _FakeSearcher:
            return _FakeSearcher()

        def __del__(self) -> None:
            if state["uninit"]:
                state["released_after"].append("session")

    def fake_dispatch(_prog: str) -> _FakeSession:
        return _FakeSession()

    monkeypatch.setattr(windows, "CoInitialize", lambda: 0)
    monkeypatch.setattr(windows, "CoUninitialize", lambda: state.__setitem__("uninit", True))
    monkeypatch.setattr(windows, "create_dispatch", fake_dispatch)

    with pytest.raises(RuntimeError, match="Could not check Windows Update"):
        windows.check()

    gc.collect()
    assert state["uninit"] is True
    assert state["released_after"] == []


# ---------------------------------------------------------------------------
# UW-09: Flush pending 0ms _join_timer & abort superseded QNetworkReply
# ---------------------------------------------------------------------------


def test_uw09_weather_refresh_and_set_location_flush_pending_join(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ForecastFeed, "_feeds", {})
    app_data_path(location_module.LOCATION_FILE).unlink(missing_ok=True)
    location_module.save_location("weather", BERLIN)

    asked: list[QUrl] = []

    def fake_get_json(_net: Any, url: QUrl, done: Callable[[Any, str], None]) -> None:
        asked.append(url)
        QTimer.singleShot(0, lambda: done(_sample_forecast(days=2), ""))

    monkeypatch.setattr(forecast_module, "get_json", fake_get_json)

    wf = WeatherForecast()
    try:
        # Immediately switch to imperial (arms 0ms _join_timer) and call refresh() without waiting
        wf.setProperty("units", "imperial")
        wf.refresh()
        assert len(asked) == 1
        assert "temperature_unit=fahrenheit" in asked[0].toString()
    finally:
        wf.deleteLater()
        wait(20)


def test_uw09_updates_actions_flush_pending_join(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_source_feed(monkeypatch)
    app_data_path(SKIPPED_FILE).unlink(missing_ok=True)
    monkeypatch.setattr(monitor_module, "_skipped", None)
    checked: list[str] = []
    installed_ids: list[list[str]] = []

    class _Proc:
        def wait(self) -> int:
            return 0

    def make_mod(name: str) -> SimpleNamespace:
        def do_check() -> dict[str, Any]:
            checked.append(name)
            return {"updates": []}

        def do_install(ids: list[str]) -> _Proc:
            installed_ids.append(ids)
            return _Proc()

        return SimpleNamespace(NAME=name, installed=lambda: True, check=do_check, install=do_install)

    monkeypatch.setattr(
        monitor_module,
        "SOURCES",
        {"windows": make_mod("windows"), "winget": make_mod("winget"), "scoop": make_mod("scoop")},
    )
    monkeypatch.setattr(monitor_module, "FIRST_CHECK_MS", {"windows": 600_000, "winget": 600_000, "scoop": 600_000})

    au = AvailableUpdates()
    try:
        # Immediately call check("winget") BEFORE 0ms _join_timer fires — must not be dropped
        au.check("winget")
        _until(lambda: "winget" in checked)

        # Change packageInterval (arms 0ms _join_timer) then immediately install — must target NEW feed
        au.setProperty("packageInterval", 1_200_000)
        au.install("winget", ["Git.Git"])
        assert installed_ids == [["Git.Git"]]
        assert au._feeds["winget"].interval == 1_200_000
        _until(lambda: "winget" not in SourceFeed._installing_sources)
    finally:
        au.deleteLater()
        wait(20)


def test_uw09_superseded_weather_and_search_replies_are_aborted(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ForecastFeed, "_feeds", {})
    app_data_path(location_module.LOCATION_FILE).unlink(missing_ok=True)
    location_module.save_location("weather", BERLIN)

    forecast_replies: list[Any] = []
    search_replies: list[Any] = []

    class _FakeReply:
        def __init__(self, done: Callable[[Any, str], None]) -> None:
            self.aborted = False
            self._done = done

        def abort(self) -> None:
            self.aborted = True
            # Simulate Qt synchronous finished emission on abort()
            self._done(None, "Operation canceled")

    def fake_get_json(_net: Any, url: QUrl, done: Callable[[Any, str], None]) -> _FakeReply:
        rep = _FakeReply(done)
        if url.host().startswith("geocoding"):
            search_replies.append(rep)
        else:
            forecast_replies.append(rep)
        return rep

    monkeypatch.setattr(forecast_module, "get_json", fake_get_json)
    monkeypatch.setattr(forecast_module, "SEARCH_DELAY_MS", 10)

    user = QObject()
    feed = ForecastFeed.join(("weather", "metric", 2, 3_600_000), user)
    # 1. Superseding fetch() aborts reply #0 without recording an abort error
    feed.fetch()
    assert len(forecast_replies) == 1 and not forecast_replies[0].aborted
    feed.fetch()
    assert forecast_replies[0].aborted is True
    assert feed.error == ""
    assert len(forecast_replies) == 2

    # 2. ForecastFeed.move() aborts reply #1 and starts reply #2
    ForecastFeed.move("weather", MUNICH)
    assert forecast_replies[1].aborted is True
    assert len(forecast_replies) == 3

    # 3. Last user leaving aborts reply #2
    feed.leave(user)
    assert forecast_replies[2].aborted is True

    # 4. WeatherForecast.search() aborts in-flight geocoding reply on new query
    wf = WeatherForecast()
    wf.setProperty("locationId", "search-only")
    try:
        wf.search("Paris")
        _until(lambda: len(search_replies) == 1)
        wf.search("Berlin")
        assert search_replies[0].aborted is True
        assert wf.property("searchError") == ""
    finally:
        wf.deleteLater()
        wait(20)


# ---------------------------------------------------------------------------
# UW-10: Atomic writes with PermissionError retry, finite coords, cache isolation
# ---------------------------------------------------------------------------


def test_uw10_has_coordinates_rejects_bool_non_finite_and_out_of_range() -> None:
    assert location_module.has_coordinates({"latitude": 52.52, "longitude": 13.41}) is True
    assert location_module.has_coordinates({"latitude": 0, "longitude": 0}) is True
    for bad in (
        {"latitude": True, "longitude": 13.41},
        {"latitude": 52.52, "longitude": False},
        {"latitude": float("nan"), "longitude": 13.41},
        {"latitude": float("inf"), "longitude": 13.41},
        {"latitude": 52.52, "longitude": float("-inf")},
        {"latitude": 90.1, "longitude": 0.0},
        {"latitude": 0.0, "longitude": -180.1},
    ):
        assert location_module.has_coordinates(bad) is False, f"Should reject {bad}"


def test_uw10_corrupt_last_updated_ms_handled_and_join_clears_stale_feed(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ForecastFeed, "_feeds", {})
    loc_path = app_data_path(location_module.LOCATION_FILE)
    loc_path.parent.mkdir(parents=True, exist_ok=True)
    loc_path.write_text(
        json.dumps(
            {
                "weather": {
                    **BERLIN,
                    "cached_data": _sample_forecast(days=2),
                    "last_updated_ms": "corrupt-timestamp",
                    "units": "metric",
                }
            }
        ),
        encoding="utf-8",
    )
    cached, ts, units = location_module.load_weather_cache("weather")
    assert cached is not None and ts == 0 and units == "metric"

    # Also verify _join() clears self._feed before calling ForecastFeed.join()
    def fail_join(cls: Any, *_a: Any) -> Any:
        raise RuntimeError("boom")

    wf = WeatherForecast()
    try:
        wf._flush_join()
        assert wf._feed is not None
        monkeypatch.setattr(ForecastFeed, "join", classmethod(fail_join))
        wf.setProperty("units", "imperial")
        with pytest.raises(RuntimeError, match="boom"):
            wf._flush_join()
        assert wf._feed is None
    finally:
        wf.deleteLater()
        wait(20)


def test_uw10_atomic_writes_retry_transient_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loc_path = tmp_path / "locations.json"
    skip_path = tmp_path / "skipped.json"

    def resolve_loc(_rel: str) -> Path:
        return loc_path

    def resolve_skip(_rel: str) -> Path:
        return skip_path

    monkeypatch.setattr(location_module, "app_data_path", resolve_loc)
    monkeypatch.setattr(monitor_module, "app_data_path", resolve_skip)

    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts["count"] += 1
        if attempts["count"] in (1, 2, 4, 5):
            raise PermissionError("transient AV lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)

    location_module._write({"weather": BERLIN})
    assert json.loads(loc_path.read_text(encoding="utf-8"))["weather"]["name"] == "Berlin"
    assert list(tmp_path.glob("*.tmp")) == []

    monitor_module._write_json("skipped.json", {"winget": {"Git.Git": {"name": "Git", "version": "2.0"}}})
    assert json.loads(skip_path.read_text(encoding="utf-8"))["winget"]["Git.Git"]["version"] == "2.0"
    assert list(tmp_path.glob("*.tmp")) == []


def test_uw10_multi_widget_caches_do_not_clobber_units_or_shrink_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loc_path = tmp_path / "locations.json"

    def resolve_loc(_rel: str) -> Path:
        return loc_path

    monkeypatch.setattr(location_module, "app_data_path", resolve_loc)
    location_module.save_location("weather", BERLIN)

    metric_7 = _sample_forecast(days=7)
    imperial_10 = _sample_forecast(days=10)
    metric_2 = _sample_forecast(days=2)

    location_module.save_weather_cache("weather", metric_7, "metric")
    location_module.save_weather_cache("weather", imperial_10, "imperial")
    location_module.save_weather_cache("weather", metric_2, "metric")

    m7, _, m7_u = location_module.load_weather_cache("weather", units="metric", min_days=7)
    imp10, _, imp10_u = location_module.load_weather_cache("weather", units="imperial", min_days=10)
    assert m7 == metric_7 and m7_u == "metric"
    assert imp10 == imperial_10 and imp10_u == "imperial"


# ---------------------------------------------------------------------------
# UW-11: Scoop table parser non-upgradable rows & winget CJK column alignment
# ---------------------------------------------------------------------------


def test_uw11_scoop_parse_table_filters_failed_removed_same_version_and_footers() -> None:
    output = (
        "Name    Installed Version Latest Version Missing Dependencies Info\n"
        "----    ----------------- -------------- -------------------- ----\n"
        "ffmpeg  7.1               7.1.1\n"
        "broken  1.0                              \n"
        "badapp  1.0               1.0                                 Install failed\n"
        "oldapp  2.0                                                   Manifest removed\n"
        "git     2.47.0            2.47.1                              Held package\n"
        "nodejs  20.1.0            22.0.0         python\n"
        "\n"
        "WARN  Scoop uses 'aria2c' for multi-connection downloads.\n"
        "extra  1.0                2.0\n"
    )
    apps = scoop.parse_table(output)
    assert [(a["id"], a["installedVersion"], a["availableVersion"]) for a in apps] == [
        ("ffmpeg", "7.1", "7.1.1"),
        ("nodejs", "20.1.0", "22.0.0"),
    ]


def test_uw11_winget_parse_table_aligns_wide_cjk_names_with_short_ids() -> None:
    # 8-char CJK name = 16 display cells + 14 spaces -> Id starts at display cell 30;
    # short ID '7zip' ends at Python index 26 (< 30), where old _wide_shift saw a space and returned 0.
    header = "Name                          Id        Version  Available Source"
    sep = "-" * len(header)
    row = "微信桌面版客户端              7zip      24.08    24.09     winget"
    table = f"{header}\n{sep}\n{row}\n1 upgrades available.\n"

    packages = winget.parse_table(table)
    assert packages == [
        {
            "name": "微信桌面版客户端",
            "id": "7zip",
            "installedVersion": "24.08",
            "availableVersion": "24.09",
            "origin": "winget",
        }
    ]

    # Localized Japanese header with wide characters + spinner prefix
    jp_header = "名前                          ID        バージョン 利用可能   ソース"
    jp_sep = "-" * 66
    jp_row = "微信桌面版客户端              7zip      24.08      24.09      winget"
    jp_table = f"   - {jp_header}\n{jp_sep}\n{jp_row}\n"
    jp_packages = winget.parse_table(jp_table)
    assert jp_packages == packages
