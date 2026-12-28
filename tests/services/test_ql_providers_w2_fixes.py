# pyright: reportPrivateUsage=false

import json
import os
import sqlite3
import subprocess
import threading
import time
import urllib.error
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtCore import QCoreApplication, QThread
from PyQt6.QtGui import QGuiApplication

import core.services.quick_launch.providers.apps as apps_mod
import core.services.quick_launch.providers.binance as binance_mod
import core.services.quick_launch.providers.bookmarks as bookmarks_mod
import core.services.quick_launch.providers.clipboard_history as clipboard_mod
import core.services.quick_launch.providers.currency as currency_mod
import core.services.quick_launch.providers.file_search as file_search_mod
import core.services.quick_launch.providers.github_notifications as gh_mod
import core.services.quick_launch.providers.hacker_news as hn_mod
import core.services.quick_launch.providers.ip_info as ip_info_mod
import core.services.quick_launch.providers.port_viewer as port_viewer_mod
import core.services.quick_launch.providers.snippets as snippets_mod
import core.services.quick_launch.providers.ssh as ssh_mod
import core.services.quick_launch.providers.vscode as vscode_mod
import core.services.quick_launch.providers.web_search as web_search_mod
import core.services.quick_launch.providers.window_switcher as ws_mod
import core.services.quick_launch.providers.windows_terminal as wt_mod
import core.services.quick_launch.providers.wsl as wsl_mod
from core.services.quick_launch.base_provider import ProviderResult
from tests.support.qt import wait


