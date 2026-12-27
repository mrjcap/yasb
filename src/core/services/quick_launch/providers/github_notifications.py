import logging
import os
import threading
import time
import urllib.error
from typing import Any

from PyQt6.QtGui import QGuiApplication

from core.services.github import auth
from core.services.github.api import GitHubDataManager
from core.services.github.auth import get_saved_token
from core.services.quick_launch.base_provider import (
    BaseProvider,
    ProviderMenuAction,
    ProviderMenuActionResult,
    ProviderResult,
)
from core.services.quick_launch.providers.resources.icons import (
    GITHUB_CHECKSUITE,
    GITHUB_DEFAULT,
    GITHUB_DISCUSSION,
    GITHUB_ISSUE_CLOSED,
    GITHUB_ISSUE_OPEN,
    GITHUB_PR_CLOSED,
    GITHUB_PR_DRAFT,
    GITHUB_PR_MERGED,
    GITHUB_PR_OPEN,
    GITHUB_RELEASE,
    ICON_GITHUB,
)
from core.utils.shell_utils import shell_open
from core.utils.time_utils import get_relative_time

_REASON_LABELS: dict[str, str] = {
    "assign": "Assigned",
    "author": "Author",
    "comment": "Comment",
    "ci_activity": "CI Activity",
    "invitation": "Invitation",
    "manual": "Manual",
    "mention": "Mentioned",
    "review_requested": "Review requested",
    "security_alert": "Security alert",
    "state_change": "State change",
    "subscribed": "Subscribed",
    "team_mention": "Team mention",
    "approval_requested": "Approval requested",
}


def _resolve_icon(notification: dict[str, Any]) -> str:
    """Pick the right colored SVG icon for a notification."""
    ntype = notification.get("type", "")
    if ntype == "Issue":
        state = (notification.get("issue_state") or "").lower()
        return GITHUB_ISSUE_CLOSED if state == "closed" else GITHUB_ISSUE_OPEN
    elif ntype == "PullRequest":
        if notification.get("pull_request_is_merged"):
            return GITHUB_PR_MERGED
        pr_state = (notification.get("pull_request_state") or "").lower()
        if pr_state == "closed":
            return GITHUB_PR_CLOSED
        if notification.get("pull_request_is_draft"):
            return GITHUB_PR_DRAFT
        return GITHUB_PR_OPEN
    elif ntype == "Discussion":
        return GITHUB_DISCUSSION
    elif ntype == "Release":
        return GITHUB_RELEASE
    elif ntype == "CheckSuite":
        return GITHUB_CHECKSUITE
    return GITHUB_DEFAULT


