# pyright: reportPrivateUsage=false

from collections.abc import Callable, Iterator
from threading import Event
from typing import Any, override

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtGui import QGuiApplication

from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.services.quick_launch.search import QuickLaunchSearch
from core.services.quick_launch.service import QuickLaunchService
from core.services.quick_launch.workers import QueryWorker
from tests.support.qt import wait


def _until(condition: Callable[[], Any], timeout_ms: int = 2000) -> None:
    steps = max(1, timeout_ms // 10)
    for _ in range(steps):
        if condition():
            return
        wait(10)
    assert condition()


class _BlockingProvider(BaseProvider):
    """Test provider that records queries, blocks until released or cancelled, and captures cancel_event."""

    name = "blocking"
    display_name = "Blocking"

    def __init__(self, prefix: str = "*", *, release_on_cancel: bool = True) -> None:
        super().__init__(config={"prefix": prefix})
        self.release_on_cancel = release_on_cancel
        self.calls: list[tuple[str, Event | None]] = []
        self.entered = Event()
        self.release = Event()
        self.exited = Event()

    @override
    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event: Event | None = kwargs.get("cancel_event")
        self.calls.append((text, cancel_event))
        self.entered.set()
        if self.release_on_cancel and cancel_event is not None:
            while not self.release.is_set() and not cancel_event.is_set():
                cancel_event.wait(0.01)
        else:
            self.release.wait(2.0)
        self.exited.set()
        return [ProviderResult(title=f"result:{text}", provider=self.name)]

    @override
    def execute(self, result: ProviderResult) -> bool | None:
        return True


class _InstantProvider(BaseProvider):
    """Fast provider recording every executed query and its cancel_event."""

    name = "instant"
    display_name = "Instant"

    def __init__(self, prefix: str = "*") -> None:
        super().__init__(config={"prefix": prefix})
        self.calls: list[tuple[str, Event | None]] = []

    @override
    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event: Event | None = kwargs.get("cancel_event")
        self.calls.append((text, cancel_event))
        return [ProviderResult(title=f"instant:{text}", provider=self.name)]

    @override
    def execute(self, result: ProviderResult) -> bool | None:
        return True


@pytest.fixture
def worker(qapp: QGuiApplication) -> Iterator[QueryWorker]:
    w = QueryWorker()
    yield w
    w.shutdown()
    assert w.wait(2000), "QueryWorker failed to stop within 2s"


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


def _record_finished(
    worker: QueryWorker,
) -> list[tuple[str, list[ProviderResult]]]:
    emitted: list[tuple[str, list[ProviderResult]]] = []

    def _on_finished(qid: str, results: list[ProviderResult]) -> None:
        emitted.append((qid, results))

    worker.finished.connect(_on_finished)
    return emitted


def test_ql01_shutdown_before_start_prevents_queued_query_from_running(worker: QueryWorker) -> None:
    provider = _InstantProvider()
    emitted = _record_finished(worker)

    worker.submit("1", "hello", 10, [provider])
    worker.shutdown()
    worker.start()
    assert worker.wait(2000)

    assert provider.calls == []
    assert emitted == []


def test_ql01_shutdown_cancels_inflight_and_skips_pending_without_clearing_cancel(worker: QueryWorker) -> None:
    blocking = _BlockingProvider(release_on_cancel=False)
    emitted = _record_finished(worker)

    worker.start()
    worker.submit("1", "first", 10, [blocking])
    assert blocking.entered.wait(2.0), "Worker did not start first query"

    # Queue a newer query, then shut down while first query is still inside provider.
    worker.submit("2", "second", 10, [blocking])
    worker.shutdown()

    first_cancel = blocking.calls[0][1]
    assert first_cancel is not None
    assert first_cancel.is_set(), "shutdown() must keep in-flight cancel_event set"

    blocking.release.set()
    assert worker.wait(2000), "Worker failed to exit after shutdown()"
    QCoreApplication.processEvents()

    # Neither the cancelled in-flight query nor the queued second query may emit or run after shutdown.
    assert [text for text, _ in blocking.calls] == ["first"]
    assert first_cancel.is_set(), "Old query cancel_event must never be cleared"
    assert emitted == []


def test_ql01_submit_after_shutdown_is_ignored(worker: QueryWorker) -> None:
    provider = _InstantProvider()
    emitted = _record_finished(worker)

    worker.start()
    worker.shutdown()
    assert worker.wait(2000)

    worker.submit("1", "after-shutdown", 10, [provider])
    QCoreApplication.processEvents()
    assert provider.calls == []
    assert emitted == []


def test_ql01_superseded_query_cancel_event_is_never_cleared_when_next_query_runs(worker: QueryWorker) -> None:
    blocking = _BlockingProvider(release_on_cancel=False)
    instant = _InstantProvider()
    emitted = _record_finished(worker)

    worker.start()
    worker.submit("1", "slow", 10, [blocking])
    assert blocking.entered.wait(2.0)

    # Burst multiple newer queries while query 1 is running; intermediate query 2 must be skipped.
    worker.submit("2", "stale", 10, [instant])
    worker.submit("3", "latest", 10, [instant])

    q1_cancel = blocking.calls[0][1]
    assert q1_cancel is not None
    assert q1_cancel.is_set()

    blocking.release.set()
    _until(lambda: len(emitted) == 1)

    assert [text for text, _ in instant.calls] == ["latest"]
    q3_cancel = instant.calls[0][1]
    assert q3_cancel is not None
    assert q3_cancel is not q1_cancel
    assert not q3_cancel.is_set()
    assert q1_cancel.is_set(), "Starting query 3 must never clear query 1's cancel_event"
    assert emitted[0][0] == "3"
    assert [r.title for r in emitted[0][1]] == ["instant:latest"]


def test_ql01_cancel_drops_pending_unstarted_query(worker: QueryWorker) -> None:
    provider = _InstantProvider()
    emitted = _record_finished(worker)

    worker.submit("1", "queued", 10, [provider])
    worker.cancel()
    worker.start()

    # Submit a subsequent query to prove worker is still alive and healthy after cancel().
    worker.submit("2", "live", 10, [provider])
    _until(lambda: len(emitted) == 1)

    assert [text for text, _ in provider.calls] == ["live"]
    assert emitted[0][0] == "2"


def test_ql01_concurrent_submit_and_shutdown_never_runs_uncancelled_after_shutdown(qapp: QGuiApplication) -> None:
    for _ in range(25):
        w = QueryWorker()
        shutdown_done = Event()
        violations: list[str] = []

        class _CheckingProvider(BaseProvider):
            name = "checking"

            @override
            def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
                cancel_event: Event | None = kwargs.get("cancel_event")
                if shutdown_done.is_set() and (cancel_event is None or not cancel_event.is_set()):
                    violations.append(text)
                return [ProviderResult(title=text, provider=self.name)]

            @override
            def execute(self, result: ProviderResult) -> bool | None:
                return True

        provider = _CheckingProvider()
        w.start()
        w.submit("1", "q1", 10, [provider])
        w.submit("2", "q2", 10, [provider])
        w.shutdown()
        shutdown_done.set()
        assert w.wait(2000), "QueryWorker failed to terminate under concurrent submit+shutdown"
        assert violations == [], f"Uncancelled query ran after shutdown: {violations}"


def test_ql02_deactivate_cancels_inflight_query(isolated_service: QuickLaunchService) -> None:
    blocking = _BlockingProvider(release_on_cancel=True)
    isolated_service._providers = [blocking]

    search = QuickLaunchSearch()
    search._configure_timer.stop()
    try:
        search.search("slow query")
        assert search.property("loading") is True
        assert blocking.entered.wait(2.0), "Provider did not begin executing"

        cancel_event = blocking.calls[0][1]
        assert cancel_event is not None
        assert not cancel_event.is_set()

        state_changes = 0

        def _on_state_changed() -> None:
            nonlocal state_changes
            state_changes += 1

        search.stateChanged.connect(_on_state_changed)
        search.deactivate()

        assert cancel_event.is_set(), "deactivate() must cancel the in-flight worker query"
        assert blocking.exited.wait(2.0), "Provider should stop promptly upon cancellation"
        assert search.property("loading") is False
        assert state_changes >= 1
        assert search.property("results").rowCount() == 0
    finally:
        blocking.release.set()
        search.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


@pytest.mark.parametrize("empty_text", ["", "   "])
def test_ql02_empty_home_page_search_cancels_inflight_query(
    isolated_service: QuickLaunchService, empty_text: str
) -> None:
    blocking = _BlockingProvider(release_on_cancel=True)
    prefixed = _InstantProvider(prefix="=")
    isolated_service._providers = [blocking, prefixed]

    search = QuickLaunchSearch()
    search._configure_timer.stop()
    try:
        search.setProperty("homePage", True)
        search.search("slow query")
        assert search.property("loading") is True
        assert blocking.entered.wait(2.0), "Provider did not begin executing"

        cancel_event = blocking.calls[0][1]
        assert cancel_event is not None
        assert not cancel_event.is_set()

        # Returning to the home page via empty/whitespace text must cancel the in-flight query.
        search.search(empty_text)

        assert cancel_event.is_set(), "Empty home-page search must cancel the in-flight worker query"
        assert blocking.exited.wait(2.0), "Provider should stop promptly upon cancellation"
        assert search.property("loading") is False
        wait(50)
        model = search.property("results")
        assert model.rowCount() == 1
        assert model.result(0).title == "="
    finally:
        blocking.release.set()
        search.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
