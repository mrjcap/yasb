"""Windows Update Agent COM interfaces (wuapi.h)."""

from ctypes import HRESULT, POINTER
from typing import TYPE_CHECKING, Any

from comtypes import COMMETHOD, GUID, IUnknown

IID_ISearchCompletedCallback = GUID("{88AEE058-D4B0-4725-A2F1-814A67AE964C}")


# https://learn.microsoft.com/en-us/windows/win32/api/wuapi/nn-wuapi-isearchcompletedcallback
class ISearchCompletedCallback(IUnknown):
    _iid_ = IID_ISearchCompletedCallback
    _methods_ = [
        COMMETHOD(
            [],
            HRESULT,
            "Invoke",
            (["in"], POINTER(IUnknown), "searchJob"),
            (["in"], POINTER(IUnknown), "callbackArgs"),
        ),
    ]

    if TYPE_CHECKING:

        def Invoke(self, searchJob: Any, callbackArgs: Any) -> int: ...
