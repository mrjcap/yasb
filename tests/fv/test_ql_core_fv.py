# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from collections.abc import Callable, Iterator
from threading import Event
from typing import Any, override

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

import core.services.quick_launch.service as ql_service_mod
from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.services.quick_launch.search import QuickLaunchSearch
from core.services.quick_launch.service import QuickLaunchService
from tests.support.qt import wait


def _until(condition: Callable[[], Any], timeout_ms: int = 2000) -> None:
    steps = max(1, timeout_ms // 10)
    for _ in range(steps):
        if condition():
            return
        wait(10)
    assert condition()


class _RecordingBlockingProvider(BaseProvider):
    """Provider that blocks on first query and records calls and shutdown order."""

    name = "recording_blocking"
    display_name = "Recording Blocking"

    def __init__(self, name: str = "p1", *, release_on_cancel: bool = False) -> None:
        super().__init__(config={"prefix": "*"})
        self.name = name
        self.release_on_cancel = release_on_cancel
        self.calls: list[tuple[str, Event | None, bool]] = []
        self.entered = Event()
        self.release = Event()
        self.exited = Event()
        self.shutdown_called = False

    @override
    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event: Event | None = kwargs.get("cancel_event")
        self.calls.append((text, cancel_event, self.shutdown_called))
        self.entered.set()
        if self.release_on_cancel and cancel_event is not None:
            while not self.release.is_set() and not cancel_event.is_set():
                cancel_event.wait(0.01)
        else:
            self.release.wait(2.0)
        self.exited.set()
        return [ProviderResult(title=f"{self.name}:{text}", provider=self.name)]

    @override
    def execute(self, result: ProviderResult) -> bool | None:
        return True

    @override
    def shutdown(self) -> None:
        self.shutdown_called = True
        super().shutdown()


class _RecordingInstantProvider(BaseProvider):
    """Fast provider that tracks invocations and shutdown state."""

    name = "recording_instant"
    display_name = "Recording Instant"

    def __init__(self, name: str = "p2") -> None:
        super().__init__(config={"prefix": "*"})
        self.name = name
        self.calls: list[tuple[str, bool]] = []
        self.shutdown_called = False

    @override
    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        self.calls.append((text, self.shutdown_called))
        return [ProviderResult(title=f"{self.name}:{text}", provider=self.name)]

    @override
    def execute(self, result: ProviderResult) -> bool | None:
        return True

    @override
    def shutdown(self) -> None:
        self.shutdown_called = True
        super().shutdown()


@pytest.fixture
def isolated_service(qapp: QGuiApplication) -> Iterator[QuickLaunchService]:
    prev = QuickLaunchService._instance
    if prev is not None:
        prev._stop_workers()
        QuickLaunchService._instance = None
    svc = QuickLaunchService.instance()
    yield svc
    svc._stop_workers()
    QuickLaunchService._instance = None


def _make_search() -> QuickLaunchSearch:
    search = QuickLaunchSearch()
    search._configure_timer.stop()
    return search


def _dispose_search(search: QuickLaunchSearch) -> None:
    search.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def test_qlc001_configure_providers_cancels_inflight_before_shutdown(
    isolated_service: QuickLaunchService,
) -> None:
    p1 = _RecordingBlockingProvider(name="old_p1", release_on_cancel=False)
    p2 = _RecordingInstantProvider(name="old_p2")
    isolated_service._providers = [p1, p2]
    isolated_service._providers_config = {"old": {"enabled": True}}

    search = _make_search()
    emitted_results: list[tuple[str, list[ProviderResult]]] = []
    isolated_service.query_finished.connect(lambda qid, res: emitted_results.append((qid, res)))
    try:
        search.search("query-old-gen")
        assert search.property("loading") is True
        assert p1.entered.wait(2.0), "Worker did not enter old_p1"

        cancel_event = p1.calls[0][1]
        assert cancel_event is not None
        assert not cancel_event.is_set()

        # Reconfiguring providers must cancel the in-flight query before shutting down old providers.
        isolated_service.configure_providers({"calculator": {"enabled": True, "prefix": "="}})

        assert cancel_event.is_set(), "configure_providers() must cancel in-flight query"
        assert p1.shutdown_called is True
        assert p2.shutdown_called is True
        assert search.property("loading") is False

        p1.release.set()
        assert p1.exited.wait(2.0)
        wait(50)

        # Retired p2 must never be invoked and no stale result may be emitted or accepted.
        assert p2.calls == []
        assert emitted_results == []
        assert search.property("results").rowCount() == 0
    finally:
        p1.release.set()
        _dispose_search(search)


def test_qlc002_superseding_query_from_other_search_clears_loading(
    isolated_service: QuickLaunchService,
) -> None:
    p1 = _RecordingBlockingProvider(name="blocking", release_on_cancel=True)
    isolated_service._providers = [p1]

    s1 = _make_search()
    s2 = _make_search()
    s1_loading_history: list[bool] = []
    s1.stateChanged.connect(lambda: s1_loading_history.append(bool(s1.property("loading"))))
    try:
        s1.search("first")
        assert s1.property("loading") is True
        assert p1.entered.wait(2.0)

        # A second QuickLaunchSearch (e.g. another monitor) supersedes s1's query.
        s2.search("second")
        assert s1.property("loading") is False, "Superseded search must not stay stuck loading"
        assert s2.property("loading") is True

        p1.release.set()
        _until(lambda: not s2.property("loading"))
        assert s1.property("loading") is False
        assert s1.property("results").rowCount() == 0
        assert s2.property("results").rowCount() == 1
        assert s2.property("results").result(0).title == "blocking:second"
    finally:
        p1.release.set()
        _dispose_search(s1)
        _dispose_search(s2)


def test_qlc002_self_supersede_does_not_flicker_loading_false(
    isolated_service: QuickLaunchService,
) -> None:
    p1 = _RecordingBlockingProvider(name="blocking", release_on_cancel=True)
    isolated_service._providers = [p1]

    s1 = _make_search()
    loading_history: list[bool] = []
    s1.stateChanged.connect(lambda: loading_history.append(bool(s1.property("loading"))))
    try:
        s1.search("a")
        assert p1.entered.wait(2.0)
        s1.search("ab")

        assert loading_history == [True, True], f"Self-supersede flickered loading: {loading_history}"
        p1.release.set()
        _until(lambda: not s1.property("loading"))
    finally:
        p1.release.set()
        _dispose_search(s1)


def test_qlc003_stop_workers_suppresses_late_query_finished_and_clears_loading(
    isolated_service: QuickLaunchService,
) -> None:
    p1 = _RecordingBlockingProvider(name="blocking", release_on_cancel=False)
    isolated_service._providers = [p1]

    s1 = _make_search()
    emitted: list[tuple[str, list[ProviderResult]]] = []
    isolated_service.query_finished.connect(lambda qid, res: emitted.append((qid, res)))
    try:
        s1.search("in-flight")
        assert s1.property("loading") is True
        assert p1.entered.wait(2.0)
        qid = s1._pending
        assert qid is not None

        isolated_service._stop_workers()
        assert s1.property("loading") is False

        # Simulate a late queued finished signal arriving after _stop_workers().
        isolated_service._on_query_finished(qid, [ProviderResult(title="late", provider="blocking")])
        assert emitted == []
        assert s1.property("results").rowCount() == 0

        # Submitting after stop must not leave the caller stuck or enqueue work.
        p1.release.set()
        assert p1.exited.wait(2.0)
    finally:
        p1.release.set()
        _dispose_search(s1)


def test_qlc004_idle_and_stale_search_deactivate_does_not_cancel_other_active_query(
    isolated_service: QuickLaunchService,
) -> None:
    p1 = _RecordingBlockingProvider(name="blocking", release_on_cancel=False)
    isolated_service._providers = [p1]

    s1 = _make_search()
    s2 = _make_search()
    try:
        # s1 has a stale/superseded pending id (not the active query).
        s1.search("old")
        assert p1.entered.wait(2.0)
        s1._pending = "stale-id"

        # s2 owns the active query.
        s2.search("active")
        assert s2.property("loading") is True
        active_id = s2._pending
        assert active_id == isolated_service._active_query_id

        # Deactivating s1 (stale pending id) must not cancel s2's active query.
        s1.deactivate()
        assert isolated_service._active_query_id == active_id
        assert s2.property("loading") is True

        # Empty home-page search on idle s1 must not cancel s2's active query.
        s1.setProperty("homePage", True)
        s1.search("")
        assert isolated_service._active_query_id == active_id
        assert s2.property("loading") is True

        # Closing s2 (the owner) DOES cancel its own active query.
        s2.deactivate()
        assert isolated_service._active_query_id is None
        assert s2.property("loading") is False
    finally:
        p1.release.set()
        _dispose_search(s1)
        _dispose_search(s2)


def test_qlc005_stop_workers_shuts_down_providers_and_disconnects_signals(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeApp(QObject):
        aboutToQuit = pyqtSignal()

    class _FakeStartApps(QObject):
        changed = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.loaded = False

    fake_app = _FakeApp()
    fake_start = _FakeStartApps()
    start_instance_calls = 0

    def fake_start_instance() -> _FakeStartApps:
        nonlocal start_instance_calls
        start_instance_calls += 1
        return fake_start

    monkeypatch.setattr(ql_service_mod.QGuiApplication, "instance", staticmethod(lambda: fake_app))
    monkeypatch.setattr(ql_service_mod.StartApps, "instance", staticmethod(fake_start_instance))

    p1 = _RecordingInstantProvider(name="apps")
    monkeypatch.setattr(ql_service_mod, "PROVIDER_REGISTRY", {"apps": lambda config=None: p1})

    svc = ql_service_mod.QuickLaunchService()
    assert fake_app.receivers(fake_app.aboutToQuit) == 1

    svc.configure_providers({"apps": {"enabled": True}})
    assert start_instance_calls == 1
    assert fake_start.receivers(fake_start.changed) == 1
    assert svc.providers == [p1]

    # Stop workers: must disconnect aboutToQuit and StartApps.changed without calling StartApps.instance() again,
    # and must shut down all active providers.
    svc._stop_workers()
    assert start_instance_calls == 1
    assert fake_app.receivers(fake_app.aboutToQuit) == 0
    assert fake_start.receivers(fake_start.changed) == 0
    assert svc._watching_apps is False
    assert svc._start_apps is None
    assert svc.providers == []
    assert p1.shutdown_called is True

    # Late StartApps updates after _stop_workers() must be ignored and not call StartApps.instance().
    svc._update_apps()
    svc._on_apps_loaded([("App", "path", None)])
    assert start_instance_calls == 1
    assert svc.apps == []
    assert svc.apps_loaded is False
