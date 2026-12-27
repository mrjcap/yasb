# pyright: reportPrivateUsage=false

import contextlib
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from email.message import Message
from typing import Any

import pytest

from core.services.github.api import GitHubDataManager, NotificationsCallback


class FakeTimer:
    """Thread-safe QTimer stand-in for testing timer lifecycle races."""

    def __init__(self, on_stop: Callable[[], None] | None = None) -> None:
        self._interval = 0
        self._active = False
        self._on_stop = on_stop
        self.stop_calls = 0
        self.start_calls = 0
        self.timeout = _FakeSignal()

    def interval(self) -> int:
        return self._interval

    def setInterval(self, interval: int) -> None:
        self._interval = interval

    def start(self) -> None:
        self._active = True
        self.start_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1
        self._active = False
        if self._on_stop is not None:
            self._on_stop()

    def isActive(self) -> bool:
        return self._active


class _FakeSignal:
    def __init__(self) -> None:
        self.slots: list[Callable[[], None]] = []

    def connect(self, slot: Callable[[], None]) -> None:
        self.slots.append(slot)


def wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = threading.Event()
    elapsed = 0.0
    step = 0.005
    while elapsed < timeout:
        if predicate():
            return
        deadline.wait(step)
        elapsed += step
    assert predicate()


@pytest.fixture
def reset_manager(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    fresh: dict[str, Any] = {
        "_shared_data": [],
        "_callbacks": [],
        "_timer": None,
        "_timer_interval": 300000,
        "_token": None,
        "_only_unread": True,
        "_max_notification": 50,
        "_reason_filters": None,
        "_show_comment_count": False,
        "_fetch_running": False,
        "_request": 0,
        "_error": "",
        "_rejected": False,
        "_token_session": 0,
        "_in_flight_read_ids": set(),
        "_in_flight_mark_all_read": False,
        "_syncing_read_counts": {},
        "_syncing_mark_all_count": 0,
    }
    for name, value in fresh.items():
        monkeypatch.setattr(GitHubDataManager, name, value)
    monkeypatch.setattr("core.services.github.api.QTimer", FakeTimer)
    yield
    GitHubDataManager.stop()


def _notif(nid: str, *, unread: bool = True) -> dict[str, Any]:
    return {
        "id": nid,
        "repository": "owner/repo",
        "title": f"Notification {nid}",
        "type": "Issue",
        "url": f"https://github.com/owner/repo/issues/{nid}",
        "unread": unread,
        "reason": "mention",
        "comment_count": None,
        "updated_at": "2026-10-29T08:00:00Z",
    }


# ---- GH-1: Optimistic mark_as_read / mark_all_as_read vs in-flight fetch ----


def test_gh1_inflight_fetch_cannot_regress_mark_as_read_and_clears_fetch_running(
    reset_manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch_call = 0
    second_fetch_started = threading.Event()
    release_second_fetch = threading.Event()
    patch_done = threading.Event()

    def fake_fetch(token: str, *_args: Any) -> list[dict[str, Any]]:
        nonlocal fetch_call
        fetch_call += 1
        if fetch_call == 1:
            return [_notif("1", unread=True), _notif("2", unread=True)]
        if fetch_call == 2:
            second_fetch_started.set()
            assert release_second_fetch.wait(3.0)
            # Stale snapshot taken before mark_as_read("1"), plus a brand new item "3"
            return [_notif("1", unread=True), _notif("2", unread=True), _notif("3", unread=True)]
        # Third fresh fetch after PATCH finished: new activity on "1"
        return [_notif("1", unread=True), _notif("2", unread=True), _notif("3", unread=True)]

    def fake_urlopen(req: urllib.request.Request, timeout: float) -> contextlib.nullcontext[None]:
        assert req.get_method() == "PATCH"
        patch_done.set()
        return contextlib.nullcontext()

    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(fake_fetch))
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    GitHubDataManager.initialize("tok-1")
    wait_until(lambda: not GitHubDataManager.get_state()[0] and len(GitHubDataManager.get_data()) == 2)

    # Start fetch #2 and block it mid-flight
    GitHubDataManager.refresh()
    assert second_fetch_started.wait(3.0)
    assert GitHubDataManager.get_state()[0] is True

    # Optimistically mark "1" read while fetch #2 is in-flight, and let PATCH finish before fetch #2 returns
    GitHubDataManager.mark_as_read("1", token="tok-1")
    assert patch_done.wait(3.0)
    wait_until(lambda: not GitHubDataManager._syncing_read_counts)

    by_id_before = {item["id"]: item["unread"] for item in GitHubDataManager.get_data()}
    assert by_id_before == {"1": False, "2": True}

    # Release stale in-flight fetch #2
    release_second_fetch.set()
    wait_until(lambda: not GitHubDataManager.get_state()[0])

    # "1" must NOT regress back to unread=True, new item "3" is kept, and _fetch_running cleared cleanly
    by_id_after = {item["id"]: item["unread"] for item in GitHubDataManager.get_data()}
    assert by_id_after == {"1": False, "2": True, "3": True}
    assert GitHubDataManager.get_state() == (False, "", False)

    # Subsequent fresh refresh still runs and clears _fetch_running cleanly
    GitHubDataManager.refresh()
    wait_until(lambda: fetch_call == 3 and not GitHubDataManager.get_state()[0])
    assert GitHubDataManager.get_state() == (False, "", False)
    assert {item["id"]: item["unread"] for item in GitHubDataManager.get_data()} == {
        "1": True,
        "2": True,
        "3": True,
    }


def test_gh1_inflight_fetch_cannot_regress_mark_all_as_read(
    reset_manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch_call = 0
    second_fetch_started = threading.Event()
    release_second_fetch = threading.Event()
    put_done = threading.Event()

    def fake_fetch(token: str, *_args: Any) -> list[dict[str, Any]]:
        nonlocal fetch_call
        fetch_call += 1
        if fetch_call == 1:
            return [_notif("1", unread=True), _notif("2", unread=True)]
        second_fetch_started.set()
        assert release_second_fetch.wait(3.0)
        return [_notif("1", unread=True), _notif("2", unread=True)]

    def fake_urlopen(req: urllib.request.Request, timeout: float) -> contextlib.nullcontext[None]:
        assert req.get_method() == "PUT"
        put_done.set()
        return contextlib.nullcontext()

    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(fake_fetch))
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    GitHubDataManager.initialize("tok-1")
    wait_until(lambda: not GitHubDataManager.get_state()[0] and len(GitHubDataManager.get_data()) == 2)

    GitHubDataManager.refresh()
    assert second_fetch_started.wait(3.0)

    GitHubDataManager.mark_all_as_read("tok-1")
    assert put_done.wait(3.0)
    wait_until(lambda: GitHubDataManager._syncing_mark_all_count == 0)

    release_second_fetch.set()
    wait_until(lambda: not GitHubDataManager.get_state()[0])

    assert [item["unread"] for item in GitHubDataManager.get_data()] == [False, False]
    assert GitHubDataManager.get_state() == (False, "", False)


def test_gh1_refetch_while_patch_syncing_does_not_regress_read_state(
    reset_manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_started = threading.Event()
    release_patch = threading.Event()
    fetch_calls = 0

    def fake_fetch(token: str, *_args: Any) -> list[dict[str, Any]]:
        nonlocal fetch_calls
        fetch_calls += 1
        return [_notif("1", unread=True), _notif("2", unread=True)]

    def fake_urlopen(req: urllib.request.Request, timeout: float) -> contextlib.nullcontext[None]:
        patch_started.set()
        assert release_patch.wait(3.0)
        return contextlib.nullcontext()

    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(fake_fetch))
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    GitHubDataManager.initialize("tok-1")
    wait_until(lambda: fetch_calls == 1 and not GitHubDataManager.get_state()[0])

    # Mark read, hold PATCH in-flight
    GitHubDataManager.mark_as_read("1", token="tok-1")
    assert patch_started.wait(3.0)

    # Fresh refresh runs BEFORE PATCH reaches GitHub (GitHub still returns unread=True)
    GitHubDataManager.refresh()
    wait_until(lambda: fetch_calls == 2 and not GitHubDataManager.get_state()[0])

    assert {item["id"]: item["unread"] for item in GitHubDataManager.get_data()} == {"1": False, "2": True}

    # Release PATCH and wait for sync tracking to clear
    release_patch.set()
    wait_until(lambda: not GitHubDataManager._syncing_read_counts)

    # A subsequent refresh after PATCH completion accepts server state
    GitHubDataManager.refresh()
    wait_until(lambda: fetch_calls == 3 and not GitHubDataManager.get_state()[0])
    assert {item["id"]: item["unread"] for item in GitHubDataManager.get_data()} == {"1": True, "2": True}


# ---- GH-2: set_token() under _lock resets state and invalidates in-flight fetches ----


def test_gh2_set_token_clears_stale_state_and_invalidates_inflight_fetch(
    reset_manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_fetch_started = threading.Event()
    release_old_fetch = threading.Event()
    new_fetch_started = threading.Event()
    release_new_fetch = threading.Event()
    old_calls = 0

    def fake_fetch(token: str, *_args: Any) -> list[dict[str, Any]]:
        nonlocal old_calls
        if token == "tok-old":
            old_calls += 1
            if old_calls == 1:
                return [_notif("old-1", unread=True)]
            old_fetch_started.set()
            assert release_old_fetch.wait(3.0)
            return [_notif("stale-old-2", unread=True)]
        if token == "tok-new":
            new_fetch_started.set()
            assert release_new_fetch.wait(3.0)
            return [_notif("new-1", unread=True)]
        return []

    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(fake_fetch))

    GitHubDataManager.initialize("tok-old")
    wait_until(lambda: not GitHubDataManager.get_state()[0] and len(GitHubDataManager.get_data()) == 1)

    # Seed error/rejected state and start an in-flight fetch for tok-old
    with GitHubDataManager._lock:
        GitHubDataManager._error = "stale error"
        GitHubDataManager._rejected = True

    GitHubDataManager.refresh()
    assert old_fetch_started.wait(3.0)
    req_before = GitHubDataManager._request

    # Switch token via set_token(): must clear stale data/error/rejected and bump _request under _lock
    GitHubDataManager.set_token("tok-new")
    assert new_fetch_started.wait(3.0)

    assert GitHubDataManager.get_token() == "tok-new"
    assert GitHubDataManager.get_data() == []
    assert GitHubDataManager.get_state() == (True, "", False)
    assert GitHubDataManager._request > req_before

    # Release the stale tok-old fetch first: it must be dropped
    release_old_fetch.set()
    threading.Event().wait(0.05)
    assert GitHubDataManager.get_data() == []
    assert GitHubDataManager.get_state() == (True, "", False)

    # Release tok-new fetch: applies cleanly
    release_new_fetch.set()
    wait_until(lambda: not GitHubDataManager.get_state()[0])
    assert [item["id"] for item in GitHubDataManager.get_data()] == ["new-1"]
    assert GitHubDataManager.get_state() == (False, "", False)


def test_gh2_set_token_empty_clears_state_and_notifies_callbacks(
    reset_manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_fetch(_token: str, *_args: Any) -> list[dict[str, Any]]:
        raise urllib.error.HTTPError("https://api.github.com/notifications", 401, "Unauthorized", Message(), None)

    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(fake_fetch))

    snapshots: list[list[dict[str, Any]]] = []
    GitHubDataManager.register_callback(lambda data: snapshots.append(data))
    GitHubDataManager.initialize("tok-rejected")
    wait_until(lambda: not GitHubDataManager.get_state()[0] and GitHubDataManager.get_state()[2] is True)

    snapshots.clear()
    GitHubDataManager.set_token("")

    assert GitHubDataManager.get_token() == ""
    assert GitHubDataManager.get_data() == []
    assert GitHubDataManager.get_state() == (False, "", False)
    assert snapshots == [[]]


def test_gh2_set_token_same_token_preserves_data_while_refreshing(
    reset_manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    second_started = threading.Event()
    release_second = threading.Event()

    def fake_fetch(_token: str, *_args: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return [_notif("1", unread=True)]
        second_started.set()
        assert release_second.wait(3.0)
        return [_notif("1", unread=True), _notif("2", unread=True)]

    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(fake_fetch))

    GitHubDataManager.initialize("tok-1")
    wait_until(lambda: calls == 1 and not GitHubDataManager.get_state()[0])

    GitHubDataManager.set_token("tok-1")
    assert second_started.wait(3.0)
    # Same token must not wipe existing cached data before the refresh finishes
    assert [item["id"] for item in GitHubDataManager.get_data()] == ["1"]

    release_second.set()
    wait_until(lambda: calls == 2 and not GitHubDataManager.get_state()[0])
    assert [item["id"] for item in GitHubDataManager.get_data()] == ["1", "2"]


# ---- GH-3: unregister_callback() atomically stops timer without racing register_callback() ----


def test_gh3_unregister_callback_stops_timer_under_lock(reset_manager: None) -> None:
    lock_held_on_stop: list[bool] = []
    callbacks_on_stop: list[int] = []

    def on_stop() -> None:
        lock_held_on_stop.append(GitHubDataManager._lock.locked())
        callbacks_on_stop.append(len(GitHubDataManager._callbacks))

    timer = FakeTimer(on_stop=on_stop)
    timer.start()

    def cb(_data: list[dict[str, Any]]) -> None:
        return None

    GitHubDataManager.register_callback(cb)
    with GitHubDataManager._lock:
        GitHubDataManager._timer = timer  # type: ignore[assignment]

    GitHubDataManager.unregister_callback(cb)

    assert GitHubDataManager._timer is None
    assert lock_held_on_stop == [True]
    assert callbacks_on_stop == [0]


def test_gh3_unregister_callback_does_not_stop_timer_after_concurrent_register(
    reset_manager: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(lambda *_args: []))

    for _ in range(100):
        GitHubDataManager.stop()
        with GitHubDataManager._lock:
            GitHubDataManager._callbacks.clear()
            GitHubDataManager._token = None

        cb_old: NotificationsCallback = lambda _data: None
        cb_new: NotificationsCallback = lambda _data: None

        GitHubDataManager.register_callback(cb_old)
        GitHubDataManager.initialize("tok-1")
        wait_until(lambda: not GitHubDataManager.get_state()[0])

        barrier = threading.Barrier(2)

        def unregister_old() -> None:
            barrier.wait()
            GitHubDataManager.unregister_callback(cb_old)

        def register_and_init_new() -> None:
            barrier.wait()
            GitHubDataManager.register_callback(cb_new)
            GitHubDataManager.initialize("tok-1")

        t1 = threading.Thread(target=unregister_old)
        t2 = threading.Thread(target=register_and_init_new)
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert not t1.is_alive() and not t2.is_alive()

        # Regardless of interleaving, cb_new is still registered and the timer must remain active
        with GitHubDataManager._lock:
            assert cb_new in GitHubDataManager._callbacks
            assert GitHubDataManager._timer is not None
            assert GitHubDataManager._timer.isActive()
