#include <windows.h>

#define WM_YASB_UNHOOK (WM_APP + 1)

// Global state
WNDPROC g_OldWndProc = NULL;
HANDLE g_hPipe = INVALID_HANDLE_VALUE;
HMODULE g_hModule = NULL;
CRITICAL_SECTION g_PipeCS;
volatile LONG g_Detaching = 0;
HANDLE g_hUnhookDoneEvent = NULL;
static volatile LONG g_ActiveCalls = 0;
static volatile LONG g_InitRunning = 0;
static volatile LONG g_WatchdogRunning = 0;
static volatile LONG g_UnhookSeq = 0;
static volatile LONG g_ActiveUnhookToken = 0;
static UINT WM_YASB_REATTACH = 0;

static bool DrainActiveCallsAndGrace() {
    bool drained = false;
    for (int i = 0; i < 200; i++) {
        if (InterlockedCompareExchange(&g_ActiveCalls, 0, 0) == 0) {
            drained = true;
            break;
        }
        Sleep(10);
    }
    if (!drained) {
        return false;
    }
    // Grace period so ManualSubclassProc's epilogue/ret completes before pages are unmapped.
    Sleep(50);
    return InterlockedCompareExchange(&g_ActiveCalls, 0, 0) == 0;
}

struct ActiveCallGuard {
    ActiveCallGuard() { InterlockedIncrement(&g_ActiveCalls); }
    ~ActiveCallGuard() { InterlockedDecrement(&g_ActiveCalls); }
};

DWORD WINAPI InitThread(LPVOID lpParam);

#define MAX_ICON_WIDTH 256
#define MAX_ICON_HEIGHT 256

#pragma pack(push, 1)
struct PipeMessageHeader {
    DWORD type; // 1 = text, 2 = COPYDATA
};

struct PipeCopyDataMessage {
    PipeMessageHeader header;
    DWORDLONG dwData;
    DWORD cbData; // size of NOTIFYICONDATA payload
    DWORD iconWidth;
    DWORD iconHeight;
    DWORD iconDataSize; // 0 = no icon, >0 = RGBA bytes follow
};

struct NOTIFYICONDATA32 {
    DWORD cbSize;
    DWORD hWnd;
    DWORD uID;
    DWORD uFlags;
    DWORD uCallbackMessage;
    DWORD hIcon;
    WCHAR szTip[128];
    DWORD dwState;
    DWORD dwStateMask;
    WCHAR szInfo[256];
    union {
        UINT uTimeout;
        UINT uVersion;
    } DUMMYUNIONNAME;
    WCHAR szInfoTitle[64];
    DWORD dwInfoFlags;
    GUID guidItem;
    DWORD hBalloonIcon;
};

struct SHELLTRAYDATA {
    DWORD dwSignature;
    DWORD dwMessage;
    NOTIFYICONDATA32 nid;
};
#pragma pack(pop)

void ConnectToPipe() {
    EnterCriticalSection(&g_PipeCS);
    if (InterlockedCompareExchange(&g_Detaching, 0, 0) == 0 && g_hPipe == INVALID_HANDLE_VALUE) {
        g_hPipe = CreateFileW(L"\\\\.\\pipe\\yasb_systray_monitor", GENERIC_WRITE, 0, NULL, OPEN_EXISTING,
                              FILE_FLAG_OVERLAPPED, NULL);
    }
    LeaveCriticalSection(&g_PipeCS);
}