class GithubNotificationsProvider(BaseProvider):
    """Browse GitHub notifications.

    Activate with the prefix (default ``gh``).
    Shows notifications grouped by unread/read status.
    Clicking opens in browser and marks as read.
    """

    name = "github_notifications"
    display_name = "GitHub"
    icon = ICON_GITHUB
    input_placeholder = "GitHub Notifications"

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._token_cfg: str = self.config.get("token", "env")
        self._lock = threading.Lock()
        self._shutdown = False

        # Local cache - uses GitHubDataManager for all API calls but keeps its own
        # immutable data copy. None means "not currently cached".
        self._cached_data: list[dict[str, Any]] | None = None
        self._fetching = False
        self._fetch_generation = 0
        self._active_fetch_gen: int | None = None
        self._fetch_error: str | None = None
        self._error_time: float = 0.0
        self._error_retry_ttl: float = 15.0
        self._cache_time: float = 0.0
        self._cache_ttl: float = 60.0  # Keep cache for 60 seconds after popup closes
        # Optimistic read-state protection while GitHub API read sync propagates
        self._optimistic_read_ids: dict[str, float] = {}
        self._optimistic_mark_all_ts: float = 0.0
        self._read_sync_grace: float = 30.0
        # A sign-in in progress: waiting for a code, then the code the user enters on GitHub
        self._signing_in = False
        self._sign_in_code: dict[str, str] | None = None
        self._sign_in_error = ""
        self._sign_in_session = 0
        self._connect_about_to_quit()

    def on_deactivate(self) -> None:
        """Clear transient error latch so reopening after an offline error retries cleanly."""
        with self._lock:
            self._fetch_error = None
            self._error_time = 0.0

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._sign_in_session += 1
            self._signing_in = False
            self._sign_in_code = None
            self._fetch_generation += 1
            self._fetching = False
            self._active_fetch_gen = None
            self._optimistic_read_ids.clear()
            self._optimistic_mark_all_ts = 0.0
        super().shutdown()

    def _emit_refresh(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            cb = self.request_refresh
        if cb:
            try:
                cb()
            except Exception:
                pass

    def _resolve_token(self) -> str:
        """Resolve the effective token at call time so OAuth tokens are picked up immediately."""
        if self._token_cfg == "env":
            return os.getenv("YASB_GITHUB_TOKEN", "") or GitHubDataManager.get_token() or get_saved_token()
        elif self._token_cfg:
            return self._token_cfg
        return GitHubDataManager.get_token() or get_saved_token() or os.getenv("YASB_GITHUB_TOKEN", "")

    def _apply_optimistic_reads_locked(self, data: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
        """Preserve in-flight local read marks across concurrent/immediate refreshes. Caller holds self._lock."""
        # Prune expired single-item read marks
        self._optimistic_read_ids = {
            nid: ts for nid, ts in self._optimistic_read_ids.items() if (now - ts) < self._read_sync_grace
        }
        mark_all_active = (
            self._optimistic_mark_all_ts > 0.0 and (now - self._optimistic_mark_all_ts) < self._read_sync_grace
        )
        if not mark_all_active:
            self._optimistic_mark_all_ts = 0.0

        result: list[dict[str, Any]] = []
        for raw_item in data:
            item = dict(raw_item)
            nid = item.get("id", "")
            if not item.get("unread"):
                self._optimistic_read_ids.pop(nid, None)
            elif mark_all_active or nid in self._optimistic_read_ids:
                item["unread"] = False
            result.append(item)
        return result

    def _fetch_in_background(self, gen: int | None = None) -> None:
        """Fetch notifications via GitHubDataManager in a generation-fenced background thread."""
        token = self._resolve_token()
        with self._lock:
            if self._shutdown:
                return
            target_gen = self._fetch_generation if gen is None else gen
            if target_gen != self._fetch_generation:
                return
            if self._fetching and self._active_fetch_gen == target_gen:
                return
            self._fetching = True
            self._active_fetch_gen = target_gen

        def _do_fetch() -> None:
            should_refresh = False
            try:
                data = GitHubDataManager.fetch_all_notifications(token)
                now = time.monotonic()
                trigger_bar_refresh = False
                with self._lock:
                    if not self._shutdown and target_gen == self._fetch_generation:
                        merged = self._apply_optimistic_reads_locked(data, now)
                        self._cached_data = merged
                        self._fetch_error = None
                        self._error_time = 0.0
                        self._cache_time = now
                        should_refresh = True
                        trigger_bar_refresh = any(n.get("unread") for n in merged)
                # Refresh bar widget so it picks up the latest data (only if there are unread items)
                if trigger_bar_refresh and token and token == GitHubDataManager.get_token():
                    GitHubDataManager.refresh()
            except urllib.error.HTTPError as e:
                logging.error("GitHub notifications provider: HTTP error: %s - %s", e.code, e.reason)
                with self._lock:
                    if not self._shutdown and target_gen == self._fetch_generation:
                        self._cached_data = None
                        self._cache_time = 0.0
                        self._fetch_error = f"HTTP {e.code}: {e.reason}"
                        self._error_time = time.monotonic()
                        should_refresh = True
            except urllib.error.URLError:
                logging.error("GitHub notifications provider: no internet connection.")
                with self._lock:
                    if not self._shutdown and target_gen == self._fetch_generation:
                        self._cached_data = None
                        self._cache_time = 0.0
                        self._fetch_error = "No internet connection"
                        self._error_time = time.monotonic()
                        should_refresh = True
            except Exception as e:
                logging.error("GitHub notifications provider: %s", e)
                with self._lock:
                    if not self._shutdown and target_gen == self._fetch_generation:
                        self._cached_data = None
                        self._cache_time = 0.0
                        self._fetch_error = str(e)
                        self._error_time = time.monotonic()
                        should_refresh = True
            finally:
                with self._lock:
                    if self._active_fetch_gen == target_gen:
                        self._fetching = False
                        self._active_fetch_gen = None
                if should_refresh:
                    self._emit_refresh()

        threading.Thread(target=_do_fetch, daemon=True).start()

    def match(self, text: str) -> bool:
        if self.prefix:
            stripped = text.strip()
            return stripped == self.prefix or stripped.startswith(self.prefix + " ")
        return True

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        token = self._resolve_token()
        with self._lock:
            if self._shutdown:
                return []
            signing_in = self._signing_in
        if not token or signing_in:
            return self._sign_in_results()

        now = time.monotonic()
        need_fetch_gen: int | None = None
        fetch_error: str | None = None
        notifications_snapshot: list[dict[str, Any]] | None = None

        with self._lock:
            # Expire transient error backoff so subsequent queries recover automatically
            if self._fetch_error is not None:
                if (now - self._error_time) < self._error_retry_ttl:
                    fetch_error = self._fetch_error
                else:
                    self._fetch_error = None
                    self._error_time = 0.0

            if fetch_error is None:
                # Invalidate stale successful cache
                if (
                    self._cached_data is not None
                    and self._cache_time > 0.0
                    and (now - self._cache_time) > self._cache_ttl
                ):
                    self._cached_data = None
                    self._cache_time = 0.0

                if self._cached_data is None:
                    if not (self._fetching and self._active_fetch_gen == self._fetch_generation):
                        need_fetch_gen = self._fetch_generation
                else:
                    notifications_snapshot = [dict(n) for n in self._cached_data]

        if fetch_error is not None:
            return [
                ProviderResult(
                    title="Failed to fetch notifications",
                    description=fetch_error,
                    icon_path=ICON_GITHUB,
                    provider=self.name,
                )
            ]

        if notifications_snapshot is None:
            if need_fetch_gen is not None:
                self._fetch_in_background(gen=need_fetch_gen)
            return [
                ProviderResult(
                    title="Fetching notifications...",
                    description="Loading from GitHub",
                    icon_path=ICON_GITHUB,
                    provider=self.name,
                    is_loading=True,
                )
            ]

        notifications = notifications_snapshot
        query = self.get_query_text(text).strip().lower()

        # Filter by query if user typed something after prefix
        if query:
            notifications = [
                n
                for n in notifications
                if query in n.get("title", "").lower()
                or query in n.get("repository", "").lower()
                or query in n.get("type", "").lower()
                or query in n.get("reason", "").lower()
            ]

        # Split into unread and read, sorted by most recent first
        unread = sorted(
            [n for n in notifications if n.get("unread")], key=lambda n: n.get("updated_at", ""), reverse=True
        )
        read = sorted(
            [n for n in notifications if not n.get("unread")], key=lambda n: n.get("updated_at", ""), reverse=True
        )

        results: list[ProviderResult] = []

        if unread:
            results.append(
                ProviderResult(
                    title="Unread",
                    provider=self.name,
                    is_separator=True,
                )
            )
            for n in unread:
                results.append(self._notification_to_result(n))

        if read:
            # Only show the "Read" separator when there are also unread items
            if unread:
                results.append(
                    ProviderResult(
                        title="Read",
                        provider=self.name,
                        is_separator=True,
                    )
                )
            for n in read:
                results.append(self._notification_to_result(n))

        if not results:
            return [
                ProviderResult(
                    title="No notifications",
                    description="You're all caught up!",
                    icon_path=ICON_GITHUB,
                    provider=self.name,
                )
            ]

        return results

    def execute(self, result: ProviderResult) -> bool | None:
        data = result.action_data
        action = data.get("action")

        if action == "sign_in":
            self._start_sign_in()
            return False
        if action == "enter_code":
            with self._lock:
                sign_in_code = dict(self._sign_in_code) if self._sign_in_code else None
            if sign_in_code:
                clipboard = QGuiApplication.clipboard()
                if clipboard is not None:
                    clipboard.setText(sign_in_code["user_code"])
                shell_open(sign_in_code["verification_uri"])
                return None
        if action == "cancel_sign_in":
            with self._lock:
                self._sign_in_session += 1
                self._signing_in = False
                self._sign_in_code = None
            return False

        url = data.get("url", "")
        notification_id = data.get("notification_id", "")

        if url:
            shell_open(url)

        # Mark as read via GitHub API and sync bar widget if same token
        if notification_id and data.get("unread"):
            now = time.monotonic()
            with self._lock:
                self._optimistic_read_ids[notification_id] = now
                if self._cached_data is not None:
                    self._cached_data = [
                        {**n, "unread": False} if n.get("id") == notification_id else n for n in self._cached_data
                    ]
            GitHubDataManager.mark_as_read(notification_id, token=self._resolve_token())

        return True

    def get_context_menu_actions(self, result: ProviderResult) -> list[ProviderMenuAction]:
        data = result.action_data
        actions: list[ProviderMenuAction] = []
        if data.get("url"):
            actions.append(ProviderMenuAction(id="copy_url", label="Copy URL"))
        if data.get("unread"):
            actions.append(ProviderMenuAction(id="mark_read", label="Mark as read"))
        actions.append(ProviderMenuAction(id="mark_all_read", label="Mark all as read", separator_before=True))
        actions.append(ProviderMenuAction(id="refresh", label="Refresh"))
        return actions

    def execute_context_menu_action(self, action_id: str, result: ProviderResult) -> ProviderMenuActionResult:
        data = result.action_data

        if action_id == "copy_url":
            url = data.get("url", "")
            if url:
                clipboard = QGuiApplication.clipboard()
                if clipboard:
                    clipboard.setText(url)
            return ProviderMenuActionResult()

        if action_id == "mark_read":
            nid = data.get("notification_id", "")
            if nid:
                now = time.monotonic()
                with self._lock:
                    self._optimistic_read_ids[nid] = now
                    if self._cached_data is not None:
                        self._cached_data = [
                            {**n, "unread": False} if n.get("id") == nid else n for n in self._cached_data
                        ]
                GitHubDataManager.mark_as_read(nid, token=self._resolve_token())
            return ProviderMenuActionResult(refresh_results=True)

        if action_id == "mark_all_read":
            now = time.monotonic()
            with self._lock:
                self._optimistic_mark_all_ts = now
                if self._cached_data is not None:
                    self._cached_data = [{**n, "unread": False} for n in self._cached_data]
            GitHubDataManager.mark_all_as_read(self._resolve_token())
            return ProviderMenuActionResult(refresh_results=True)

        if action_id == "refresh":
            with self._lock:
                self._fetch_generation += 1
                self._cached_data = None
                self._fetch_error = None
                self._error_time = 0.0
                self._cache_time = 0.0
            return ProviderMenuActionResult(refresh_results=True)

        return ProviderMenuActionResult()

    def _sign_in_results(self) -> list[ProviderResult]:
        with self._lock:
            signing_in = self._signing_in
            sign_in_code = dict(self._sign_in_code) if self._sign_in_code else None
            sign_in_error = self._sign_in_error

        if signing_in and sign_in_code:
            return [
                ProviderResult(
                    title=f"Enter {sign_in_code['user_code']} on GitHub",
                    description="Copies the code and opens GitHub, then this list updates on its own",
                    icon_path=ICON_GITHUB,
                    provider=self.name,
                    action_data={"action": "enter_code"},
                ),
                ProviderResult(
                    title="Cancel sign-in",
                    icon_path=ICON_GITHUB,
                    provider=self.name,
                    action_data={"action": "cancel_sign_in"},
                ),
            ]
        if signing_in:
            return [
                ProviderResult(
                    title="Connecting to GitHub...",
                    icon_path=ICON_GITHUB,
                    provider=self.name,
                    is_loading=True,
                )
            ]
        return [
            ProviderResult(
                title="Sign in to GitHub",
                description=sign_in_error or "Authorize YASB with a code on GitHub",
                icon_path=ICON_GITHUB,
                provider=self.name,
                action_data={"action": "sign_in"},
            )
        ]

    def _start_sign_in(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._sign_in_session += 1
            session = self._sign_in_session
            self._signing_in = True
            self._sign_in_code = None
            self._sign_in_error = ""

        def is_cancelled() -> bool:
            with self._lock:
                return self._shutdown or session != self._sign_in_session

        def finish(error: str = "") -> None:
            should_refresh = False
            with self._lock:
                if not self._shutdown and session == self._sign_in_session:
                    self._signing_in = False
                    self._sign_in_code = None
                    self._sign_in_error = error
                    self._cached_data = None
                    self._cache_time = 0.0
                    self._fetch_error = None
                    self._error_time = 0.0
                    self._fetch_generation += 1
                    should_refresh = True
            if should_refresh:
                self._emit_refresh()

        def run() -> None:
            try:
                code = auth.request_device_code()
            except RuntimeError as e:
                finish(str(e))
                return
            except Exception as e:
                finish(str(e))
                return
            if "device_code" not in code:
                finish(code.get("error_description") or "Could not start GitHub sign-in.")
                return
            with self._lock:
                if self._shutdown or session != self._sign_in_session:
                    return
                self._sign_in_code = {
                    "user_code": code["user_code"],
                    "verification_uri": code["verification_uri"],
                }
            self._emit_refresh()
            auth.poll_for_token(
                code["device_code"],
                int(code.get("interval", 5)),
                lambda _token: finish(),
                finish,
                is_cancelled,
            )

        threading.Thread(target=run, daemon=True).start()

    def get_query_text(self, text: str) -> str:
        if self.prefix and text.strip().startswith(self.prefix):
            return text.strip()[len(self.prefix) :].strip()
        return text.strip()

    def _notification_to_result(self, notification: dict[str, Any]) -> ProviderResult:
        """Convert a GitHub notification dict to a ProviderResult."""
        title = notification.get("title", "")
        repo = notification.get("repository", "")
        reason = _REASON_LABELS.get(notification.get("reason", ""), notification.get("reason", ""))
        updated_at = notification.get("updated_at", "")
        short_time = get_relative_time(updated_at, short=True)
        ntype = notification.get("type", "")

        # Build description: #number · repo · Reason   time
        desc_parts: list[str] = []
        # Try to extract number from URL
        url = notification.get("url", "")
        number = ""
        if url:
            # URLs like https://github.com/user/repo/pull/123
            parts = url.rstrip("/").split("/")
            if parts and parts[-1].isdigit():
                number = f"#{parts[-1]}"

        if number:
            desc_parts.append(number)
        if repo:
            desc_parts.append(repo)
        if reason:
            desc_parts.append(reason)
        desc = " · ".join(desc_parts)
        if short_time:
            desc = f"{desc}  {short_time}" if desc else short_time

        icon_svg = _resolve_icon(notification)

        return ProviderResult(
            title=f"{ntype}: {title}" if ntype else title,
            description=desc,
            icon_path=icon_svg,
            provider=self.name,
            action_data={
                "url": notification.get("url", ""),
                "notification_id": notification.get("id", ""),
                "unread": notification.get("unread", False),
            },
        )
