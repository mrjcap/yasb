# pyright: reportMissingParameterType=false, reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownParameterType=false

from __future__ import annotations

import threading
from unittest.mock import patch

from PyQt6.QtGui import QGuiApplication

from core.utils.win32 import hotkeys as hotkeys_mod
from core.utils.win32.constants import MOD_ALT, MOD_CONTROL, WM_QUIT


def test_win32_bar_001_early_stop_leaves_no_stale_queue_ready_or_tid(qapp: QGuiApplication) -> None:
    """Reproduce WIN32-BAR-001 trace: stop() before run() publishes queue, then second stop().

    Unpatched code published _thread_id and _queue_ready=True before checking _stop_requested
    and returned early without resetting them, allowing a subsequent stop() to call
    PostThreadMessageW(stale_tid, WM_QUIT, 0, 0) on an exited/recycled thread ID.
    """
    entered_peek = threading.Event()
    allow_peek = threading.Event()
    posted: list[tuple[int, int]] = []

    class FakeUser32:
        def PeekMessageW(self, *_args):
            entered_peek.set()
            allow_peek.wait(timeout=3.0)
            return 0

        def RegisterHotKey(self, *_args):
            return 1

        def UnregisterHotKey(self, *_args):
            return 1

        def GetMessageW(self, *_args):
            return 0

        def PostThreadMessageW(self, tid, msg, _w, _l):
            posted.append((tid, msg))
            return 1

    dispatcher = hotkeys_mod.HotkeyDispatcher()
    binding = hotkeys_mod.HotkeyBinding("ctrl+alt+f12", 0x7B, MOD_CONTROL | MOD_ALT)
    with patch.object(hotkeys_mod, "user32", FakeUser32()):
        listener = hotkeys_mod.HotkeyListener([binding], dispatcher, {"DISPLAY1"})
        listener.start()
        assert entered_peek.wait(timeout=3.0)

        # State 2: first stop() sets _stop_requested=True while queue isn't ready yet
        listener.stop()
        # State 3: worker finishes PeekMessageW, checks _stop_requested, and exits early
        allow_peek.set()
        assert listener.wait(2000)

        assert listener._queue_ready is False
        assert listener._thread_id is None

        # State 4-5: repeated stop() after early exit must not post WM_QUIT to a dead/recycled TID
        listener.stop()

    assert posted == []


def test_win32_bar_001_stop_posts_wm_quit_while_holding_state_lock(qapp: QGuiApplication) -> None:
    """Verify stop() invokes PostThreadMessageW under _state_lock so TID cannot recycle mid-call."""
    ready = threading.Event()
    release_get_msg = threading.Event()
    lock_held_during_post: list[bool] = []
    posted_msgs: list[int] = []

    class FakeUser32:
        def PeekMessageW(self, *_args):
            return 0

        def RegisterHotKey(self, *_args):
            ready.set()
            return 1

        def UnregisterHotKey(self, *_args):
            return 1

        def GetMessageW(self, *_args):
            release_get_msg.wait(timeout=3.0)
            return 0

        def PostThreadMessageW(self, _tid, msg, _w, _l):
            # Non-blocking acquire on the same thread succeeds iff lock is NOT held by this thread.
            acquired = listener._state_lock.acquire(blocking=False)
            if acquired:
                listener._state_lock.release()
            lock_held_during_post.append(not acquired)
            posted_msgs.append(msg)
            release_get_msg.set()
            return 1

    dispatcher = hotkeys_mod.HotkeyDispatcher()
    binding = hotkeys_mod.HotkeyBinding("ctrl+alt+f12", 0x7B, MOD_CONTROL | MOD_ALT)
    with patch.object(hotkeys_mod, "user32", FakeUser32()):
        listener = hotkeys_mod.HotkeyListener([binding], dispatcher, {"DISPLAY1"})
        listener.start()
        assert ready.wait(timeout=3.0)
        listener.stop()
        assert listener.wait(2000)

    assert posted_msgs == [WM_QUIT]
    assert lock_held_during_post == [True]
    assert listener._queue_ready is False
    assert listener._thread_id is None