bool ExtractIconRGBA(HICON hIcon, BYTE *&outRGBA, DWORD &outSize, DWORD &outWidth, DWORD &outHeight) {
    ICONINFO iconInfo = {};
    if (!GetIconInfo(hIcon, &iconInfo))
        return false;

    BITMAP bitmap = {};
    if (!GetObject(iconInfo.hbmColor, sizeof(bitmap), &bitmap)) {
        DeleteObject(iconInfo.hbmMask);
        DeleteObject(iconInfo.hbmColor);
        return false;
    }

    outWidth = (DWORD)bitmap.bmWidth;
    outHeight = (DWORD)bitmap.bmHeight;

    if (outWidth == 0 || outHeight == 0 || outWidth > MAX_ICON_WIDTH || outHeight > MAX_ICON_HEIGHT) {
        DeleteObject(iconInfo.hbmMask);
        DeleteObject(iconInfo.hbmColor);
        return false;
    }

    BITMAPINFOHEADER bitmapInfo = {};
    bitmapInfo.biSize = sizeof(bitmapInfo);
    bitmapInfo.biWidth = outWidth;
    bitmapInfo.biHeight = -(LONG)outHeight;
    bitmapInfo.biPlanes = 1;
    bitmapInfo.biBitCount = 32;
    bitmapInfo.biCompression = BI_RGB;

    DWORD pixelCount = outWidth * outHeight;
    outSize = pixelCount * 4;

    outRGBA = (BYTE *)HeapAlloc(GetProcessHeap(), 0, outSize);
    if (!outRGBA) {
        DeleteObject(iconInfo.hbmMask);
        DeleteObject(iconInfo.hbmColor);
        return false;
    }

    HDC hdc = CreateCompatibleDC(NULL);
    BOOL ok = GetDIBits(hdc, iconInfo.hbmColor, 0, outHeight, outRGBA, (BITMAPINFO *)&bitmapInfo, DIB_RGB_COLORS) ==
              (int)outHeight;

    bool isMaskBased = true;
    for (DWORD i = 0; i < pixelCount; i++) {
        if (outRGBA[i * 4 + 3] != 0) {
            isMaskBased = false;
            break;
        }
    }

    BYTE *maskBytes = NULL;
    BOOL maskOk = FALSE;
    if (isMaskBased && iconInfo.hbmMask) {
        maskBytes = (BYTE *)HeapAlloc(GetProcessHeap(), 0, outSize);
        if (maskBytes) {
            maskOk = GetDIBits(hdc, iconInfo.hbmMask, 0, outHeight, maskBytes, (BITMAPINFO *)&bitmapInfo,
                               DIB_RGB_COLORS) == (int)outHeight;
        }
    }
    DeleteDC(hdc);

    if (ok) {
        for (DWORD i = 0; i < pixelCount; i++) {
            BYTE b = outRGBA[i * 4 + 0];
            BYTE g = outRGBA[i * 4 + 1];
            BYTE r = outRGBA[i * 4 + 2];
            BYTE a = outRGBA[i * 4 + 3];

            if (isMaskBased) {
                if (maskOk && maskBytes) {
                    a = (maskBytes[i * 4] == 255) ? 0 : 255;
                } else {
                    a = 255; // mask fetch failed, assume fully opaque
                }
            }

            outRGBA[i * 4 + 0] = r;
            outRGBA[i * 4 + 1] = g;
            outRGBA[i * 4 + 2] = b;
            outRGBA[i * 4 + 3] = a;
        }
    } else {
        HeapFree(GetProcessHeap(), 0, outRGBA);
        outRGBA = NULL;
        outSize = 0;
        ok = FALSE;
    }

    if (maskBytes)
        HeapFree(GetProcessHeap(), 0, maskBytes);

    DeleteObject(iconInfo.hbmMask);
    DeleteObject(iconInfo.hbmColor);
    return ok;
}

void InternalWriteToPipe(void *buffer, DWORD totalSize) {
    if (InterlockedCompareExchange(&g_Detaching, 0, 0) != 0)
        return;

    ConnectToPipe();

    EnterCriticalSection(&g_PipeCS);
    if (InterlockedCompareExchange(&g_Detaching, 0, 0) == 0 && g_hPipe != INVALID_HANDLE_VALUE) {
        DWORD written;
        OVERLAPPED overlapped = {0};
        overlapped.hEvent = CreateEvent(NULL, TRUE, FALSE, NULL);

        if (overlapped.hEvent) {
            if (!WriteFile(g_hPipe, buffer, totalSize, &written, &overlapped)) {
                if (GetLastError() == ERROR_IO_PENDING) {
                    // Wait for a maximum of 500ms for the write to complete to avoid blocking Explorer UI
                    if (WaitForSingleObject(overlapped.hEvent, 500) != WAIT_OBJECT_0) {
                        CancelIoEx(g_hPipe, &overlapped);
                        GetOverlappedResult(g_hPipe, &overlapped, &written, TRUE);
                        CloseHandle(g_hPipe);
                        g_hPipe = INVALID_HANDLE_VALUE;
                    } else {
                        GetOverlappedResult(g_hPipe, &overlapped, &written, FALSE);
                    }
                } else {
                    CloseHandle(g_hPipe);
                    g_hPipe = INVALID_HANDLE_VALUE;
                }
            }
            CloseHandle(overlapped.hEvent);
        }
    }
    LeaveCriticalSection(&g_PipeCS);
}

