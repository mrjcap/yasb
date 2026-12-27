# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownVariableType=false

from __future__ import annotations

import http.server
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QCoreApplication, QEventLoop, QTimer
from PyQt6.QtGui import QGuiApplication

from core.app import controller as ctrl_mod
from core.app import single_instance as si_mod
from core.app.update import installer as inst_mod
from core.app.update import service as svc_mod
from core.app.update.installer import Updater, launch_installer
from core.app.update.service import ReleaseInfo, UpdateService
from core.cli import server as srv_mod


def _pump(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class _HttpFixture:
    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/yasb-test-x64.msi"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_cancel_after_last_chunk_never_launches_installer(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"MSI-PAYLOAD-BYTES" * 16

    class _FastHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = _HttpFixture(_FastHandler)
    launched: list[Path] = []
    monkeypatch.setattr(inst_mod.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(inst_mod, "launch_installer", launched.append)
    try:
        rel = ReleaseInfo(
            version="9.9.9",
            changelog="",
            download_url=srv.url,
            asset_name="yasb-9.9.9-x64.msi",
            asset_size=len(payload),
            architecture="x64",
        )
        updater = Updater(rel)
        updater.download()
        time.sleep(0.15)
        updater.cancel()
        _pump(120)

        assert launched == []
        assert updater.state == "ready"
        assert list((tmp_path / "yasb-updates").rglob("*.msi")) == []
    finally:
        srv.close()


def test_stalled_cancelled_download_does_not_clobber_new_download(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_req1 = threading.Event()
    req1_started = threading.Event()
    req_count = {"n": 0}
    payload = b"FRESH-MSI-FROM-DOWNLOAD-2" * 32

    class _TwoReqHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            req_count["n"] += 1
            num = req_count["n"]
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if num == 1:
                self.wfile.write(payload[:16])
                self.wfile.flush()
                req1_started.set()
                release_req1.wait(timeout=3.0)
                try:
                    self.wfile.write(payload[16:])
                    self.wfile.flush()
                except OSError:
                    pass
            else:
                self.wfile.write(payload)
                self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = _HttpFixture(_TwoReqHandler)
    launched: list[Path] = []
    monkeypatch.setattr(inst_mod.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(inst_mod, "launch_installer", launched.append)
    try:
        rel = ReleaseInfo(
            version="9.9.9",
            changelog="",
            download_url=srv.url,
            asset_name="yasb-9.9.9-x64.msi",
            asset_size=len(payload),
            architecture="x64",
        )
        u1 = Updater(rel)
        u1.download()
        assert req1_started.wait(timeout=3.0)
        u1.cancel()

        u2 = Updater(rel)
        u2.download()
        _pump(220)
        assert len(launched) == 1
        dl2_path = launched[0]
        assert dl2_path.exists()

        release_req1.set()
        _pump(200)
        assert dl2_path.exists()
        assert dl2_path.read_bytes() == payload
    finally:
        release_req1.set()
        srv.close()


@pytest.mark.parametrize(
    "bad_name",
    [
        'yasb-9.9.9" & calc & "-x64.msi',
        r"..\..\evil-x64.msi",
        "yasb-9.9.9|calc-x64.msi",
    ],
)
def test_unsafe_asset_name_rejected_by_service_and_installer(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    svc = UpdateService.__new__(UpdateService)
    monkeypatch.setattr(svc_mod, "ARCHITECTURE", "x64")
    monkeypatch.setattr(
        svc,
        "_fetch_release_data",
        lambda _ch, _t: {
            "tag_name": "v9.9.9",
            "body": "notes",
            "assets": [
                {
                    "name": bad_name,
                    "browser_download_url": "https://github.com/amnweb/yasb/releases/download/v9.9.9/yasb-9.9.9-x64.msi",
                    "size": 100,
                }
            ],
        },
    )
    monkeypatch.setattr(svc, "is_newer_version", lambda _latest, _current=None: True)
    with pytest.raises(ValueError, match="No MSI installer found"):
        svc.check_for_updates(channel="stable")

    updater = Updater(
        ReleaseInfo(
            version="9.9.9",
            changelog="",
            download_url="https://github.com/amnweb/yasb/releases/download/v9.9.9/yasb-9.9.9-x64.msi",
            asset_name=bad_name,
            asset_size=100,
            architecture="x64",
        )
    )
    updater.download()
    assert updater.state == "ready"
    assert "Invalid installer filename" in updater.status

    if "\\" not in bad_name and "/" not in bad_name:
        monkeypatch.setattr(inst_mod, "is_process_running", lambda _name: False)
        monkeypatch.setattr(inst_mod, "exit_application", lambda _msg="": None)
        monkeypatch.setattr(inst_mod.subprocess, "Popen", lambda *a, **kw: pytest.fail("Popen should not be called"))
        with pytest.raises(ValueError, match="Invalid installer filename"):
            launch_installer(Path(r"C:\Temp\yasb-updates") / bad_name)


def test_launch_installer_clean_shutdown_no_self_kill_and_finally_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    popen_calls: list[tuple[Any, dict[str, Any]]] = []
    killed: list[str] = []
    exited: list[str] = []

    monkeypatch.setattr(inst_mod, "is_process_running", lambda _name: True)
    monkeypatch.setattr(inst_mod.subprocess, "run", lambda cmd, **kw: killed.append(cmd[-1]))
    monkeypatch.setattr(inst_mod.subprocess, "Popen", lambda cmd, **kw: popen_calls.append((cmd, kw)))
    monkeypatch.setattr(inst_mod, "exit_application", exited.append)

    msi = Path(r"C:\Temp\yasb-updates\yasb-9.9.9-x64.msi")
    launch_installer(msi)

    assert killed == ["yasbc.exe", "yasb_addons.exe", "yasb_cloud.exe"]
    assert len(exited) == 1
    assert len(popen_calls) == 1
    cmd, kw = popen_calls[0]
    assert not kw.get("shell", False)
    assert isinstance(cmd, list) and cmd[0] == "powershell.exe"
    script = cmd[-1]
    assert "Wait-Process -Id $env:YASB_PID" in script
    assert "finally {" in script and "yasbc" in script
    assert kw["env"]["YASB_MSI_PATH"] == os.path.abspath(msi)
    assert kw["env"]["YASB_PID"] == str(os.getpid())


def test_reload_does_not_duplicate_argv_and_checks_start_detached(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    if ctrl_mod._reload_lock.locked():
        ctrl_mod._reload_lock.release()

    spawned: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(sys, "argv", ["yasb.exe", "--config", "custom"])
    monkeypatch.setattr(
        ctrl_mod.QProcess,
        "startDetached",
        staticmethod(lambda exe, args: (spawned.append((exe, list(args))), True)[1]),
    )
    monkeypatch.setattr(ctrl_mod.QMetaObject, "invokeMethod", lambda *a: True)

    ctrl_mod.reload_application("test")
    assert spawned[0][1] == ["--config", "custom", "--restart-wait"]
    ctrl_mod._reload_lock.release()

    # Failed spawn must not queue exit or keep _reload_lock held
    invoked: list[tuple[Any, ...]] = []
    monkeypatch.setattr(ctrl_mod.QProcess, "startDetached", staticmethod(lambda exe, args: False))
    monkeypatch.setattr(ctrl_mod.QMetaObject, "invokeMethod", lambda *a: invoked.append(a) or True)

    ctrl_mod.reload_application("test fail")
    assert invoked == []
    assert not ctrl_mod._reload_lock.locked()


def test_modal_blocked_reload_timeout_keeps_old_instance_alive(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    if ctrl_mod._reload_lock.locked():
        ctrl_mod._reload_lock.release()

    exited = {"called": False}
    app = QCoreApplication.instance()
    assert app is not None
    monkeypatch.setattr(app, "exit", lambda code=0: exited.__setitem__("called", True))
    monkeypatch.setattr(ctrl_mod.QProcess, "startDetached", staticmethod(lambda exe, args: True))

    ctrl_mod.reload_application("modal reload")
    # Simulate replacement hitting 10s deadline while old instance is blocked in TrackPopupMenu
    si_mod.signal_named_event(si_mod.reload_timeout_event_name(si_mod.BAR_MUTEX_NAME))

    # Modal menu closes -> Qt processes queued finishReload slot
    _pump(50)

    assert not exited["called"]
    assert not ctrl_mod._reload_lock.locked()


def test_cli_reload_never_resurrects_pipe_and_stop_keeps_stop_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) LogPipeServer.stop() never clears stop_event
    block_evt = threading.Event()
    log_srv = srv_mod.LogPipeServer()
    monkeypatch.setattr(log_srv, "_run_server", lambda: block_evt.wait(timeout=2.0))
    log_srv.start()
    time.sleep(0.02)
    log_srv.stop()
    assert log_srv.stop_event.is_set()
    block_evt.set()
    if log_srv.server_thread:
        log_srv.server_thread.join(timeout=1.0)

    # 2) Handling "reload" sends ACK, calls callback, and never restarts servers
    writes: list[bytes] = []
    started_runs: list[int] = []
    started_logs: list[int] = []
    monkeypatch.setattr(srv_mod, "_read_overlapped", lambda _pipe, _size, _stop_win, _stop_evt: (True, b"reload"))
    monkeypatch.setattr(
        srv_mod, "_write_overlapped", lambda _pipe, data, _stop_win, _stop_evt: (writes.append(data), True)[1]
    )

    handler = srv_mod.CliPipeHandler(lambda _cmd: handler.stop_cli_pipe_server())
    monkeypatch.setattr(handler, "_run_server", lambda: started_runs.append(1))
    monkeypatch.setattr(handler.log_server, "start", lambda: started_logs.append(1))
    monkeypatch.setattr(handler.log_server, "stop", lambda: None)

    handler._handle_client_connection(999)
    time.sleep(0.1)

    assert writes == [b"ACK"]
    assert handler.stop_event.is_set()
    assert started_runs == []
    assert started_logs == []


def test_real_pipe_servers_stop_cleanly_while_waiting_for_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = f"test_{os.getpid()}_{time.monotonic_ns()}"
    monkeypatch.setattr(srv_mod, "CLI_SERVER_PIPE_NAME", rf"\\.\pipe\yasb_cli_{suffix}")
    monkeypatch.setattr(srv_mod, "LOG_SERVER_PIPE_NAME", rf"\\.\pipe\yasb_log_{suffix}")

    handler = srv_mod.CliPipeHandler(lambda _cmd: None)
    handler.start_cli_pipe_server()
    time.sleep(0.05)
    assert handler.server_thread is not None and handler.server_thread.is_alive()
    assert handler.log_server.server_thread is not None and handler.log_server.server_thread.is_alive()

    handler.stop_cli_pipe_server()
    assert handler.stop_event.is_set()
    assert handler.log_server.stop_event.is_set()
    assert not handler.server_thread.is_alive()
    assert not handler.log_server.server_thread.is_alive()
