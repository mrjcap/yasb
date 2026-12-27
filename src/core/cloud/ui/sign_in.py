from functools import partial
from typing import Any

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from core.cloud.api import ApiClient, ApiError, Call, approve_uri
from core.cloud.constants import BAD_SIGN_IN, DEVICE_CODE_TTL_S, DEVICE_POLL_INTERVAL_S, EXPIRED_CODE_APP
from core.cloud.workers import device_name
from core.utils.shell_utils import shell_open

POLL_INTERVAL_MS = DEVICE_POLL_INTERVAL_S * 1000
POLL_TIMEOUT_MS = DEVICE_CODE_TTL_S * 1000


class SignInFlow(QObject):
    """Emits exactly one of `signed_in` or `failed` per attempt."""

    code_ready = pyqtSignal(str)  # user_code, for the waiting screen
    signed_in = pyqtSignal(dict)  # the token payload
    failed = pyqtSignal(str, str)  # message, dialog title

    def __init__(self, api: ApiClient, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._api = api
        self._device_code = ""
        self._verification_uri = ""
        self._elapsed_ms = 0
        self._attempt = 0
        self._active_call: Call | None = None

        self._poll = QTimer(self)
        self._poll.setInterval(POLL_INTERVAL_MS)
        self._poll.timeout.connect(self._tick)

    def start(self) -> None:
        self.cancel()
        attempt = self._attempt
        call = self._api.request_device_code(device_name())
        self._active_call = call
        call.succeeded.connect(partial(self._on_code, attempt, call))
        call.failed.connect(partial(self._on_code_failed, attempt, call))
        call.finished.connect(partial(self._clear_call, call))

    def _clear_call(self, call: Call) -> None:
        if self._active_call is call:
            self._active_call = None

    def _on_code_failed(self, attempt: int, call: Call, error: ApiError) -> None:
        self._clear_call(call)
        if attempt != self._attempt:
            return
        self.failed.emit(str(error), "Could Not Sign In")

    def cancel(self) -> None:
        self._attempt += 1
        self._poll.stop()
        self._device_code = ""
        self._verification_uri = ""
        call, self._active_call = self._active_call, None
        if call is not None:
            call.abort()

    def open_browser(self) -> None:
        if self._verification_uri:
            shell_open(self._verification_uri)

    def _on_code(self, attempt: int, call: Call, payload: dict[str, Any]) -> None:
        self._clear_call(call)
        if attempt != self._attempt:
            return

        self._device_code = str(payload.get("device_code") or "")
        if not self._device_code:
            # Without it there is nothing to poll for. Starting anyway put a blank code on
            # screen and waited forever, which is the one outcome this class promises not to
            # have: exactly one of signed_in or failed, per attempt.
            self.failed.emit(BAD_SIGN_IN, "Could Not Sign In")
            return

        # Refused rather than opened when it is not on our own site - see approve_uri. Treated
        # as a failed attempt rather than carrying on: there would be no browser to approve in
        # and no address to reach it at, so polling would only spin until the code expired -
        # the same dead wait the missing device_code above exists to prevent.
        self._verification_uri = approve_uri(payload)
        if not self._verification_uri:
            self._device_code = ""
            self.failed.emit(BAD_SIGN_IN, "Could Not Sign In")
            return

        self._elapsed_ms = 0
        self.code_ready.emit(payload.get("user_code", ""))
        if attempt != self._attempt:
            return
        self.open_browser()
        self._poll.start()

    def _tick(self) -> None:
        if not self._device_code:
            self._poll.stop()
            return

        self._elapsed_ms += POLL_INTERVAL_MS
        if self._elapsed_ms >= POLL_TIMEOUT_MS:
            self.cancel()
            self.failed.emit(EXPIRED_CODE_APP, "Request Expired")
            return

        if self._active_call is not None:
            return

        attempt = self._attempt
        call = self._api.poll_device_token(self._device_code)
        self._active_call = call
        call.succeeded.connect(partial(self._on_token, attempt, call))
        call.failed.connect(partial(self._on_poll_failed, attempt, call))
        call.finished.connect(partial(self._clear_call, call))

    def _on_token(self, attempt: int, call: Call, payload: dict[str, Any]) -> None:
        self._clear_call(call)
        # A poll still in flight when cancel() ran lands here. The attempt generation and
        # cleared code say the attempt is over, so do not sign anyone in on the way out.
        if attempt != self._attempt or not self._device_code:
            return
        self.cancel()
        self.signed_in.emit(payload)

    def _on_poll_failed(self, attempt: int, call: Call, error: ApiError) -> None:
        self._clear_call(call)
        if attempt != self._attempt or not self._device_code:
            return
        # Still waiting, not a failure.
        if error.code in ("authorization_pending", "slow_down"):
            return
        self.cancel()
        message = {
            "access_denied": "The request was denied in the browser.",
            "expired_token": EXPIRED_CODE_APP,
        }.get(error.code, str(error))
        self.failed.emit(message, "Could Not Sign In")