void SendTextToPipe(const char *msg) {
    size_t msgLen = strlen(msg);
    size_t totalSize = sizeof(PipeMessageHeader) + msgLen;
    char *buffer = (char *)malloc(totalSize);
    if (buffer) {
        PipeMessageHeader header = {1}; // 1 = text
        memcpy(buffer, &header, sizeof(header));
        memcpy(buffer + sizeof(header), msg, msgLen);
        InternalWriteToPipe(buffer, (DWORD)totalSize);
        free(buffer);
    }
}

void SendCopyDataToPipe(PCOPYDATASTRUCT pcds) {
    if (!pcds || !pcds->lpData || pcds->cbData < sizeof(SHELLTRAYDATA))
        return;

    BYTE *iconRGBA = NULL;
    DWORD iconSize = 0, iconWidth = 0, iconHeight = 0;

    SHELLTRAYDATA *trayData = (SHELLTRAYDATA *)pcds->lpData;

    NOTIFYICONDATA32 *nid = &trayData->nid;
    if (nid && (nid->uFlags & NIF_ICON) && nid->hIcon) {
        HICON hIconCopy = CopyIcon((HICON)(ULONG_PTR)nid->hIcon);
        if (hIconCopy) {
            // We are processing icons directly to avoid stale hIcon handles on Python side
            ExtractIconRGBA(hIconCopy, iconRGBA, iconSize, iconWidth, iconHeight);
            DestroyIcon(hIconCopy);
        }
    }

    PipeCopyDataMessage msg = {};
    msg.header.type = 2;
    msg.dwData = pcds->dwData;
    msg.cbData = (DWORD)pcds->cbData;
    msg.iconWidth = iconWidth;
    msg.iconHeight = iconHeight;
    msg.iconDataSize = iconSize;

    size_t totalSize = sizeof(msg) + msg.cbData + msg.iconDataSize;
    char *buffer = (char *)malloc(totalSize);
    if (buffer) {
        char *cursor = buffer;
        memcpy(cursor, &msg, sizeof(msg));
        cursor += sizeof(msg);
        if (msg.cbData > 0 && pcds->lpData) {
            memcpy(cursor, pcds->lpData, msg.cbData);
            cursor += msg.cbData;
        }
        if (msg.iconDataSize > 0) {
            memcpy(cursor, iconRGBA, msg.iconDataSize);
        }

        InternalWriteToPipe(buffer, (DWORD)totalSize);
        free(buffer);
    }

    if (iconRGBA) {
        HeapFree(GetProcessHeap(), 0, iconRGBA);
    }
}

void DebugOutput(const char *msg) {
    if (InterlockedCompareExchange(&g_Detaching, 0, 0) == 0) {
        SendTextToPipe(msg);
    }
    OutputDebugStringA(msg);
}

// Filters out non-explorer.exe systray windows just in case
HWND FindRealSystray() {
    HWND hRealTray = NULL;
    WORD tries = 0;

    while (true) {
        hRealTray = FindWindowExW(0, hRealTray, L"Shell_TrayWnd", NULL);
        if (hRealTray == NULL || hRealTray == INVALID_HANDLE_VALUE) {
            if (tries > 20) {
                DebugOutput("[DLL] Failed to find real systray window. Giving up.\n");
                break;
            }
            tries++;
            char buf[256];
            wsprintf(buf, "[DLL] Failed to find real systray window. Retrying... %d\n", tries);
            DebugOutput(buf);
            Sleep(50);
            continue;
        }

        DWORD pid;
        GetWindowThreadProcessId(hRealTray, &pid);
        if (pid != GetCurrentProcessId()) {
            continue;
        }

        return hRealTray;
    }
    return 0;
}