def test_win32_bar_001_zero_registered_hotkeys_clears_tid_and_prevents_stale_quit(qapp: QGuiApplication) -> None:
    """When all RegisterHotKey calls fail and run() exits, stop() must not post WM_QUIT to stale TID."""
    posted: list[tuple[int, int]] = []

    class FakeUser32:
        def PeekMessageW(self, *_args):
            return 0

        def RegisterHotKey(self, *_args):
            return 0

        def UnregisterHotKey(self, *_args):
            return 1

        def GetMessageW(self, *_args):
            raise AssertionError("GetMessageW should not be called when zero hotkeys registered")

        def PostThreadMessageW(self, tid, msg, _w, _l):
            posted.append((tid, msg))
            return 1

    dispatcher = hotkeys_mod.HotkeyDispatcher()
    binding = hotkeys_mod.HotkeyBinding("ctrl+alt+f12", 0x7B, MOD_CONTROL | MOD_ALT)
    with patch.object(hotkeys_mod, "user32", FakeUser32()):
        listener = hotkeys_mod.HotkeyListener([binding], dispatcher, {"DISPLAY1"})
        listener.start()
        assert listener.wait(2000)
        assert listener._queue_ready is False
        assert listener._thread_id is None
        listener.stop()

    assert posted == []


def test_win32_bar_005_graphics_memory_stops_window_timers_on_stop_and_prune(qapp: QGuiApplication) -> None:
    """WIN32-BAR-005: GraphicsMemory.stop() and WindowMemory.stop() cancel pending release timers."""
    from PyQt6 import sip
    from PyQt6.QtCore import QCoreApplication, QObject, pyqtSignal

    from core.bar.graphics_memory import GraphicsMemory, WindowMemory

    class _StubWindow(QObject):
        visibleChanged = pyqtSignal(bool)

        def __init__(self) -> None:
            super().__init__()
            self.releases = 0

        def isVisible(self) -> bool:
            return False

        def setPersistentGraphics(self, _v: bool) -> None:
            pass

        def setPersistentSceneGraph(self, _v: bool) -> None:
            pass

        def releaseResources(self) -> None:
            self.releases += 1

        def contentItem(self) -> None:
            return None

    gm = GraphicsMemory()
    win = _StubWindow()
    wm = WindowMemory(win, gm)  # type: ignore[arg-type]
    gm._windows[win] = wm  # type: ignore[index]
    try:
        win.visibleChanged.emit(False)
        assert wm._release_timer.isActive() is True
        gm.stop()
        assert wm._release_timer.isActive() is False
        assert gm._hook == 0
        QCoreApplication.processEvents()
        assert win.releases == 0
    finally:
        gm.stop()
        sip.delete(gm)


def test_win32_bar_006_apply_config_rolls_back_and_disconnects_both_implicit_signals() -> None:
    """WIN32-BAR-006: BarWindow.apply_config rolls back on failed rebuild and skips _on_screen_changed."""
    from types import MethodType, SimpleNamespace

    from core.bar.window import BarWindow
    from core.validation.bar import BarConfig

    old_cfg = BarConfig.model_validate({"edge": "top", "length": "auto", "thickness": 32})
    new_cfg = BarConfig.model_validate({"edge": "left", "length": 300, "thickness": 48})
    screen_changed_calls: list[int] = []
    anim_cleaned: list[int] = []

    stub = SimpleNamespace(
        config=old_cfg,
        _animation=SimpleNamespace(cleanup=lambda: anim_cleaned.append(1)),
        rebuild=lambda: False,
        _on_screen_changed=lambda: screen_changed_calls.append(1),
    )
    stub.apply_config = MethodType(BarWindow.apply_config, stub)
    assert stub.apply_config(new_cfg) is False
    assert stub.config == old_cfg
    assert screen_changed_calls == []
    assert anim_cleaned == [1]

    # _disconnect_item_signals disconnects both implicitWidthChanged and implicitHeightChanged regardless of config
    disconnected: list[str] = []

    class _Sig:
        def __init__(self, name: str) -> None:
            self._name = name

        def disconnect(self, _slot: object) -> None:
            disconnected.append(self._name)

    def _fake_prop(name: str) -> int | None:
        return 4 if name == "edgeRadius" else None

    fake_item = SimpleNamespace(
        implicitHeightChanged=_Sig("height"),
        implicitWidthChanged=_Sig("width"),
        edgeRadiusChanged=_Sig("radius"),
        backdropShapesChanged=_Sig("shapes"),
        backdropPathChanged=_Sig("path"),
        property=_fake_prop,
    )
    stub2 = SimpleNamespace(
        config=new_cfg,
        _fit_item=object(),
        reposition=object(),
        _fit_backdrop=object(),
    )
    BarWindow._disconnect_item_signals(stub2, fake_item)  # type: ignore[arg-type]
    assert set(disconnected) == {"height", "width", "radius", "shapes", "path"}


