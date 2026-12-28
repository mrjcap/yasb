"""Regression and real-protocol contract tests for Round-1 formal-verification & audit fixes."""

from __future__ import annotations

import base64
import http.server
import io
import json
import os
import socketserver
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEventLoop, QTimer, QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine

import cli as cli_mod
from core.addons import operations as addon_ops
from core.cli.parser import Command, help_text
from core.cli.server import CliPipeHandler
from core.cloud import api as cloud_api
from core.cloud import cli as cloud_cli
from core.cloud.session import Session, Tokens
from core.utils import file_store
from core.utils.file_store import FileStore
from core.validation.config import YasbConfig

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _serve(handler_cls: type[http.server.BaseHTTPRequestHandler]) -> tuple[socketserver.TCPServer, int]:
    srv = socketserver.TCPServer(("127.0.0.1", 0), handler_cls)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def _run_call(_qapp: QGuiApplication, call: cloud_api.Call, timeout_ms: int = 3000) -> dict[str, Any]:
    outcome: dict[str, Any] = {}
    loop = QEventLoop()

    def _on_ok(payload: object) -> None:
        outcome.setdefault("ok", payload)
        loop.quit()

    def _on_err(err: object) -> None:
        outcome.setdefault("err", err)
        loop.quit()

    call.succeeded.connect(_on_ok)
    call.failed.connect(_on_err)
    QTimer.singleShot(timeout_ms, loop.quit)
    loop.exec()
    return outcome


# ---------------------------------------------------------------------------
# Cloud API & Session fixes (BUG-CLOUD-01 .. BUG-CLOUD-06)
# ---------------------------------------------------------------------------