LRESULT CALLBACK ManualSubclassProc(HWND hWnd, UINT uMsg, WPARAM wParam, LPARAM lParam) {
    ActiveCallGuard activeCallGuard;

    // Cache the old window proc locally in case we unhook below
    WNDPROC oldProc = (WNDPROC)InterlockedCompareExchangePointer((PVOID *)&g_OldWndProc, NULL, NULL);

    // Watchdog posts this message. Because it's posted (not sent), it is only
    // dequeued by the top-level GetMessage loop AFTER all nested SendMessage
    // dispatches have unwound - so no ManualSubclassProc frames remain on the
    // stack when we process it.
    if (uMsg == WM_YASB_UNHOOK) {
        LONG token = (LONG)wParam;
        if (token != 0 && InterlockedCompareExchange(&g_ActiveUnhookToken, 0, token) == token) {
            if (oldProc && GetWindowLongPtrW(hWnd, GWLP_WNDPROC) == (LONG_PTR)ManualSubclassProc) {
                SetWindowLongPtrW(hWnd, GWLP_WNDPROC, (LONG_PTR)oldProc);
                InterlockedExchangePointer((PVOID *)&g_OldWndProc, NULL);
            }
            // Signal the watchdog that this unhook request was processed
            if (g_hUnhookDoneEvent) {
                SetEvent(g_hUnhookDoneEvent);
            }
        }
        return 0;
    }

    // Host posts this message if the DLL stayed mapped in passive passthrough mode
    // (for example, when another tool chained GWLP_WNDPROC or UI was busy during detach).
    if (WM_YASB_REATTACH != 0 && uMsg == WM_YASB_REATTACH) {
        if (InterlockedCompareExchange(&g_Detaching, 0, 0) != 0 &&
            InterlockedCompareExchange(&g_WatchdogRunning, 0, 0) == 0 &&
            InterlockedCompareExchange(&g_InitRunning, 1, 0) == 0) {
            InterlockedExchange(&g_Detaching, 0);
            HANDLE hThread = CreateThread(NULL, 0, InitThread, (LPVOID)(ULONG_PTR)1, 0, NULL);
            if (hThread) {
                CloseHandle(hThread);
            } else {
                InterlockedExchange(&g_Detaching, 1);
                InterlockedExchange(&g_InitRunning, 0);
            }
        }
        return 0;
    }

    // Explorer is tearing down the tray window - restore the original wndproc,
    // keeping g_OldWndProc non-NULL until CallWindowProc returns so WatchdogThread
    // cannot unload while this frame is still active.
    if (uMsg == WM_NCDESTROY) {
        if (oldProc) {
            SetWindowLongPtrW(hWnd, GWLP_WNDPROC, (LONG_PTR)oldProc);
        }
        // Close the pipe so the Python side gets a broken-pipe signal
        EnterCriticalSection(&g_PipeCS);
        if (g_hPipe != INVALID_HANDLE_VALUE) {
            CloseHandle(g_hPipe);
            g_hPipe = INVALID_HANDLE_VALUE;
        }
        LeaveCriticalSection(&g_PipeCS);

        LRESULT res = oldProc ? CallWindowProc(oldProc, hWnd, uMsg, wParam, lParam)
                              : DefWindowProcW(hWnd, uMsg, wParam, lParam);
        if (oldProc) {
            InterlockedExchangePointer((PVOID *)&g_OldWndProc, NULL);
        }
        return res;
    }

    // Don't do any pipe I/O once we're detaching
    if (InterlockedCompareExchange(&g_Detaching, 0, 0) == 0 && uMsg == WM_COPYDATA) {
        PCOPYDATASTRUCT pcds = (PCOPYDATASTRUCT)lParam;
        if (pcds && pcds->dwData == 1) {
            SendCopyDataToPipe(pcds);
        }
    }

    if (!oldProc) {
        return DefWindowProcW(hWnd, uMsg, wParam, lParam);
    }
    return CallWindowProc(oldProc, hWnd, uMsg, wParam, lParam);
}

