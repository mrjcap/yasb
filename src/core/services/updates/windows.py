"""Windows Update's pending updates, through the Windows Update Agent's COM API."""

import contextlib
import logging
import time
import traceback
from ctypes import COMError
from typing import Any

import comtypes
from comtypes import IUnknown

from core.utils.shell_utils import shell_open
from core.utils.win32.bindings.ole32 import CoInitialize, CoUninitialize, create_dispatch
from core.utils.win32.bindings.wuapi import ISearchCompletedCallback
from core.utils.win32.constants import DISP_E_EXCEPTION

NAME = "Windows Update"
# Updates not yet installed, leaving out the ones hidden in Settings
SEARCH = "IsInstalled=0 and IsHidden=0"
SEARCH_TIMEOUT_S = 180.0
_POLL_INTERVAL_S = 0.1


class _SearchCallback(comtypes.COMObject):
    _com_interfaces_ = [ISearchCompletedCallback]

    def ISearchCompletedCallback_Invoke(self, _this: Any, _search_job: Any, _callback_args: Any) -> int:
        return 0


def installed() -> bool:
    return True


def _search() -> dict[str, Any]:
    # COM objects must be released before CoUninitialize, so they stay local and are explicitly cleared in finally
    session: Any = None
    searcher: Any = None
    callback: Any = None
    callback_unk: Any = None
    job: Any = None
    search_result: Any = None
    found: Any = None
    update: Any = None
    identity: Any = None
    articles: Any = None
    categories: Any = None
    category_item: Any = None
    system_info: Any = None
    try:
        session = create_dispatch("Microsoft.Update.Session")
        searcher = session.CreateUpdateSearcher()
        if hasattr(searcher, "BeginSearch") and hasattr(searcher, "EndSearch"):
            callback = _SearchCallback()
            callback_unk = callback.QueryInterface(IUnknown)
            job = searcher.BeginSearch(SEARCH, callback_unk, None)
            deadline = time.monotonic() + SEARCH_TIMEOUT_S
            while not job.IsCompleted:
                if time.monotonic() >= deadline:
                    with contextlib.suppress(COMError):
                        job.RequestAbort()
                    with contextlib.suppress(COMError):
                        job.CleanUp()
                    raise TimeoutError("Windows Update timed out.")
                time.sleep(_POLL_INTERVAL_S)
            search_result = searcher.EndSearch(job)
            with contextlib.suppress(COMError):
                job.CleanUp()
        else:
            search_result = searcher.Search(SEARCH)
        found = search_result.Updates
        updates: list[dict[str, Any]] = []
        for index in range(found.Count):
            update = found.Item(index)
            identity = update.Identity
            articles = update.KBArticleIDs
            kb = ", ".join(f"KB{articles.Item(i)}" for i in range(articles.Count))
            # Its classification, such as "Security Updates" or "Drivers"; the other categories name products
            categories = update.Categories
            category = ""
            for i in range(categories.Count):
                category_item = categories.Item(i)
                if str(category_item.Type) == "UpdateClassification":
                    category = str(category_item.Name)
                    category_item = None
                    break
                category_item = None
            updates.append(
                {
                    "id": str(identity.UpdateID),
                    "name": str(update.Title),
                    "category": category,
                    "kb": kb,
                    "severity": str(update.MsrcSeverity or ""),
                    "downloaded": bool(update.IsDownloaded),
                    "installedVersion": "",
                    "availableVersion": "",
                }
            )
            categories = None
            articles = None
            identity = None
            update = None
        system_info = create_dispatch("Microsoft.Update.SystemInfo")
        restart = bool(system_info.RebootRequired)
        return {"updates": updates, "restartRequired": restart}
    finally:
        system_info = None
        category_item = None
        categories = None
        articles = None
        identity = None
        update = None
        found = None
        search_result = None
        job = None
        callback_unk = None
        callback = None
        searcher = None
        session = None


def check() -> dict[str, Any]:
    """The pending updates and whether Windows waits for a restart, as {updates, restartRequired}.

    Raises RuntimeError with what went wrong.
    """
    result = CoInitialize()
    failure: str | None = None
    try:
        return _search()
    except TimeoutError as error:
        failure = str(error) or "Windows Update timed out."
        if error.__traceback__ is not None:
            traceback.clear_frames(error.__traceback__)
            error.__traceback__ = None
    except COMError as error:
        if error.hresult == DISP_E_EXCEPTION:
            failure = "Could not reach Windows Update. Check the internet connection."
        else:
            logging.error("Could not check Windows Update\n%s", traceback.format_exc())
            failure = "Could not check Windows Update."
        # Clear traceback frames before CoUninitialize() so no STA COM proxies survive teardown
        if error.__traceback__ is not None:
            traceback.clear_frames(error.__traceback__)
            error.__traceback__ = None
    except Exception as error:
        logging.error("Could not check Windows Update\n%s", traceback.format_exc())
        failure = "Could not check Windows Update."
        if error.__traceback__ is not None:
            traceback.clear_frames(error.__traceback__)
            error.__traceback__ = None
    finally:
        if result >= 0:
            CoUninitialize()
    raise RuntimeError(failure or "Could not check Windows Update.")


def open_settings() -> None:
    """Windows installs its own updates, from Windows Update in Settings."""
    shell_open("ms-settings:windowsupdate")