def _wait_until(predicate: Callable[[], Any], timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert predicate()


# ---------------------------------------------------------------------------
# QLP-01 .. QLP-07: WslProvider concurrency, generation fencing, shutdown, timeout
# ---------------------------------------------------------------------------


def test_qlp01_02_03_04_wsl_single_load_generation_fence_and_fetching_invariant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered_1 = threading.Event()
    release_1 = threading.Event()
    active_calls = 0
    max_concurrent = 0
    call_num = 0
    counter_lock = threading.Lock()

    def fake_is_installed(**_kwargs: Any) -> str:
        nonlocal active_calls, max_concurrent, call_num
        with counter_lock:
            call_num += 1
            my_call = call_num
            active_calls += 1
            max_concurrent = max(max_concurrent, active_calls)
        try:
            if my_call == 1:
                entered_1.set()
                release_1.wait(3.0)
            return "ok"
        finally:
            with counter_lock:
                active_calls -= 1

    def fake_list_installed(**_kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        name = "StaleDistro" if call_num == 1 else "FreshDistro"
        return "ok", [{"name": name, "state": "Stopped", "version": "2", "is_default": True}]

    def fake_list_online(**_kw: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(wsl_mod, "_is_wsl_installed", fake_is_installed)
    monkeypatch.setattr(wsl_mod, "_list_installed", fake_list_installed)
    monkeypatch.setattr(wsl_mod, "_list_online", fake_list_online)

    provider = wsl_mod.WslProvider({"prefix": "wsl", "show_online": False})
    refreshes = 0

    def on_refresh() -> None:
        nonlocal refreshes
        refreshes += 1

    provider.request_refresh = on_refresh
    try:
        # Session 1 starts load 1
        res1 = provider.get_results("wsl ")
        assert res1[0].is_loading is True
        assert entered_1.wait(2.0)

        # QLP-04: Deactivate while load 1 is still active must NOT clear _fetching
        provider.on_deactivate()
        assert provider._fetching is True
        assert provider._loaded is False

        # QLP-01: Reopen Session 2 before load 1 exits -> must NOT spawn a 2nd concurrent load thread
        res2 = provider.get_results("wsl ")
        assert res2[0].is_loading is True
        assert max_concurrent == 1

        # Release load 1; QLP-03: stale session-1 data is discarded and session 2 reloads FreshDistro
        release_1.set()
        _wait_until(lambda: provider._loaded and not provider._fetching)

        assert max_concurrent == 1
        assert refreshes == 1
        final = provider.get_results("wsl ")
        titles = [r.title for r in final]
        assert "FreshDistro" in titles
        assert "StaleDistro" not in titles
    finally:
        release_1.set()
        provider.shutdown()


def test_qlp02_wsl_deactivated_cache_not_revived(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = threading.Event()
    release = threading.Event()

    def fake_is_installed(**_kwargs: Any) -> str:
        entered.set()
        release.wait(3.0)
        return "ok"

    def fake_list_installed(**_kw: Any) -> tuple[str, list[dict[str, Any]]]:
        return "ok", [{"name": "Ubuntu", "state": "Running", "version": "2", "is_default": True}]

    def fake_list_online(**_kw: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(wsl_mod, "_is_wsl_installed", fake_is_installed)
    monkeypatch.setattr(wsl_mod, "_list_installed", fake_list_installed)
    monkeypatch.setattr(wsl_mod, "_list_online", fake_list_online)

    provider = wsl_mod.WslProvider({"prefix": "wsl", "show_online": False})
    refreshes = 0
    provider.request_refresh = lambda: None
    try:
        provider.get_results("wsl ")
        assert entered.wait(2.0)

        provider.on_deactivate()
        release.set()
        _wait_until(lambda: not provider._fetching)

        assert provider._loaded is False
        assert provider._installed == []
        assert refreshes == 0
    finally:
        release.set()
        provider.shutdown()


def test_qlp05_wsl_transition_guards_duplicates_checks_rc_and_keeps_pending_across_deactivate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    run_calls = 0
    next_rc = -1

    def fake_run_wsl(*_args: str, **_kwargs: Any) -> tuple[int, str]:
        nonlocal run_calls
        run_calls += 1
        entered.set()
        release.wait(3.0)
        return next_rc, ""

    monkeypatch.setattr(wsl_mod, "_run_wsl", fake_run_wsl)

    provider = wsl_mod.WslProvider({"prefix": "wsl", "show_online": False})
    refreshes = 0

    def on_refresh() -> None:
        nonlocal refreshes
        refreshes += 1

    provider.request_refresh = on_refresh
    try:
        with provider._lock:
            provider._active = True
            provider._loaded = True
            provider._installed = [{"name": "Ubuntu", "state": "Stopped", "version": "2", "is_default": True}]

        item = ProviderResult(
            title="Ubuntu",
            provider="wsl",
            action_data={"action": "toggle", "name": "Ubuntu", "state": "Stopped"},
        )
        # execute() returns None (not False) so no duplicate refresh is triggered
        assert provider.execute(item) is None
        assert entered.wait(2.0)
        assert refreshes == 1

        # Rapid duplicate click is ignored while Ubuntu is pending
        assert provider.execute(item) is None
        assert run_calls == 1

        # Closing popup does NOT prematurely wipe _pending while transition thread is still running
        provider.on_deactivate()
        assert "Ubuntu" in provider._pending

        # Failed transition (returncode = -1) must NOT mutate state
        release.set()
        _wait_until(lambda: "Ubuntu" not in provider._pending)
        assert run_calls == 1

        # Now verify failed vs successful state mutation on active session
        with provider._lock:
            provider._active = True
            provider._loaded = True
            provider._installed = [{"name": "Ubuntu", "state": "Stopped", "version": "2", "is_default": True}]
        entered.clear()
        release.clear()
        next_rc = -1
        provider.execute(item)
        assert entered.wait(2.0)
        release.set()
        _wait_until(lambda: "Ubuntu" not in provider._pending)
        assert provider._installed[0]["state"] == "Stopped"

        entered.clear()
        release.clear()
        next_rc = 0
        provider.execute(item)
        assert entered.wait(2.0)
        release.set()
        _wait_until(lambda: "Ubuntu" not in provider._pending)
        assert provider._installed[0]["state"] == "Running"
    finally:
        release.set()
        provider.shutdown()


def test_qlp06_wsl_shutdown_kills_active_proc_and_joins_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()
    killed = threading.Event()

    class _FakePopen:
        returncode = 1

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            started.set()

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            killed.wait(3.0)
            return b"", b""

        def kill(self) -> None:
            killed.set()

    monkeypatch.setattr(wsl_mod.subprocess, "Popen", _FakePopen)

    provider = wsl_mod.WslProvider({"prefix": "wsl", "show_online": False})
    refreshed_after_shutdown = False

    def on_refresh() -> None:
        nonlocal refreshed_after_shutdown
        refreshed_after_shutdown = True

    provider.request_refresh = on_refresh
    provider.get_results("wsl ")
    assert started.wait(2.0)

    provider.shutdown()
    assert killed.is_set()
    assert provider.request_refresh is None
    assert provider._fetching is False
    assert len(provider._threads) == 0
    assert refreshed_after_shutdown is False


def test_qlp07_wsl_timeout_reported_as_timeout_not_uninstalled(monkeypatch: pytest.MonkeyPatch) -> None:
    class _TimeoutPopen:
        returncode = -1

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            if timeout is not None:
                raise subprocess.TimeoutExpired(cmd="wsl.exe", timeout=timeout)
            return b"", b""

        def kill(self) -> None:
            pass

    monkeypatch.setattr(wsl_mod.subprocess, "Popen", _TimeoutPopen)
    assert wsl_mod._is_wsl_installed() == "timeout"

    provider = wsl_mod.WslProvider({"prefix": "wsl", "show_online": False})
    try:
        provider.get_results("wsl ")
        _wait_until(lambda: provider._loaded and not provider._fetching)
        results = provider.get_results("wsl ")
        assert results[0].title == "WSL timed out"
    finally:
        provider.shutdown()

    # Also test --status OK but --list --verbose timing out
    def fake_run_wsl(*args: str, **_kwargs: Any) -> tuple[int, str]:
        if "--status" in args:
            return 0, "WSL 2"
        return wsl_mod._WSL_TIMEOUT_EXIT_CODE, ""

    monkeypatch.setattr(wsl_mod, "_run_wsl", fake_run_wsl)
    provider2 = wsl_mod.WslProvider({"prefix": "wsl", "show_online": False})
    try:
        provider2.get_results("wsl ")
        _wait_until(lambda: provider2._loaded and not provider2._fetching)
        results2 = provider2.get_results("wsl ")
        assert results2[0].title == "WSL timed out"
    finally:
        provider2.shutdown()


# ---------------------------------------------------------------------------
# QLP-08 .. QLP-09: IpInfoProvider O(1) CIDR calc, non-blocking DNS/public/ipconfig, HTTPS
# ---------------------------------------------------------------------------


def test_qlp08_ip_info_calc_large_cidr_is_o1() -> None:
    provider = ip_info_mod.IpInfoProvider({"prefix": "ip"})
    try:
        t0 = time.monotonic()
        res = provider.get_results("ip calc 10.0.0.0/2")
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        titles = [r.title for r in res]
        assert "Host Range: 0.0.0.1 - 63.255.255.254" in titles
        assert "Total Hosts: 1,073,741,822" in titles

        res0 = provider.get_results("ip calc 0.0.0.0/0")
        assert "Host Range: 0.0.0.1 - 255.255.255.254" in [r.title for r in res0]
    finally:
        provider.shutdown()


def test_qlp09_ip_info_respects_cancel_nonblocking_dns_and_https_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ip_info_mod._PUBLIC_IP_URL.startswith("https://")

    dns_calls: list[str] = []
    dns_release = threading.Event()
    dns_entered = threading.Event()

    def fake_getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
        dns_calls.append(host)
        dns_entered.set()
        dns_release.wait(2.0)
        return [(2, 1, 0, "", ("192.0.2.10", 0))]

    monkeypatch.setattr(ip_info_mod.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(ip_info_mod, "_DNS_DEBOUNCE_SECONDS", 0.02)

    provider = ip_info_mod.IpInfoProvider({"prefix": "ip"})
    refreshed = threading.Event()
    provider.request_refresh = refreshed.set
    try:
        cancelled = threading.Event()
        cancelled.set()
        assert provider.get_results("ip dns example.com", cancel_event=cancelled) == []
        assert dns_calls == []

        # Non-blocking DNS returns loading immediately even while getaddrinfo blocks
        t0 = time.monotonic()
        loading = provider.get_results("ip dns example.com")
        assert time.monotonic() - t0 < 0.2
        assert loading[0].is_loading is True
        assert dns_entered.wait(2.0)
        dns_release.set()
        assert refreshed.wait(2.0)

        resolved = provider.get_results("ip dns example.com")
        assert any("192.0.2.10" in r.title for r in resolved)

        # Public IP uses HTTPS and caches asynchronously
        seen_urls: list[str] = []

        class _FakeResp:
            def read(self) -> bytes:
                return json.dumps({"ip": "198.51.100.7", "org": "AS64500 TestNet", "country": "US"}).encode()

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                pass

        def fake_urlopen(req: Any, timeout: float = 5) -> _FakeResp:
            seen_urls.append(req.full_url)
            return _FakeResp()

        monkeypatch.setattr(ip_info_mod.urllib.request, "urlopen", fake_urlopen)
        refreshed.clear()
        pub_loading = provider.get_results("ip public")
        assert pub_loading[0].is_loading is True
        assert refreshed.wait(2.0)
        pub = provider.get_results("ip public")
        assert any("198.51.100.7" in r.title for r in pub)
        assert seen_urls == [ip_info_mod._PUBLIC_IP_URL]
    finally:
        dns_release.set()
        provider.shutdown()


# ---------------------------------------------------------------------------
# QLP-10 .. QLP-11: ClipboardHistoryProvider non-blocking timeout, cancel, lock & session cache
# ---------------------------------------------------------------------------


def test_qlp10_clipboard_timeout_does_not_block_on_pool_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    stuck = threading.Event()

    class _FakeStatus:
        SUCCESS = 0
        ACCESS_DENIED = 1
        CLIPBOARD_HISTORY_DISABLED = 2

    monkeypatch.setattr(clipboard_mod, "Clipboard", object())
    monkeypatch.setattr(clipboard_mod, "ClipboardHistoryItemsResultStatus", _FakeStatus)
    monkeypatch.setattr(clipboard_mod, "_HISTORY_TIMEOUT", 0.1)

    provider = clipboard_mod.ClipboardHistoryProvider({"prefix": "cb"})
    monkeypatch.setattr(provider, "_get_history_items_mta", lambda: stuck.wait(10.0))

    t0 = time.monotonic()
    status, items = provider._load_history()
    elapsed = time.monotonic() - t0
    try:
        assert status == "error"
        assert items == []
        assert elapsed < 0.5, f"_load_history blocked on pool exit ({elapsed:.2f}s)"
    finally:
        stuck.set()


def test_qlp11_clipboard_session_cache_cancel_and_no_gui_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeStatus:
        SUCCESS = 0
        ACCESS_DENIED = 1
        CLIPBOARD_HISTORY_DISABLED = 2

    class _FakeAsync:
        def __init__(self, val: Any) -> None:
            self._val = val

        def get(self) -> Any:
            return self._val

    class _FakeItem:
        def __init__(self, item_id: str, text: str) -> None:
            self.id = item_id
            self.timestamp = None
            self.content = SimpleNamespace(
                available_formats=["Text"],
                get_text_async=lambda: _FakeAsync(text),
            )

    restored: list[str] = []
    deleted: list[str] = []

    class _FakeClipboard:
        @staticmethod
        def set_history_item_as_content(item: Any) -> None:
            restored.append(item.id)

        @staticmethod
        def delete_item_from_history(item: Any) -> None:
            deleted.append(item.id)

    load_calls = 0

    def fake_mta() -> Any:
        nonlocal load_calls
        load_calls += 1
        return SimpleNamespace(
            status=_FakeStatus.SUCCESS,
            items=[_FakeItem("1", "alpha hello"), _FakeItem("2", "beta world")],
        )

    monkeypatch.setattr(clipboard_mod, "Clipboard", _FakeClipboard)
    monkeypatch.setattr(clipboard_mod, "ClipboardHistoryItemsResultStatus", _FakeStatus)

    provider = clipboard_mod.ClipboardHistoryProvider({"prefix": "cb"})
    monkeypatch.setattr(provider, "_get_history_items_mta", fake_mta)

    # First query loads once; second keystroke uses session cache
    res1 = provider.get_results("cb ")
    res2 = provider.get_results("cb alpha")
    assert load_calls == 1
    assert any("alpha" in r.title for r in res1)
    assert [r.title for r in res2] == ["alpha hello"]

    # Pre-cancelled query returns [] without clearing existing items
    cancel = threading.Event()
    cancel.set()
    assert provider.get_results("cb beta", cancel_event=cancel) == []
    assert "1" in provider._history_items

    # Delete removes item safely under lock and invalidates cache
    res_del = provider.execute_context_menu_action("delete", res2[0])
    assert res_del.refresh_results is True
    assert deleted == ["1"]
    assert "1" not in provider._history_items

    # Missing item in execute() does NOT invoke _load_history() synchronously on GUI thread
    prev_loads = load_calls
    assert provider.execute(res2[0]) is False
    assert load_calls == prev_loads

    # on_deactivate clears session cache so next open reloads
    provider.on_deactivate()
    assert provider._cached_entries is None
    provider.get_results("cb ")
    assert load_calls == prev_loads + 1


# ---------------------------------------------------------------------------
# QLP-12 .. QLP-13: GithubNotificationsProvider error recovery, sign-in lock, read-sync & refresh fence
# ---------------------------------------------------------------------------


def test_qlp12_github_error_expires_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fake_fetch(_token: str) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.URLError("offline")
        return [{"id": "n1", "title": "Recovered PR", "repository": "o/r", "type": "PullRequest", "unread": True}]

    def fake_fetch_cls(_cls: type[Any], token: str) -> list[dict[str, Any]]:
        return fake_fetch(token)

    def fake_get_token(_cls: type[Any]) -> str:
        return ""

    monkeypatch.setattr(gh_mod.GitHubDataManager, "fetch_all_notifications", classmethod(fake_fetch_cls))
    monkeypatch.setattr(gh_mod.GitHubDataManager, "get_token", classmethod(fake_get_token))

    provider = gh_mod.GithubNotificationsProvider({"prefix": "gh", "token": "test-token"})
    provider._error_retry_ttl = 0.05
    refreshed = threading.Event()
    provider.request_refresh = refreshed.set
    try:
        # 1st query triggers background fetch that fails
        r1 = provider.get_results("gh ")
        assert r1[0].is_loading is True
        assert refreshed.wait(2.0)

        err_res = provider.get_results("gh ")
        assert err_res[0].title == "Failed to fetch notifications"
        assert provider._cached_data is None

        # After error backoff expires, provider automatically retries and recovers
        time.sleep(0.08)
        refreshed.clear()
        r2 = provider.get_results("gh ")
        assert r2[0].is_loading is True
        assert refreshed.wait(2.0)

        ok_res = provider.get_results("gh ")
        assert any("Recovered PR" in r.title for r in ok_res)
    finally:
        provider.shutdown()


def test_qlp13_github_sign_in_cancel_fence_optimistic_read_and_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: cancel_sign_in while request_device_code is in flight must not resurrect _sign_in_code
    entered_code = threading.Event()
    release_code = threading.Event()
    poll_cancel_checks: list[Callable[[], bool]] = []

    def fake_request_code() -> dict[str, Any]:
        entered_code.set()
        release_code.wait(2.0)
        return {"device_code": "dev", "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device"}

    def fake_poll(_dc: str, _iv: int, _ok: Any, _err: Any, is_cancelled: Callable[[], bool]) -> None:
        poll_cancel_checks.append(is_cancelled)

    def fake_get_token(_cls: type[Any]) -> str:
        return ""

    monkeypatch.setattr(gh_mod.auth, "request_device_code", fake_request_code)
    monkeypatch.setattr(gh_mod.auth, "poll_for_token", fake_poll)
    monkeypatch.setattr(gh_mod.GitHubDataManager, "get_token", classmethod(fake_get_token))
    monkeypatch.setattr(gh_mod, "get_saved_token", lambda: "")

    provider = gh_mod.GithubNotificationsProvider({"prefix": "gh", "token": ""})
    try:
        provider.execute(
            ProviderResult(title="Sign in", provider="github_notifications", action_data={"action": "sign_in"})
        )
        assert entered_code.wait(2.0)
        provider.execute(
            ProviderResult(title="Cancel", provider="github_notifications", action_data={"action": "cancel_sign_in"})
        )
        release_code.set()
        time.sleep(0.05)

        assert provider._signing_in is False
        assert provider._sign_in_code is None
        res = provider._sign_in_results()
        assert res[0].title == "Sign in to GitHub"
        assert poll_cancel_checks == []
    finally:
        provider.shutdown()

    # Part B: optimistic mark_as_read survives immediate refresh & shutdown stops poll predicate
    def fake_mark_as_read(_cls: type[Any], _nid: str, token: str = "") -> None:
        return None

    def fake_fetch_n42(_cls: type[Any], _token: str) -> list[dict[str, Any]]:
        return [{"id": "n42", "title": "Issue 42", "repository": "o/r", "type": "Issue", "unread": True}]

    monkeypatch.setattr(gh_mod.GitHubDataManager, "mark_as_read", classmethod(fake_mark_as_read))
    monkeypatch.setattr(gh_mod.GitHubDataManager, "fetch_all_notifications", classmethod(fake_fetch_n42))

    provider2 = gh_mod.GithubNotificationsProvider({"prefix": "gh", "token": "tok"})
    refreshed2 = threading.Event()
    provider2.request_refresh = refreshed2.set
    try:
        provider2.get_results("gh ")
        assert refreshed2.wait(2.0)
        item = [r for r in provider2.get_results("gh ") if r.action_data.get("notification_id") == "n42"][0]
        provider2.execute_context_menu_action("mark_read", item)
        provider2.execute_context_menu_action("refresh", item)
        refreshed2.clear()
        provider2.get_results("gh ")
        assert refreshed2.wait(2.0)
        after = [r for r in provider2.get_results("gh ") if r.action_data.get("notification_id") == "n42"][0]
        assert after.action_data["unread"] is False
    finally:
        provider2.shutdown()

    # Part C: shutdown() cancels poll_for_token predicate immediately
    poll_started = threading.Event()
    poll_cancel_pred: list[Callable[[], bool]] = []

    def instant_request_code() -> dict[str, Any]:
        return {"device_code": "dev2", "user_code": "WXYZ-5678", "verification_uri": "https://github.com/login/device"}

    def capturing_poll(_dc: str, _iv: int, _ok: Any, _err: Any, is_cancelled: Callable[[], bool]) -> None:
        poll_cancel_pred.append(is_cancelled)
        poll_started.set()

    monkeypatch.setattr(gh_mod.auth, "request_device_code", instant_request_code)
    monkeypatch.setattr(gh_mod.auth, "poll_for_token", capturing_poll)

    provider3 = gh_mod.GithubNotificationsProvider({"prefix": "gh", "token": ""})
    try:
        provider3.execute(
            ProviderResult(title="Sign in", provider="github_notifications", action_data={"action": "sign_in"})
        )
        assert poll_started.wait(2.0)
        assert len(poll_cancel_pred) == 1
        assert poll_cancel_pred[0]() is False
        provider3.shutdown()
        assert poll_cancel_pred[0]() is True
    finally:
        provider3.shutdown()


# ---------------------------------------------------------------------------
# QLP-14: HackerNewsProvider cancelled fetch never poisons memory or disk cache
# ---------------------------------------------------------------------------


def test_qlp14_hacker_news_cancelled_fetch_never_poisons_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_file = tmp_path / "hacker_news.json"
    monkeypatch.setattr(hn_mod, "_CACHE_FILE", str(cache_file))

    rss_xml = (
        b"<?xml version='1.0'?><rss><channel>"
        b"<item><title>Story 1</title><link>https://example.com/1</link><description>Points: 10 Comments: 2</description></item>"
        b"<item><title>Story 2</title><link>https://example.com/2</link><description>Points: 20 Comments: 5</description></item>"
        b"</channel></rss>"
    )

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

    def fake_hn_urlopen(_req: Any, timeout: float = 10) -> _FakeResp:
        return _FakeResp(rss_xml)

    monkeypatch.setattr(hn_mod.urllib.request, "urlopen", fake_hn_urlopen)

    provider = hn_mod.HackerNewsProvider({"prefix": "hn"})
    try:
        # Direct _fetch_rss with cancel set returns None, NOT []
        ev = threading.Event()
        ev.set()
        assert provider._fetch_rss("frontpage", "", ev) is None

        # Background fetch cancelled via on_deactivate must not poison memory or disk cache
        entered = threading.Event()
        release = threading.Event()

        def blocking_fetch_rss(topic: str, keyword: str, cancel_event: Any) -> list[dict[str, Any]] | None:
            entered.set()
            release.wait(2.0)
            if cancel_event and cancel_event.is_set():
                return None
            return [
                {
                    "title": "Story 1",
                    "link": "https://example.com/1",
                    "creator": "",
                    "date": "",
                    "points": 10,
                    "comments": 1,
                    "comments_url": "",
                }
            ]

        monkeypatch.setattr(provider, "_fetch_rss", blocking_fetch_rss)
        res = provider.get_results("hn frontpage")
        assert res[0].is_loading is True
        assert entered.wait(2.0)

        provider.on_deactivate()
        release.set()
        time.sleep(0.05)

        assert "frontpage:" not in provider._cache
        assert not cache_file.exists()

        # Successful fetch populates memory + atomic disk cache
        entered.clear()
        release.set()
        refreshed = threading.Event()
        provider.request_refresh = refreshed.set
        provider.get_results("hn frontpage")
        assert refreshed.wait(2.0)
        assert "frontpage:" in provider._cache
        assert cache_file.exists()
        assert "frontpage:" in json.loads(cache_file.read_text(encoding="utf-8"))
    finally:
        provider.shutdown()


# ---------------------------------------------------------------------------
# QLP-15: BinanceProvider fetch errors never stall loading spinner
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("timed out"),
        json.JSONDecodeError("bad json", "{", 0),
        RuntimeError("unexpected socket reset"),
    ],
)
def test_qlp15_binance_errors_never_stall_loader(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def failing_urlopen(_req: Any, timeout: float = 5) -> Any:
        raise exc

    monkeypatch.setattr(binance_mod.urllib.request, "urlopen", failing_urlopen)

    provider = binance_mod.BinanceProvider({"prefix": "bn", "pairs": ["BTC/USDT"]})
    refreshed = threading.Event()
    provider.request_refresh = refreshed.set
    try:
        res1 = provider.get_results("bn ")
        assert res1[0].is_loading is True
        assert refreshed.wait(2.0), "request_refresh() must still fire on unexpected fetch exception"
        assert provider._is_fetching is False

        res2 = provider.get_results("bn ")
        assert res2[0].is_loading is False
        assert res2[0].title == "Crypto prices unavailable"
    finally:
        provider.shutdown()


# ---------------------------------------------------------------------------
# QLP-16: WindowSwitcherProvider marshals rescan & COM checks to GUI thread
# ---------------------------------------------------------------------------


def test_qlp16_window_switcher_never_calls_rescan_or_com_on_worker_thread(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    gui_thread = qapp.thread()
    rescan_threads: list[QThread | None] = []
    com_threads: list[QThread | None] = []

    class _FakeWin:
        def __init__(self, hwnd: int, title: str) -> None:
            self.hwnd = hwnd
            self.title = title
            self.process_name = "editor.exe"

        def get_title(self) -> str:
            return self.title

        def is_taskbar_window(self) -> bool:
            com_threads.append(QThread.currentThread())
            return True

    class _FakeTM:
        keep_cloaked_tasks = False

        def __init__(self) -> None:
            self._wins: dict[int, _FakeWin] = {}

        def is_initialized(self) -> bool:
            return False

        def rescan_windows(self) -> None:
            rescan_threads.append(QThread.currentThread())
            self._wins = {101: _FakeWin(101, "My Editor")}

        def get_windows(self) -> dict[int, _FakeWin]:
            return dict(self._wins)

        def get_window(self, hwnd: int) -> _FakeWin | None:
            return self._wins.get(hwnd)

    fake_tm = _FakeTM()

    def fake_tm_instance(_cls: type[Any]) -> _FakeTM:
        return fake_tm

    monkeypatch.setattr(ws_mod.TaskbarWindowManager, "instance", classmethod(fake_tm_instance))
    monkeypatch.setattr(ws_mod, "enum_windows", lambda: [101])

    provider = ws_mod.WindowSwitcherProvider({"prefix": "w"})
    refreshed = threading.Event()
    provider.request_refresh = refreshed.set

    worker_res: list[ProviderResult] = []
    worker_done = threading.Event()

    def run_on_worker() -> None:
        worker_res.extend(provider.get_results("w "))
        worker_done.set()

    try:
        t = threading.Thread(target=run_on_worker)
        t.start()
        assert worker_done.wait(2.0)
        t.join(2.0)

        # Must NOT have called rescan_windows or is_taskbar_window on worker thread
        assert worker_res[0].is_loading is True
        assert rescan_threads == []
        assert com_threads == []

        # Pump GUI event loop -> queued signal runs rescan & COM check strictly on GUI thread
        _wait_until(refreshed.is_set)
        assert rescan_threads == [gui_thread]
        assert com_threads == [gui_thread]

        # Now worker thread serves snapshot cleanly without touching rescan/COM again
        worker_res.clear()
        worker_done.clear()
        t2 = threading.Thread(target=run_on_worker)
        t2.start()
        assert worker_done.wait(2.0)
        t2.join(2.0)
        assert [r.title for r in worker_res] == ["My Editor"]
        assert len(com_threads) == 1
    finally:
        provider.shutdown()


# ---------------------------------------------------------------------------
# QLP-17: FileSearchProvider Everything SDK lock, ADODB cleanup, timer cleanup, cancel
# ---------------------------------------------------------------------------


def test_qlp17_file_search_everything_lock_adodb_finally_timer_and_cancel(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: Everything DLL calls serialized and Everything_Reset runs in finally even on cancel
    in_dll = 0
    max_in_dll = 0
    reset_calls = 0

    class _FakeDll:
        def Everything_GetMajorVersion(self) -> int:
            nonlocal in_dll, max_in_dll
            in_dll += 1
            max_in_dll = max(max_in_dll, in_dll)
            time.sleep(0.03)
            in_dll -= 1
            return 1

        def Everything_SetSearchW(self, _q: str) -> None:
            pass

        def Everything_SetMax(self, _m: int) -> None:
            pass

        def Everything_SetOffset(self, _o: int) -> None:
            pass

        def Everything_SetRequestFlags(self, _f: int) -> None:
            pass

        def Everything_SetSort(self, _s: int) -> None:
            pass

        def Everything_QueryW(self, _w: bool) -> bool:
            nonlocal in_dll, max_in_dll
            in_dll += 1
            max_in_dll = max(max_in_dll, in_dll)
            time.sleep(0.03)
            in_dll -= 1
            return True

        def Everything_GetNumResults(self) -> int:
            return 1

        def Everything_GetResultFullPathNameW(self, _i: int, buf: Any, _n: int) -> None:
            buf.value = r"C:\tmp\demo.txt"

        def Everything_IsFolderResult(self, _i: int) -> bool:
            return False

        def Everything_GetResultSize(self, _i: int, _p: Any) -> bool:
            return False

        def Everything_Reset(self) -> None:
            nonlocal reset_calls
            reset_calls += 1

    backend = file_search_mod._EverythingBackend()
    backend._dll = _FakeDll()  # type: ignore[assignment]
    backend._available = True

    t1 = threading.Thread(target=lambda: backend.search("foo", 10))
    t2 = threading.Thread(target=lambda: backend.is_running())
    t1.start()
    t2.start()
    t1.join(2.0)
    t2.join(2.0)
    assert max_in_dll == 1
    assert reset_calls == 1

    # Part B: ADODB closes rs and conn on exception
    closed: list[str] = []

    class _FakeRS:
        EOF = False

        def Fields(self, _name: str) -> Any:
            raise RuntimeError("com error")

        def Close(self) -> None:
            closed.append("rs")

    class _FakeConn:
        def Open(self, _s: str) -> None:
            pass

        def Execute(self, _sql: str) -> _FakeRS:
            return _FakeRS()

        def Close(self) -> None:
            closed.append("conn")

    def fake_create_dispatch(_prog: str) -> _FakeConn:
        return _FakeConn()

    monkeypatch.setattr(file_search_mod, "create_dispatch", fake_create_dispatch)
    ws_backend = file_search_mod._WindowsSearchBackend()
    assert ws_backend.search("test") == []
    assert closed == ["rs", "conn"]

    # Part C: IPC timer stopped on re-arm and on_deactivate, and cancel stops preview stat loop
    provider = file_search_mod.FileSearchProvider({"prefix": "f", "backend": "everything"})
    try:
        provider._wait_for_everything_ipc(retries=5, interval=5000)
        first_timer = provider._ipc_poll_timer
        assert first_timer is not None and first_timer.isActive()
        provider._wait_for_everything_ipc(retries=5, interval=5000)
        assert not first_timer.isActive()
        second_timer = provider._ipc_poll_timer
        assert second_timer is not None and second_timer.isActive()

        provider.on_deactivate()
        assert provider._ipc_poll_timer is None
        assert not second_timer.isActive()

        # Cancel skips os.stat preview loop
        stat_calls = 0

        def boom_stat(_p: str) -> Any:
            nonlocal stat_calls
            stat_calls += 1
            raise AssertionError("os.stat should not run when cancelled")

        monkeypatch.setattr(file_search_mod.os, "stat", boom_stat)
        cancel = threading.Event()
        cancel.set()
        assert provider.get_results("f report", cancel_event=cancel) == []
        assert stat_calls == 0
    finally:
        provider.shutdown()


# ---------------------------------------------------------------------------
# QLP-18: AppsProvider COM init/uninit, worker interruption/shutdown, LaunchHistory lock & atomic save
# ---------------------------------------------------------------------------


def test_qlp18_apps_description_worker_com_shutdown_and_atomic_history(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    com_events: list[str] = []
    monkeypatch.setattr(apps_mod, "CoInitialize", lambda: com_events.append("init") or 0)
    monkeypatch.setattr(apps_mod, "CoUninitialize", lambda: com_events.append("uninit"))

    # Make PackageManager fail to verify CoInitialize/CoUninitialize still balance
    worker = apps_mod.DescriptionResolverWorker([("CPL App", "CPL::id::name", "Desc")])
    emitted: list[dict[str, str]] = []
    worker.descriptions_ready.connect(emitted.append)
    worker.start()
    assert worker.wait(2000)
    QCoreApplication.processEvents()
    assert com_events == ["init", "uninit"]
    assert emitted == [{"CPL::id::name": "Desc"}]

    # AppDescriptions.shutdown stops active worker cleanly and AppsProvider.shutdown disconnects
    descriptions = apps_mod.AppDescriptions()
    monkeypatch.setattr(apps_mod.AppDescriptions, "_instance", descriptions)
    provider = apps_mod.AppsProvider({})
    provider._history._recent_file = str(tmp_path / "recent.json")
    started = threading.Event()

    def slow_lnk(_path: str) -> str:
        started.set()
        time.sleep(0.05)
        return "desc"

    lnk = tmp_path / "app.lnk"
    lnk.write_bytes(b"")
    monkeypatch.setattr(apps_mod, "_get_lnk_description", slow_lnk)
    provider.start_description_resolution([("A", str(lnk), None), ("B", str(lnk), None)])
    assert started.wait(2.0)
    provider.shutdown()
    descriptions.shutdown()
    assert descriptions._worker is None
    assert provider.request_refresh is None

    # LaunchHistory atomic save & thread safety
    replaces: list[str] = []
    orig_replace = apps_mod.os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replaces.append(str(dst))
        orig_replace(src, dst)

    monkeypatch.setattr(apps_mod.os, "replace", spy_replace)
    provider._history.record("Notepad", r"C:\Windows\notepad.exe")
    assert replaces and replaces[-1].endswith("recent.json")
    assert "Notepad::C:\\Windows\\notepad.exe" in provider._history.data


# ---------------------------------------------------------------------------
# QLP-19: CurrencyProvider retries after cooldown/deactivate, refreshes after 12h, atomic cache
# ---------------------------------------------------------------------------


def test_qlp19_currency_recovers_after_error_and_refreshes_expired_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_file = tmp_path / "currency_rates.json"
    monkeypatch.setattr(currency_mod, "_CACHE_FILE", str(cache_file))
    monkeypatch.setattr(currency_mod, "_RETRY_COOLDOWN", 0.05)

    fetch_count = 0

    def fake_fetch(self: Any) -> dict[str, float] | None:
        nonlocal fetch_count
        fetch_count += 1
        if fetch_count == 1:
            return None
        return {"USD": 1.1, "GBP": 0.85}

    monkeypatch.setattr(currency_mod.CurrencyProvider, "_fetch_rates", fake_fetch)

    provider = currency_mod.CurrencyProvider({"prefix": "cur"})
    refreshed = threading.Event()
    provider.request_refresh = refreshed.set
    try:
        # Cancel short-circuit
        ev = threading.Event()
        ev.set()
        assert provider.get_results("cur 100 usd eur", cancel_event=ev) == []
        assert fetch_count == 0

        # 1st attempt fails -> returns loading, then unavailable
        r1 = provider.get_results("cur 100 usd eur")
        assert r1[0].is_loading is True
        assert refreshed.wait(2.0)
        assert provider.get_results("cur 100 usd eur")[0].title == "Currency rates unavailable"

        # After cooldown expires, retries and recovers!
        time.sleep(0.08)
        refreshed.clear()
        r2 = provider.get_results("cur 100 usd eur")
        assert r2[0].is_loading is True
        assert refreshed.wait(2.0)
        conv = provider.get_results("cur 100 eur usd")
        assert "USD" in conv[0].title
        assert cache_file.exists()

        # Simulate 12h expiry -> triggers fresh fetch (does not latch!)
        provider._rates_timestamp = time.time() - (currency_mod._CACHE_MAX_AGE + 10)
        provider._last_attempt = time.monotonic() - 10.0
        refreshed.clear()
        provider.get_results("cur 100 eur usd")
        assert refreshed.wait(2.0)
        assert fetch_count == 3
    finally:
        provider.shutdown()


# ---------------------------------------------------------------------------
# QLP-20: PortViewerProvider bounded timeout, no blind retry, cancel & session cache
# ---------------------------------------------------------------------------


def test_qlp20_port_viewer_timeout_single_attempt_cancel_and_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_calls = 0
    captured_timeouts: list[Any] = []

    def timeout_run(*_args: Any, **kwargs: Any) -> Any:
        nonlocal run_calls
        run_calls += 1
        captured_timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd="netstat", timeout=kwargs.get("timeout", 5))

    monkeypatch.setattr(port_viewer_mod.subprocess, "run", timeout_run)
    assert port_viewer_mod._read_netstat() == []
    assert run_calls == 1
    assert captured_timeouts == [port_viewer_mod._NETSTAT_TIMEOUT]

    # Cancel event skips netstat and session cache avoids re-running netstat on every keystroke
    netstat_calls = 0

    def fake_read_netstat() -> list[port_viewer_mod._NetstatEntry]:
        nonlocal netstat_calls
        netstat_calls += 1
        return [
            port_viewer_mod._NetstatEntry("tcp", "0.0.0.0:8080", 8080, "0.0.0.0:0", 0, "LISTENING", 1234),
        ]

    monkeypatch.setattr(port_viewer_mod, "_read_netstat", fake_read_netstat)
    monkeypatch.setattr(port_viewer_mod, "snapshot_processes", lambda: [SimpleNamespace(pid=1234, exe="node.exe")])

    provider = port_viewer_mod.PortViewerProvider({"prefix": "pv"})
    cancel = threading.Event()
    cancel.set()
    assert provider.get_results("pv 8080", cancel_event=cancel) == []
    assert netstat_calls == 0

    r1 = provider.get_results("pv 80")
    r2 = provider.get_results("pv 8080")
    assert netstat_calls == 1
    assert "8080" in r1[0].title and "8080" in r2[0].title

    provider.on_deactivate()
    provider.get_results("pv 8080")
    assert netstat_calls == 2


# ---------------------------------------------------------------------------
# QLP-21: SnippetsProvider cancel_edit/on_deactivate, UTF-16 surrogates, timer shutdown
# ---------------------------------------------------------------------------


def test_qlp21_snippets_edit_reset_surrogate_pairs_and_timer_lifecycle(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snippets_file = tmp_path / "snippets.json"
    monkeypatch.setattr(snippets_mod, "_SNIPPETS_FILE", str(snippets_file))

    sent_scans: list[int] = []

    def fake_send_input(arr: Any) -> int:
        for inp in arr:
            sent_scans.append(inp.ki.wScan)
        return len(arr)

    monkeypatch.setattr(snippets_mod, "SendInput", fake_send_input)

    # Non-BMP emoji U+1F600 must encode to UTF-16 surrogate pair 0xD83D, 0xDE00 (down + up each)
    snippets_mod._send_unicode_string("A\U0001f600")
    assert sent_scans == [ord("A"), ord("A"), 0xD83D, 0xD83D, 0xDE00, 0xDE00]

    provider = snippets_mod.SnippetsProvider({"prefix": "sn", "type_delay": 30})
    try:
        provider.handle_preview_action(
            "save_snippet",
            ProviderResult(title="New", provider="snippets"),
            {"title": "Greet", "content": "Hello"},
        )
        res = [r for r in provider.get_results("sn ") if r.action_data.get("snippet_id")][0]

        # Enter edit mode, then on_deactivate must clear _editing_id so execute works again!
        provider.execute_context_menu_action("edit", res)
        assert provider._editing_id == res.action_data["snippet_id"]
        provider.on_deactivate()
        assert provider._editing_id is None

        # Same for cancel_edit()
        provider.execute_context_menu_action("edit", res)
        provider.cancel_edit()
        assert provider._editing_id is None

        # execute() schedules typing that survives on_deactivate() (popup closing) but is cancelled by shutdown()
        sent_scans.clear()
        assert provider.execute(res) is True
        provider.on_deactivate()
        wait(80)
        assert len(sent_scans) == len("Hello") * 2

        # shutdown() cancels pending typing timer
        sent_scans.clear()
        provider._type_delay = 100
        assert provider.execute(res) is True
        provider.shutdown()
        wait(150)
        assert sent_scans == []
    finally:
        provider.shutdown()


# ---------------------------------------------------------------------------
# QLP-22: WebSearchProvider immutable global _ENGINES & safe fallback when google removed
# ---------------------------------------------------------------------------


def test_qlp22_web_search_does_not_mutate_global_engines_and_safe_google_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before_keys = set(web_search_mod._ENGINES.keys())
    opened: list[str] = []

    def fake_shell_open(url: str) -> None:
        opened.append(url)

    monkeypatch.setattr(web_search_mod, "shell_open", fake_shell_open)

    provider = web_search_mod.WebSearchProvider(
        {
            "prefix": "?",
            "remove_engines": ["google"],
            "custom_engines": [
                {
                    "engine": "kagi",
                    "name": "Kagi",
                    "url": "https://kagi.com/search?q={}",
                    "icon": "",
                    "description": "Search with Kagi",
                }
            ],
        }
    )

    assert set(web_search_mod._ENGINES.keys()) == before_keys
    assert "google" in web_search_mod._ENGINES
    assert "kagi" not in web_search_mod._ENGINES

    results = provider.get_results("? hello")
    ddg = [r for r in results if r.action_data.get("engine") == "duckduckgo"][0]
    assert provider.execute(ddg) is True
    assert opened == ["https://duckduckgo.com/?q=hello"]

    # Unknown engine when google was removed falls back safely without KeyError
    unknown = ProviderResult(title="x", provider="web_search", action_data={"query": "hello", "engine": "missing"})
    assert provider.execute(unknown) is True
    assert len(opened) == 2


# ---------------------------------------------------------------------------
# QLP-23: VSCodeProvider closes SQLite on error, escapes URI chars, respects cancel_event
# ---------------------------------------------------------------------------


def test_qlp23_vscode_closes_sqlite_handles_special_uri_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Path with '#' and '?' requires proper Path.as_uri() percent-encoding
    weird_dir = tmp_path / "dir#1"
    weird_dir.mkdir()
    db_path = weird_dir / "state.vscdb"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE ItemTable (key TEXT, value TEXT)")
    conn.execute(
        "INSERT INTO ItemTable VALUES ('history.recentlyOpenedPathsList', ?)",
        (json.dumps({"entries": [{"folderUri": "file:///C:/code/demo"}]}),),
    )
    conn.commit()
    conn.close()

    provider = vscode_mod.VSCodeProvider({"prefix": "vs", "state_storage_path": str(db_path)})
    res = provider.get_results("vs ")
    assert any(r.title == "demo" for r in res)

    # Pre-cancelled returns [] without opening SQLite
    cancel = threading.Event()
    cancel.set()
    assert provider.get_results("vs ", cancel_event=cancel) == []

    # OperationalError during execute MUST still close the SQLite connection
    closed = False

    class _FailingConn:
        def set_progress_handler(self, *_a: Any) -> None:
            pass

        def cursor(self) -> Any:
            class _Cur:
                def execute(self, _sql: str) -> None:
                    raise sqlite3.OperationalError("database is locked")

            return _Cur()

        def close(self) -> None:
            nonlocal closed
            closed = True

    def fake_connect(*_a: Any, **_kw: Any) -> _FailingConn:
        return _FailingConn()

    monkeypatch.setattr(vscode_mod.sqlite3, "connect", fake_connect)
    assert provider._get_recents() == []
    assert closed is True


# ---------------------------------------------------------------------------
# QLP-24: BookmarksProvider doesn't cache parse errors, copies WAL, detects deleted sources
# ---------------------------------------------------------------------------


def test_qlp24_bookmarks_parse_error_not_cached_wal_copied_and_deletion_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: Chromium parse error not cached even if mtime stays identical
    bm_file = tmp_path / "Bookmarks"
    bm_file.write_text("{corrupt json", encoding="utf-8")
    fixed_mtime = bm_file.stat().st_mtime

    provider = bookmarks_mod.BookmarksProvider({"prefix": "bm", "browser": "chrome"})
    monkeypatch.setattr(provider, "_get_sources", lambda: [("chrome", str(bm_file))])

    r1 = provider.get_results("bm ")
    assert r1[0].title == "No bookmarks found"
    assert provider._loaded is False
    assert str(bm_file) not in provider._last_mtime

    bm_file.write_text(
        json.dumps(
            {
                "roots": {
                    "bookmark_bar": {
                        "type": "folder",
                        "name": "Bar",
                        "children": [{"type": "url", "name": "Docs", "url": "https://example.com"}],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    os.utime(bm_file, (fixed_mtime, fixed_mtime))

    r2 = provider.get_results("bm ")
    assert any(r.title == "Docs" for r in r2)
    assert provider._loaded is True

    # Deleted source detected by _needs_reload()
    def no_sources() -> list[tuple[str, str]]:
        return []

    monkeypatch.setattr(provider, "_get_sources", no_sources)
    r3 = provider.get_results("bm ")
    assert r3[0].title == "No bookmarks found"

    # Part B: Firefox WAL companion copied so WAL-resident bookmark is visible
    ff_db = tmp_path / "places.sqlite"
    conn = sqlite3.connect(ff_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT)")
    conn.execute("CREATE TABLE moz_bookmarks (id INTEGER PRIMARY KEY, type INTEGER, fk INTEGER, title TEXT)")
    conn.execute("INSERT INTO moz_places VALUES (1, 'https://wal.example.com')")
    conn.execute("INSERT INTO moz_bookmarks VALUES (1, 1, 1, 'WAL Bookmark')")
    conn.commit()
    try:
        ok, items = provider._parse_firefox(str(ff_db))
        assert ok is True
        assert any(it["title"] == "WAL Bookmark" for it in items)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# QLP-25: SshProvider and WindowsTerminalProvider generation fence & atomic SSH write
# ---------------------------------------------------------------------------


def test_qlp25_ssh_and_windows_terminal_deactivate_race_and_atomic_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: SshProvider deactivate mid-discovery must not publish stale _hosts or set _loaded=True
    ssh_cfg = tmp_path / "config"
    ssh_cfg.write_text("Host prod\n    HostName 192.0.2.50\n    User admin\n", encoding="utf-8")

    ssh_entered = threading.Event()
    ssh_release = threading.Event()
    orig_parse = ssh_mod._parse_ssh_config

    def slow_parse(path: str) -> list[dict[str, Any]]:
        ssh_entered.set()
        ssh_release.wait(2.0)
        return orig_parse(path)

    monkeypatch.setattr(ssh_mod, "_parse_ssh_config", slow_parse)
    ssh_provider = ssh_mod.SshProvider({"prefix": "ssh", "ssh_config_path": str(ssh_cfg)})

    t = threading.Thread(target=lambda: ssh_provider.get_results("ssh "))
    t.start()
    assert ssh_entered.wait(2.0)
    ssh_provider.on_deactivate()
    ssh_release.set()
    t.join(2.0)

    assert ssh_provider._loaded is False
    assert ssh_provider._hosts == []

    # Atomic SSH write uses os.replace
    replaces: list[str] = []
    orig_replace = ssh_mod.os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replaces.append(str(dst))
        orig_replace(src, dst)

    monkeypatch.setattr(ssh_mod.os, "replace", spy_replace)
    assert ssh_mod._write_ssh_entry(str(ssh_cfg), "prod", {"host": "prod", "hostname": "192.0.2.99", "user": "ops"})
    assert replaces and replaces[-1] == str(ssh_cfg)
    assert "192.0.2.99" in ssh_cfg.read_text(encoding="utf-8")

    # Part B: WindowsTerminalProvider deactivate mid-discovery must not revive _loaded
    wt_entered = threading.Event()
    wt_release = threading.Event()

    def fake_find_settings(_pkg: str) -> str:
        return str(tmp_path / "settings.json")

    def fake_find_wt(_pkg: str) -> str:
        return "wt.exe"

    monkeypatch.setattr(wt_mod, "_find_settings_path", fake_find_settings)
    monkeypatch.setattr(wt_mod, "_find_wt_executable", fake_find_wt)

    def slow_profiles(_path: str) -> tuple[list[dict[str, Any]], str]:
        wt_entered.set()
        wt_release.wait(2.0)
        return [{"name": "PowerShell", "guid": "{1}", "commandline": "pwsh.exe"}], "{1}"

    monkeypatch.setattr(wt_mod, "_load_profiles", slow_profiles)
    wt_provider = wt_mod.WindowsTerminalProvider({"prefix": "wt"})

    t2 = threading.Thread(target=lambda: wt_provider.get_results("wt "))
    t2.start()
    assert wt_entered.wait(2.0)
    wt_provider.on_deactivate()
    wt_release.set()
    t2.join(2.0)

    assert wt_provider._loaded is False
    assert wt_provider._terminals == []