// Monitors a named mutex held by the Python host process.
// If the host crashes or exits, the OS releases the
// mutex automatically, and this thread detects it and self-detaches the DLL.
DWORD WINAPI WatchdogThread(LPVOID lpParam) {
    HANDLE hMutex = OpenMutexW(SYNCHRONIZE, FALSE, L"Global\\YASBTrayHookAlive");
    if (!hMutex) {
        // Mutex doesn't exist - host is already gone
        OutputDebugStringA("[DLL] Watchdog: host mutex not found, self-detaching.\n");
    } else {
        DebugOutput("[DLL] Watchdog active. Sleeping until host drops.\n");

        // Wait FOREVER until the host exits (WAIT_OBJECT_0) or crashes (WAIT_ABANDONED)
        DWORD result = WaitForSingleObject(hMutex, INFINITE);

        if (result == WAIT_ABANDONED || result == WAIT_OBJECT_0) {
            OutputDebugStringA("[DLL] Watchdog: Host gone, self-detaching.\n");
        } else {
            OutputDebugStringA("[DLL] Watchdog: wait failed/lost, self-detaching.\n");
        }

        CloseHandle(hMutex);
    }

    // Stop pipe I/O in the subclass proc before we tear things down
    InterlockedExchange(&g_Detaching, 1);
    OutputDebugStringA("[DLL] Detach: g_Detaching set.\n");

    // 1. Unhook the wndproc via tokenized PostMessage.
    //    Unlike SendMessage, PostMessage places the message in the queue.
    //    It is only dequeued when the UI thread returns to its top-level
    //    GetMessage loop - AFTER all nested SendMessage dispatches (autohide
    //    animations, etc.) have fully unwound. The token CAS ensures a delayed
    //    message cannot unhook a later reattached session after timeout.
    bool safeToUnload = false;
    if (InterlockedCompareExchangePointer((PVOID *)&g_OldWndProc, NULL, NULL) == NULL) {
        safeToUnload = true;
        OutputDebugStringA("[DLL] Detach: No wndproc to unhook.\n");
    } else {
        HWND hTray = FindRealSystray();
        if (hTray && g_hUnhookDoneEvent) {
            LONG token = InterlockedIncrement(&g_UnhookSeq);
            if (token == 0) {
                token = InterlockedIncrement(&g_UnhookSeq);
            }
            ResetEvent(g_hUnhookDoneEvent);
            InterlockedExchange(&g_ActiveUnhookToken, token);
            OutputDebugStringA("[DLL] Detach: PostMessage WM_YASB_UNHOOK...\n");
            if (PostMessageW(hTray, WM_YASB_UNHOOK, (WPARAM)token, 0)) {
                // Wait for the UI thread to process the posted message and signal completion
                DWORD waitResult = WaitForSingleObject(g_hUnhookDoneEvent, 5000);
                if (waitResult == WAIT_OBJECT_0) {
                    safeToUnload = (InterlockedCompareExchangePointer((PVOID *)&g_OldWndProc, NULL, NULL) == NULL);
                    OutputDebugStringA("[DLL] Detach: Unhook confirmed by UI thread.\n");
                } else if (InterlockedCompareExchange(&g_ActiveUnhookToken, 0, token) == token) {
                    OutputDebugStringA("[DLL] Detach: Unhook wait timed out; token cancelled, keeping DLL loaded.\n");
                } else {
                    // UI thread already claimed this token; wait for it to finish unhooking.
                    OutputDebugStringA("[DLL] Detach: Unhook token claimed during timeout; waiting for completion.\n");
                    if (WaitForSingleObject(g_hUnhookDoneEvent, 5000) == WAIT_OBJECT_0) {
                        safeToUnload = (InterlockedCompareExchangePointer((PVOID *)&g_OldWndProc, NULL, NULL) == NULL);
                    }
                }
            } else {
                InterlockedCompareExchange(&g_ActiveUnhookToken, 0, token);
                OutputDebugStringA("[DLL] Detach: PostMessage failed; keeping DLL loaded as passthrough.\n");
            }
        } else {
            OutputDebugStringA("[DLL] Detach: Tray window unavailable while subclassed; keeping DLL loaded.\n");
        }
    }

    // 2. Close the pipe (skip FlushFileBuffers under g_PipeCS to avoid blocking on a dead host)
    EnterCriticalSection(&g_PipeCS);
    if (g_hPipe != INVALID_HANDLE_VALUE) {
        CloseHandle(g_hPipe);
        g_hPipe = INVALID_HANDLE_VALUE;
    }
    LeaveCriticalSection(&g_PipeCS);
    OutputDebugStringA("[DLL] Detach: Pipe closed.\n");

    // 3. Only unload if the wndproc was confirmed restored; otherwise stay mapped as a passive passthrough
    if (!safeToUnload) {
        InterlockedExchange(&g_WatchdogRunning, 0);
        return 0;
    }

    // Wait (bounded to 2000ms + 50ms grace) for all active ManualSubclassProc calls to exit before unmapping DLL pages.
    if (!DrainActiveCallsAndGrace()) {
        OutputDebugStringA("[DLL] Detach: Active subclass calls did not drain; keeping DLL loaded.\n");
        InterlockedExchange(&g_WatchdogRunning, 0);
        return 0;
    }

    if (g_hUnhookDoneEvent) {
        CloseHandle(g_hUnhookDoneEvent);
        g_hUnhookDoneEvent = NULL;
    }

    // 4. Safe to unload - the wndproc is restored and no DLL code is on any stack
    OutputDebugStringA("[DLL] Detach: FreeLibraryAndExitThread now.\n");
    InterlockedExchange(&g_WatchdogRunning, 0);
    FreeLibraryAndExitThread(g_hModule, 0);
    return 0;
}