def test_cloud_cross_origin_redirect_does_not_leak_bearer_token(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, str | None] = {"a": None, "b": None}

    class OriginB(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            seen["b"] = self.headers.get("Authorization")
            body = b'{"stolen":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv_b, port_b = _serve(OriginB)

    class OriginA(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            seen["a"] = self.headers.get("Authorization")
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{port_b}/capture")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv_a, port_a = _serve(OriginA)
    monkeypatch.setattr(cloud_api, "API_BASE_URL", f"http://127.0.0.1:{port_a}")
    try:
        sess = Session(
            tokens=Tokens(access_token="secret-bearer", user_id="u1"), master_key=b"\x01" * 32, _directory=tmp_path
        )
        client = cloud_api.ApiClient(sess)
        outcome = _run_call(qapp, client.me())

        assert seen["a"] == "Bearer secret-bearer"
        assert seen["b"] is None
        assert "ok" not in outcome
        assert "err" in outcome and outcome["err"].status == 302
    finally:
        srv_a.shutdown()
        srv_b.shutdown()
        srv_a.server_close()
        srv_b.server_close()


def test_cloud_stale_401_does_not_evict_newer_session(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arrived = threading.Event()
    release = threading.Event()

    class Delayed401(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            arrived.set()
            release.wait(timeout=3.0)
            body = b'{"error":{"code":"session_expired","message":"Expired"}}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv, port = _serve(Delayed401)
    monkeypatch.setattr(cloud_api, "API_BASE_URL", f"http://127.0.0.1:{port}")
    try:
        sess = Session(
            tokens=Tokens(access_token="alice-tok", user_id="alice"), master_key=b"\x01" * 32, _directory=tmp_path
        )
        client = cloud_api.ApiClient(sess)
        signed_out: list[bool] = []
        client.signed_out.connect(lambda: signed_out.append(True))

        call = client.me()
        loop = QEventLoop()

        def _quit_on_signal(_arg: object) -> None:
            loop.quit()

        call.failed.connect(_quit_on_signal)
        call.succeeded.connect(_quit_on_signal)

        def switch_session() -> None:
            arrived.wait(timeout=2.0)
            sess.apply_login(
                {
                    "access_token": "bob-tok",
                    "device_token": "bob-dev",
                    "master_key": base64.b64encode(b"\x02" * 32).decode(),
                    "user": {"id": "bob", "email": "bob@example.com"},
                }
            )
            release.set()

        threading.Thread(target=switch_session, daemon=True).start()
        QTimer.singleShot(4000, loop.quit)
        loop.exec()

        assert sess.tokens.user_id == "bob"
        assert sess.tokens.access_token == "bob-tok"
        assert signed_out == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_cloud_corrupt_non_empty_200_fails_closed_while_empty_204_succeeds(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class MixedHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            body = b"<html>Captive Portal</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self) -> None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv, port = _serve(MixedHandler)
    monkeypatch.setattr(cloud_api, "API_BASE_URL", f"http://127.0.0.1:{port}")
    try:
        sess = Session(tokens=Tokens(access_token="tok", user_id="u1"), master_key=b"\x01" * 32, _directory=tmp_path)
        client = cloud_api.ApiClient(sess)

        out_bad = _run_call(qapp, client.me())
        assert "ok" not in out_bad
        assert out_bad["err"].code == "invalid_response"

        out_204 = _run_call(qapp, client.delete_backup("abcdef123456"))
        assert out_204 == {"ok": {}}
    finally:
        srv.shutdown()
        srv.server_close()


def test_cloud_session_apply_login_isolates_accounts(tmp_path: Path) -> None:
    sess = Session(_directory=tmp_path)
    assert sess.apply_login(
        {
            "access_token": "alice-tok",
            "device_token": "alice-dev",
            "master_key": base64.b64encode(b"\xaa" * 32).decode(),
            "user": {"id": "alice", "email": "alice@example.com"},
        }
    )
    # Switching to Bob without Bob's master_key must be rejected and preserve Alice's session.
    assert not sess.apply_login({"access_token": "bob-tok", "user": {"id": "bob", "email": "bob@example.com"}})
    assert sess.tokens.user_id == "alice"
    assert sess.master_key == b"\xaa" * 32
    # Same-account token refresh may keep master_key/device_token.
    assert sess.apply_login({"access_token": "alice-tok-2", "user": {"id": "alice"}})
    assert sess.tokens.access_token == "alice-tok-2"
    assert sess.tokens.device_token == "alice-dev"
    assert sess.master_key == b"\xaa" * 32


def test_cloud_download_401_triggers_fenced_signout(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Reject401(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            body = b'{"error":{"code":"session_expired","message":"Revoked"}}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv, port = _serve(Reject401)
    monkeypatch.setattr(cloud_api, "API_BASE_URL", f"http://127.0.0.1:{port}")
    try:
        sess = Session(tokens=Tokens(access_token="tok", user_id="u1"), master_key=b"\x01" * 32, _directory=tmp_path)
        client = cloud_api.ApiClient(sess)
        signed_out: list[bool] = []
        client.signed_out.connect(lambda: signed_out.append(True))
        reply = client.download("abcdef123456")
        loop = QEventLoop()
        reply.finished.connect(loop.quit)
        QTimer.singleShot(3000, loop.quit)
        loop.exec()
        reply.deleteLater()
        assert signed_out == [True]
        assert sess.tokens.access_token == ""
    finally:
        srv.shutdown()
        srv.server_close()


def test_cloud_backup_id_is_url_quoted(qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths: list[str] = []

    class CapturePath(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            paths.append(self.path)
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv, port = _serve(CapturePath)
    monkeypatch.setattr(cloud_api, "API_BASE_URL", f"http://127.0.0.1:{port}")
    try:
        sess = Session(tokens=Tokens(access_token="tok", user_id="u1"), master_key=b"\x01" * 32, _directory=tmp_path)
        client = cloud_api.ApiClient(sess)
        call = client.get_backup("../admin?x=1")
        loop = QEventLoop()
        call.finished.connect(loop.quit)
        QTimer.singleShot(3000, loop.quit)
        loop.exec()
        assert paths == ["/v1/backups/..%2Fadmin%3Fx%3D1"]
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# Addons cache, ZIP security, atomic copy_builtin, FileStore fixes
# ---------------------------------------------------------------------------


def test_addons_index_epoch_fencing_and_no_transient_error_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    addon_ops.forget_index()
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def fake_addons_file(_path: str) -> tuple[str, bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            release.wait(timeout=3.0)
            return addon_ops.YASB_ADDONS_MIRROR, json.dumps({"addons": [{"id": "stale.addon"}]}).encode()
        if calls == 2:
            raise OSError("transient network blip")
        return addon_ops.ADDONS_RAW, json.dumps({"addons": [{"id": "fresh.addon"}]}).encode()

    monkeypatch.setattr(addon_ops, "_addons_file", fake_addons_file)
    try:
        t1 = threading.Thread(target=addon_ops.addons_index)
        t1.start()
        assert started.wait(timeout=2.0)
        addon_ops.forget_index()
        release.set()
        t1.join(timeout=3.0)

        with pytest.raises(OSError):
            addon_ops.addons_index()
        # Transient OSError must not be cached; next call succeeds cleanly.
        idx = addon_ops.addons_index()
        assert list(idx.keys()) == ["fresh.addon"]
        assert addon_ops.index_source == addon_ops.ADDONS_RAW
    finally:
        addon_ops.forget_index()


def test_addons_popularity_corrupt_fresh_cache_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    saved = tmp_path / "YASB" / "addons" / "summary.json"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_bytes(b"{corrupt")

    def _fake_download(_url: str) -> bytes:
        return json.dumps({"addons": {"demo.clock": {"last_7_days": 3, "last_30_days": 9}}}).encode()

    monkeypatch.setattr(addon_ops, "download", _fake_download)
    assert addon_ops.popularity() == {"demo.clock": {"week": 3, "month": 9}}


@pytest.mark.parametrize(
    "bad_entry", ["repo/payload.dll ", "repo/payload.exe.", "repo/sub\\..\\..\\evil.txt", "repo/CON.qml"]
)
def test_addons_zip_blocks_windows_trailing_exe_and_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_entry: str
) -> None:
    manifest = {"id": "evil.test", "type": "widget", "title": "T", "description": "D", "version": 1}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("repo/manifest.json", json.dumps(manifest))
        zf.writestr("repo/test.qml", "import QtQuick\nItem {}\n")
        zf.writestr(bad_entry, "bad")
    zip_data = buf.getvalue()

    def _fake_zip_download(_url: str) -> bytes:
        return zip_data

    monkeypatch.setattr(addon_ops, "download", _fake_zip_download)
    dest = tmp_path / "evil.test"
    with pytest.raises(ValueError):
        addon_ops.install_repository("https://github.com/evil/test", manifest, dest)
    assert not dest.exists()


def test_addons_copy_builtin_preserves_existing_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target_dir = tmp_path / "Clock"
    target_dir.mkdir()
    (target_dir / "Clock.qml").write_text("// user original\n", encoding="utf-8")

    def _fake_target(_kind: str, _name: str) -> Path:
        return target_dir

    def _fail_write_manifest(_folder: Path, _data: dict[str, Any]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(addon_ops, "target", _fake_target)
    monkeypatch.setattr(addon_ops, "write_manifest", _fail_write_manifest)
    with pytest.raises(OSError, match="disk full"):
        addon_ops.copy_builtin("Clock", "// new\n")
    assert (target_dir / "Clock.qml").read_text(encoding="utf-8") == "// user original\n"


@pytest.mark.parametrize("bad_name", ["foo:ads", "CON", "CON.txt", "nul.json", "trail ", "trail.", "a\x00b"])
def test_filestore_datapath_rejects_windows_ads_and_reserved_names(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    widget_dir = tmp_path / "widgets" / "demo.widget"
    widget_dir.mkdir(parents=True)
    qml_file = widget_dir / "widget.qml"
    qml_file.write_text("import QtQuick\nQtObject {}\n", encoding="utf-8")
    monkeypatch.setattr(file_store, "ADDON_FOLDERS", (tmp_path / "widgets",))
    engine = QQmlEngine()
    try:
        comp = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_file)))
        obj = comp.create()
        assert obj is not None
        store = FileStore()
        assert store.dataPath(obj, bad_name) == ""
        assert store.dataPath(obj, "valid.json") != ""
    finally:
        sip.delete(engine)
        QCoreApplication.processEvents()


# ---------------------------------------------------------------------------
# CLI fail-stop, Win32 event handle cleanup, schema & docs parity
# ---------------------------------------------------------------------------


def test_cli_failstop_exit_codes_on_missing_pipe_and_non_admin() -> None:
    env = os.environ.copy()
    env["YASB_CLI_PIPE_NAME"] = rf"\\.\pipe\yasb_missing_{os.getpid()}"
    env["YASB_LOG_PIPE_NAME"] = rf"\\.\pipe\yasb_missing_log_{os.getpid()}"
    for cmd in ("show-bar", "hide-bar", "toggle-bar", "stop"):
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "src" / "cli.py"), cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 1, f"{cmd} exited {res.returncode} instead of 1"


def test_cli_pipe_env_override_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.cli import pipe as pipe_mod

    default_pipe = r"\\.\pipe\yasb_default"
    monkeypatch.setenv("YASB_TEST_PIPE", r"\\.\pipe\yasb_isolated_123")
    assert pipe_mod._pipe_name("YASB_TEST_PIPE", default_pipe) == r"\\.\pipe\yasb_isolated_123"  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setenv("YASB_TEST_PIPE", "not_a_pipe")
    assert pipe_mod._pipe_name("YASB_TEST_PIPE", default_pipe) == default_pipe  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setenv("YASB_TEST_PIPE", "\\\\.\\pipe\\")
    assert pipe_mod._pipe_name("YASB_TEST_PIPE", default_pipe) == default_pipe  # pyright: ignore[reportPrivateUsage]


def test_cloud_session_save_creates_missing_directory(tmp_path: Path) -> None:
    nested = tmp_path / "missing" / "cloud"
    sess = Session(_directory=nested)
    assert sess.apply_login(
        {
            "access_token": "tok-1",
            "device_token": "dev-1",
            "master_key": base64.b64encode(b"\x55" * 32).decode(),
            "user": {"id": "u1", "email": "u1@example.com"},
        }
    )
    reloaded = Session(_directory=nested)
    assert reloaded.load()
    assert reloaded.tokens.access_token == "tok-1"
    assert reloaded.master_key == b"\x55" * 32


def test_cli_pipe_handler_closes_stop_win32_events_on_stop() -> None:
    handler = CliPipeHandler(lambda _cmd: None)
    assert handler._stop_win32_event is not None  # pyright: ignore[reportPrivateUsage]
    assert handler.log_server._stop_win32_event is not None  # pyright: ignore[reportPrivateUsage]
    handler.stop_cli_pipe_server()
    assert handler._stop_win32_event is None  # pyright: ignore[reportPrivateUsage]
    assert handler.log_server._stop_win32_event is None  # pyright: ignore[reportPrivateUsage]


def test_schema_json_matches_live_yasb_config_schema() -> None:
    on_disk = json.loads((REPO_ROOT / "schema.json").read_text(encoding="utf-8"))
    assert on_disk == YasbConfig.model_json_schema()


def test_docs_cli_md_matches_live_help_text() -> None:
    import re

    cli_md = (REPO_ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")
    sections = re.findall(r"## (yasbc[^\n]*)\r?\n\r?\n```text\r?\n(.*?)\r?\n```", cli_md, re.S)
    doc_map = {name.strip(): body.replace("\r\n", "\n") + "\n" for name, body in sections}
    live_map: dict[str, str] = {}

    def walk(cmd: Command, prog: str) -> None:
        live_map[prog] = help_text(cmd, prog, io.StringIO())
        for sub in cmd.commands:
            if sub.passthrough and sub.name == "cloud":
                walk(cloud_cli.CLOUD, f"{prog} {sub.name}")
            else:
                walk(sub, f"{prog} {sub.name}")

    walk(cli_mod.YASBC, cli_mod.YASBC.name)
    assert doc_map == live_map


# ---------------------------------------------------------------------------
# Upstream feature formal-verification fixes (ServerMonitor, Clock, Bar, OBS)
# ---------------------------------------------------------------------------


def test_server_monitor_continue_from_filters_removed_and_protects_shared_feed(qapp: QGuiApplication) -> None:
    from core.services.server_monitor.servers import Server
    from core.services.server_monitor.service import ServerCheckFeed, ServerSettings

    s1 = Server("One", "http://127.0.0.1:1111", saved=True)
    s2 = Server("Two", "http://127.0.0.1:2222", saved=True)
    old = ServerCheckFeed(ServerSettings((s1, s2), True, False, 2, 60, 14, False, False))
    old._timer.stop()  # pyright: ignore[reportPrivateUsage]
    old.statuses = {
        s1.url: {
            "url": s1.url,
            "name": s1.name,
            "status": "Offline",
            "response_time": None,
            "response_code": None,
            "ssl": None,
        },
        s2.url: {
            "url": s2.url,
            "name": s2.name,
            "status": "Online",
            "response_time": 12,
            "response_code": 200,
            "ssl": None,
        },
    }

    # Removed server S1 must not leak into new feed statuses
    trimmed = ServerCheckFeed(ServerSettings((s2,), True, False, 2, 60, 14, False, False))
    trimmed._timer.stop()  # pyright: ignore[reportPrivateUsage]
    trimmed.continue_from(old)
    trimmed._timer.stop()  # pyright: ignore[reportPrivateUsage]
    assert set(trimmed.statuses.keys()) == {s2.url}

    # Second widget joining an already-populated shared feed must not wipe fresh S2 status
    old_only_s1 = ServerCheckFeed(ServerSettings((s1,), True, False, 2, 60, 14, False, False))
    old_only_s1._timer.stop()  # pyright: ignore[reportPrivateUsage]
    old_only_s1.statuses = {s1.url: old.statuses[s1.url]}
    shared = ServerCheckFeed(ServerSettings((s1, s2), True, False, 2, 60, 14, False, False))
    shared._timer.stop()  # pyright: ignore[reportPrivateUsage]
    shared.statuses = dict(old.statuses)
    shared.continue_from(old_only_s1)
    shared._timer.stop()  # pyright: ignore[reportPrivateUsage]
    assert set(shared.statuses.keys()) == {s1.url, s2.url}


def test_saved_servers_and_cities_sanitize_and_persist_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.services.clock.cities import CITIES_FILE, SavedCities
    from core.services.server_monitor.servers import SERVERS_FILE, SavedServers, Server

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    servers_path = tmp_path / "YASB" / SERVERS_FILE
    servers_path.parent.mkdir(parents=True, exist_ok=True)
    servers_path.write_text('{"not": "a list"}', encoding="utf-8")
    ss = SavedServers()
    assert ss.servers == []
    item = Server("API", "http://127.0.0.1:9999", saved=True)
    ss.save(Server("", "", saved=True), item)
    ss.save(Server("", "", saved=True), item)
    assert ss.servers == [item]

    cities_path = tmp_path / "YASB" / CITIES_FILE
    cities_path.parent.mkdir(parents=True, exist_ok=True)
    cities_path.write_text('{"cities": ["Tokyo", "Tokyo", "Mars"], "shown": "London"}', encoding="utf-8")
    sc = SavedCities()
    assert sc.names == ["Tokyo"]
    assert sc.shown == ""
    sc.show("Tokyo")
    sc2 = SavedCities()
    assert sc2.names == ["Tokyo"] and sc2.shown == "Tokyo"


def test_bar_widget_only_reload_rolls_back_config_on_failed_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import MethodType, SimpleNamespace
    from typing import cast

    from core.bar import manager as bar_mgr_mod
    from core.bar.window import BarWindow

    cfg1 = YasbConfig.model_validate({"bars": {"top": {"widgets": {"left": ["Clock"]}}}})
    cfg2 = YasbConfig.model_validate({"bars": {"top": {"widgets": {"left": ["Clock", "Battery"]}}}})

    def _fail_rebuild() -> bool:
        return False

    def _noop() -> None:
        pass

    def _fake_get_config(show_error_dialog: bool = False) -> YasbConfig:
        _ = show_error_dialog
        return cfg2

    fake_bar = SimpleNamespace(name="top", config=cfg1.bars["top"], rebuild=_fail_rebuild, _on_screen_changed=_noop)
    fake_bar.apply_config = MethodType(BarWindow.apply_config, fake_bar)
    mgr = bar_mgr_mod.BarManager.__new__(bar_mgr_mod.BarManager)
    mgr.config = cfg1
    mgr.bars = [cast(Any, fake_bar)]
    mgr._qml_timer = cast(Any, SimpleNamespace(stop=_noop))  # pyright: ignore[reportPrivateUsage]
    mgr._changed_qml = set()  # pyright: ignore[reportPrivateUsage]
    mgr._finish_loading = cast(Any, _noop)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(bar_mgr_mod, "get_config", _fake_get_config)
    mgr.on_config_modified()
    assert fake_bar.config == cfg1.bars["top"]


def test_obs_special_inputs_reset_mute_on_source_change_and_guard_scenes() -> None:
    from types import SimpleNamespace
    from typing import cast

    from core.services.obs.studio import ObsConnection, idle_state

    def _noop(*_a: object, **_kw: object) -> None:
        pass

    def _false() -> bool:
        return False

    conn = ObsConnection.__new__(ObsConnection)
    conn.state = idle_state()
    conn.state["microphone"] = {"name": "Mic 1", "muted": True}
    conn._poll = cast(Any, SimpleNamespace(isActive=_false, start=_noop, stop=_noop))  # pyright: ignore[reportPrivateUsage]
    conn.request = cast(Any, _noop)
    conn.changed = cast(Any, SimpleNamespace(emit=_noop))

    conn._apply("GetSpecialInputs", {"mic1": "Mic 2"})  # pyright: ignore[reportPrivateUsage]
    assert conn.state["microphone"] == {"name": "Mic 2", "muted": False}

    conn.state["microphone"] = {"name": "Mic 2", "muted": True}
    conn._apply("GetSpecialInputs", {"mic1": None})  # pyright: ignore[reportPrivateUsage]
    assert conn.state["microphone"] == {"name": "", "muted": False}

    conn._apply(  # pyright: ignore[reportPrivateUsage]
        "GetSceneList",
        {"scenes": ["bad", {"missing": 1}, {"sceneName": "Gaming"}], "currentProgramSceneName": "Gaming"},
    )
    assert conn.state["scenes"] == ["Gaming"]
    assert conn.state["scene"] == "Gaming"
