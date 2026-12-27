import logging
from threading import Condition, Event, Lock

from PyQt6.QtCore import QThread, pyqtSignal

from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.utils.win32.bindings.ole32 import CoInitialize, CoUninitialize


class QueryWorker(QThread):
    """Persistent single-thread query executor.

    A single thread stays alive for the lifetime of the service.
    New queries are submitted via `submit()` which cancels any
    in-progress or pending work and replaces the pending slot with
    the latest query, avoiding wasted work.
    """

    finished = pyqtSignal(str, list)

    def __init__(self) -> None:
        super().__init__()
        self._cond = Condition(Lock())
        self._pending: tuple[str, str, int, list[BaseProvider], Event] | None = None
        self._active_cancel: Event | None = None
        self._shutdown = False

    def _cancel_locked(self) -> None:
        if self._active_cancel is not None:
            self._active_cancel.set()
        if self._pending is not None:
            self._pending[4].set()
            self._pending = None

    def submit(self, query_id: str, text: str, max_results: int, providers: list[BaseProvider]) -> None:
        with self._cond:
            if self._shutdown:
                return
            self._cancel_locked()
            self._pending = (query_id, text, max_results, providers, Event())
            self._cond.notify()

    def cancel(self) -> None:
        with self._cond:
            self._cancel_locked()

    def shutdown(self) -> None:
        with self._cond:
            self._shutdown = True
            self._cancel_locked()
            self._cond.notify()

    def run(self) -> None:
        hr = CoInitialize()
        try:
            self._process_queue()
        finally:
            if hr >= 0:
                CoUninitialize()

    def _process_queue(self) -> None:
        try:
            while True:
                with self._cond:
                    self._active_cancel = None
                    while self._pending is None and not self._shutdown:
                        self._cond.wait()
                    if self._shutdown:
                        return
                    item = self._pending
                    if item is None:
                        continue
                    self._pending = None
                    query_id, text, max_results, providers, cancel_event = item
                    self._active_cancel = cancel_event

                self._run_query(query_id, text.lstrip(), max_results, providers, cancel_event)
        finally:
            with self._cond:
                self._active_cancel = None

    def _run_query(
        self,
        query_id: str,
        text: str,
        max_results: int,
        providers: list[BaseProvider],
        cancel_event: Event,
    ) -> None:
        if cancel_event.is_set():
            return
        all_results: list[ProviderResult] = []
        try:
            # Prefixed providers get exclusive handling (require prefix + space)
            for provider in providers:
                if cancel_event.is_set():
                    return
                if provider.prefix and text.startswith(provider.prefix + " "):
                    results = provider.get_results(text, cancel_event=cancel_event)[:max_results]
                    if not cancel_event.is_set():
                        self.finished.emit(query_id, results)
                    return

            # Non-prefixed providers contribute to combined results
            for provider in providers:
                if cancel_event.is_set():
                    return
                if provider.prefix:
                    continue
                if provider.match(text):
                    all_results.extend(provider.get_results(text, cancel_event=cancel_event))

            if not cancel_event.is_set():
                self.finished.emit(query_id, all_results[:max_results])
        except Exception:
            logging.exception("Query worker error")
            if not cancel_event.is_set():
                self.finished.emit(query_id, [])