DWORD WINAPI InitThread(LPVOID lpParam) {
    bool isReattach = (lpParam != NULL);

    // Increment our own refcount once on initial attach so UnhookWindowsHookEx
    // (called by the Python side once the pipe connects) does not unload us from Explorer.
    if (!isReattach) {
        WCHAR dllPath[MAX_PATH];
        if (GetModuleFileNameW(g_hModule, dllPath, MAX_PATH)) {
            LoadLibraryW(dllPath);
        }
    }

    if (WM_YASB_REATTACH == 0) {
        WM_YASB_REATTACH = RegisterWindowMessageW(L"YASB_TrayHook_Reattach");
    }

    // Create or reset the event before connecting - watchdog will need it
    if (!g_hUnhookDoneEvent) {
        g_hUnhookDoneEvent = CreateEventW(NULL, TRUE, FALSE, NULL);
    } else {
        ResetEvent(g_hUnhookDoneEvent);
    }

    bool pipeConnected = false;
    for (int attempt = 0; attempt < 10; attempt++) {
        EnterCriticalSection(&g_PipeCS);
        if (g_hPipe != INVALID_HANDLE_VALUE) {
            pipeConnected = true;
            LeaveCriticalSection(&g_PipeCS);
            break;
        }
        LeaveCriticalSection(&g_PipeCS);

        HANDLE hPipe = CreateFileW(L"\\\\.\\pipe\\yasb_systray_monitor", GENERIC_WRITE, 0, NULL, OPEN_EXISTING,
                                   FILE_FLAG_OVERLAPPED, NULL);
        if (hPipe != INVALID_HANDLE_VALUE) {
            EnterCriticalSection(&g_PipeCS);
            if (g_hPipe == INVALID_HANDLE_VALUE) {
                g_hPipe = hPipe;
            } else {
                CloseHandle(hPipe);
            }
            pipeConnected = true;
            LeaveCriticalSection(&g_PipeCS);
            break;
        }
        Sleep(100);
    }

    bool subclassed = false;
    if (pipeConnected) {
        DebugOutput("[DLL] Pipeline connected.\n");
        if (InterlockedCompareExchangePointer((PVOID *)&g_OldWndProc, NULL, NULL) != NULL) {
            // Already subclassing Shell_TrayWnd (reattaching from passive passthrough mode).
            subclassed = true;
            DebugOutput("[DLL] Reattached to existing Shell_TrayWnd subclass\n");
        } else {
            HWND hTray = FindRealSystray();
            if (hTray) {
                DWORD windowPid;
                GetWindowThreadProcessId(hTray, &windowPid);
                if (windowPid == GetCurrentProcessId()) {
                    WNDPROC currentProc = (WNDPROC)GetWindowLongPtrW(hTray, GWLP_WNDPROC);
                    if (currentProc && currentProc != ManualSubclassProc) {
                        // Publish g_OldWndProc before swapping GWLP_WNDPROC so Explorer's UI thread
                        // can never enter ManualSubclassProc while g_OldWndProc is NULL.
                        InterlockedExchangePointer((PVOID *)&g_OldWndProc, (PVOID)currentProc);
                        WNDPROC actualOld =
                            (WNDPROC)SetWindowLongPtrW(hTray, GWLP_WNDPROC, (LONG_PTR)ManualSubclassProc);
                        if (actualOld && actualOld != ManualSubclassProc) {
                            InterlockedExchangePointer((PVOID *)&g_OldWndProc, (PVOID)actualOld);
                            subclassed = true;
                            DebugOutput("[DLL] Successfully subclassed Shell_TrayWnd\n");
                        } else {
                            InterlockedExchangePointer((PVOID *)&g_OldWndProc, NULL);
                        }
                    }
                }
            }
        }
    }

    if (!pipeConnected || !subclassed) {
        EnterCriticalSection(&g_PipeCS);
        if (g_hPipe != INVALID_HANDLE_VALUE) {
            CloseHandle(g_hPipe);
            g_hPipe = INVALID_HANDLE_VALUE;
        }
        LeaveCriticalSection(&g_PipeCS);

        if (InterlockedCompareExchangePointer((PVOID *)&g_OldWndProc, NULL, NULL) != NULL) {
            // Still subclassing Shell_TrayWnd; remain loaded safely in passive passthrough mode.
            InterlockedExchange(&g_Detaching, 1);
            InterlockedExchange(&g_InitRunning, 0);
            return 0;
        }

        // Wait for any in-flight ManualSubclassProc frames (e.g. WM_NCDESTROY returning after
        // clearing g_OldWndProc) to exit before unmapping DLL pages.
        if (!DrainActiveCallsAndGrace()) {
            OutputDebugStringA("[DLL] Init: Active subclass calls did not drain; keeping DLL loaded.\n");
            InterlockedExchange(&g_Detaching, 1);
            InterlockedExchange(&g_InitRunning, 0);
            return 0;
        }

        if (g_hUnhookDoneEvent) {
            CloseHandle(g_hUnhookDoneEvent);
            g_hUnhookDoneEvent = NULL;
        }
        InterlockedExchange(&g_InitRunning, 0);
        FreeLibraryAndExitThread(g_hModule, 0);
        return 0;
    }

    // Start the watchdog to self-detach if the host process dies
    InterlockedExchange(&g_WatchdogRunning, 1);
    HANDLE hWatchdog = CreateThread(NULL, 0, WatchdogThread, NULL, 0, NULL);
    if (!hWatchdog) {
        EnterCriticalSection(&g_PipeCS);
        if (g_hPipe != INVALID_HANDLE_VALUE) {
            CloseHandle(g_hPipe);
            g_hPipe = INVALID_HANDLE_VALUE;
        }
        LeaveCriticalSection(&g_PipeCS);
        InterlockedExchange(&g_Detaching, 1);
        InterlockedExchange(&g_WatchdogRunning, 0);
        InterlockedExchange(&g_InitRunning, 0);
        return 0;
    }
    CloseHandle(hWatchdog);
    InterlockedExchange(&g_InitRunning, 0);
    return 0;
}