def test_win32_bar_007_scene_graph_fallback_dedup_no_loop_and_close_fence(
    monkeypatch: object,
) -> None:
    """WIN32-BAR-007: BarWindow._on_scene_graph_error reloads once, never loops, and fences close/shutdown."""
    from types import MethodType, SimpleNamespace

    import pytest
    from PyQt6.QtQuick import QQuickWindow

    from core.app import controller as ctrl_mod
    from core.bar import window as window_mod
    from env import SOFTWARE_RENDERING_FLAG

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    reloads: list[tuple[str, ...]] = []
    alerts: list[str] = []
    is_sw = {"value": False}

    def _is_sw(_w: object) -> bool:
        return is_sw["value"]

    def _fake_reload(_msg: str = "", on_abort: object = None, extra_args: tuple[str, ...] = ()) -> bool:
        reloads.append(tuple(extra_args))
        return True

    def _fake_alert(**kw: str) -> None:
        alerts.append(kw["details"])

    def _not_deleted(_obj: object) -> bool:
        return False

    monkeypatch.setattr(window_mod, "_scene_graph_fallback_requested", False)
    monkeypatch.setattr(window_mod, "_scene_graph_alert_shown", False)
    monkeypatch.setattr(ctrl_mod, "_shutting_down", False)
    monkeypatch.setattr(window_mod, "_is_software_renderer", _is_sw)
    monkeypatch.setattr(window_mod, "reload_application", _fake_reload)
    monkeypatch.setattr(window_mod, "show_alert", _fake_alert)

    def _make_stub(name: str, closed: bool = False) -> SimpleNamespace:
        s = SimpleNamespace(name=name, _closed=closed)
        s._on_scene_graph_error = MethodType(window_mod.BarWindow._on_scene_graph_error, s)
        return s

    # Hardware error on bar1 triggers one reload with --software-rendering; bar2 is deduped
    bar1 = _make_stub("m0-bar")
    bar2 = _make_stub("m1-bar")
    monkeypatch.setattr(window_mod.sip, "isdeleted", _not_deleted)
    bar1._on_scene_graph_error(QQuickWindow.SceneGraphError.ContextNotAvailable, "d3d11-fail-1")
    bar2._on_scene_graph_error(QQuickWindow.SceneGraphError.ContextNotAvailable, "d3d11-fail-2")
    assert reloads == [(SOFTWARE_RENDERING_FLAG,)]
    assert alerts == []

    # Software-mode error alerts once and never reloads again
    is_sw["value"] = True
    bar1._on_scene_graph_error(QQuickWindow.SceneGraphError.ContextNotAvailable, "sw-fail-1")
    bar2._on_scene_graph_error(QQuickWindow.SceneGraphError.ContextNotAvailable, "sw-fail-2")
    assert reloads == [(SOFTWARE_RENDERING_FLAG,)]
    assert alerts == ["sw-fail-1"]

    # Closed bar or shutdown never reloads or alerts
    monkeypatch.setattr(window_mod, "_scene_graph_fallback_requested", False)
    monkeypatch.setattr(window_mod, "_scene_graph_alert_shown", False)
    is_sw["value"] = False
    bar_closed = _make_stub("closed-bar", closed=True)
    bar_closed._on_scene_graph_error(QQuickWindow.SceneGraphError.ContextNotAvailable, "late-after-close")
    assert reloads == [(SOFTWARE_RENDERING_FLAG,)]
    assert alerts == ["sw-fail-1"]

    monkeypatch.setattr(ctrl_mod, "_shutting_down", True)
    bar1._on_scene_graph_error(QQuickWindow.SceneGraphError.ContextNotAvailable, "during-shutdown")
    assert reloads == [(SOFTWARE_RENDERING_FLAG,)]
    assert alerts == ["sw-fail-1"]