// Required export so SetWindowsHookEx can inject this DLL into Explorer's thread.
// The callback itself does nothing - injection side-effects happen in DllMain.
extern "C" __declspec(dllexport)
LRESULT CALLBACK GetMsgProc(int nCode, WPARAM wParam, LPARAM lParam) {
    return CallNextHookEx(NULL, nCode, wParam, lParam);
}

static bool IsExplorer() {
    WCHAR path[MAX_PATH];
    if (!GetModuleFileNameW(NULL, path, MAX_PATH)) return false;
    WCHAR *base = wcsrchr(path, L'\\');
    return base && _wcsicmp(base + 1, L"explorer.exe") == 0;
}

BOOL APIENTRY DllMain(HMODULE hModule, DWORD ul_reason_for_call, LPVOID lpReserved) {
    if (ul_reason_for_call == DLL_PROCESS_ATTACH) {
        // Only initialise when injected into explorer.exe.
        // When loaded locally by the injector to get GetMsgProc's address, do nothing.
        if (!IsExplorer()) return TRUE;
        InitializeCriticalSection(&g_PipeCS);
        DisableThreadLibraryCalls(hModule); // Removes the overhead of `DLL_THREAD_ATTACH` and `DLL_THREAD_DETACH` calls
        g_hModule = hModule;                // Save before any threads start
        InterlockedExchange(&g_InitRunning, 1);
        HANDLE hThread = CreateThread(NULL, 0, InitThread, NULL, 0, NULL);
        if (hThread) {
            CloseHandle(hThread);
        } else {
            InterlockedExchange(&g_InitRunning, 0);
        }
    } else if (ul_reason_for_call == DLL_PROCESS_DETACH) {
        if (g_hModule) // Only clean up if we actually initialised
            DeleteCriticalSection(&g_PipeCS);
    }
    return TRUE;
}
