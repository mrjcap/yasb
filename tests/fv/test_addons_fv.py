# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownMemberType=false

"""Formal-verification regression tests for addons-install-and-config defects."""

from __future__ import annotations

import hashlib
import io
import json
import threading
import zipfile
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtGui import QGuiApplication

from core.addons import operations
from core.addons.window import Addons
from tests.support.qt import wait


def _zip_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for rel, body in files.items():
            archive.writestr(rel, body)
    return buf.getvalue()


def test_addons_001_install_release_preserves_backup_when_swap_and_rollback_both_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "author.clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps({"id": "author.clock", "type": "widget", "version": 1, "title": "Clock"}),
        encoding="utf-8",
    )

    payload = _zip_bytes(
        {
            "Clock.qml": "Item { id: v2 }\n",
            "manifest.json": json.dumps({"id": "author.clock", "type": "widget", "version": 2}),
        }
    )
    monkeypatch.setattr(operations, "addons_file", lambda _path: payload)
    monkeypatch.setattr(operations, "report_install", lambda *_args: None)

    orig_rename = Path.rename

    def fail_swap_and_rollback(self: Path, target: Path) -> Path:
        if self.name == "extracted" and target == folder:
            raise PermissionError(13, "swap blocked", str(target))
        if self.name == "old" and target == folder:
            raise PermissionError(13, "rollback blocked", str(target))
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_swap_and_rollback)

    with pytest.raises(PermissionError, match="swap blocked"):
        operations.install_release(
            {"id": "author.clock", "type": "widget"},
            {"version": 2, "sha256": hashlib.sha256(payload).hexdigest()},
            folder,
        )

    assert not folder.exists()
    preserved = [p / "old" for p in tmp_path.iterdir() if p != folder and (p / "old").is_dir()]
    assert len(preserved) == 1
    assert (preserved[0] / "Clock.qml").read_text(encoding="utf-8") == "Item { id: v1 }\n"
    assert not (preserved[0].parent / "extracted").exists()


def test_addons_001_install_repository_preserves_backup_when_swap_and_rollback_both_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "https://github.com/author/my-clock"
    folder = tmp_path / "author.clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps({"id": "author.clock", "type": "widget", "title": "Clock", "description": "C", "version": 1}),
        encoding="utf-8",
    )

    manifest_v2 = {"id": "author.clock", "type": "widget", "title": "Clock", "description": "C", "version": 2}
    payload = _zip_bytes(
        {
            "repo-main/Clock.qml": "Item { id: v2 }\n",
            "repo-main/manifest.json": json.dumps(manifest_v2),
        }
    )
    monkeypatch.setattr(operations, "download", lambda _url: payload)

    orig_rename = Path.rename

    def fail_swap_and_rollback(self: Path, target: Path) -> Path:
        if self.name == "extracted" and target == folder:
            raise PermissionError(13, "swap blocked", str(target))
        if self.name == "old" and target == folder:
            raise PermissionError(13, "rollback blocked", str(target))
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_swap_and_rollback)

    with pytest.raises(PermissionError, match="swap blocked"):
        operations.install_repository(repo, manifest_v2, folder)

    preserved = [p / "old" for p in tmp_path.iterdir() if p != folder and (p / "old").is_dir()]
    assert len(preserved) == 1
    assert (preserved[0] / "Clock.qml").read_text(encoding="utf-8") == "Item { id: v1 }\n"
    assert not (preserved[0].parent / "extracted").exists()


def test_addons_002_stale_refresh_does_not_clobber_newer_catalog_or_popular(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_entered = threading.Event()
    release_first = threading.Event()
    pop_first_entered = threading.Event()
    release_pop_first = threading.Event()
    index_call = 0
    pop_call = 0
    lock = threading.Lock()

    fresh_entry = {
        "id": "author.clock",
        "type": "widget",
        "author": "author",
        "title": "Clock",
        "description": "Clock",
        "versions": [{"version": 2, "released": "2026-12-01", "sha256": "0" * 64}],
    }

    def fake_index() -> dict[str, Any]:
        nonlocal index_call
        with lock:
            index_call += 1
            n = index_call
        if n == 1:
            first_entered.set()
            release_first.wait(timeout=3.0)
            raise OSError("stale timeout")
        return {"author.clock": fresh_entry}

    fake_index.cache_clear = lambda: None  # type: ignore[attr-defined]

    def fake_popularity() -> dict[str, dict[str, int]]:
        nonlocal pop_call
        with lock:
            pop_call += 1
            n = pop_call
        if n == 1:
            pop_first_entered.set()
            release_pop_first.wait(timeout=3.0)
            return {"author.clock": {"week": 1, "month": 1}}
        return {"author.clock": {"week": 50, "month": 200}}

    monkeypatch.setattr(operations, "addons_index", fake_index)
    monkeypatch.setattr(operations, "popularity", fake_popularity)
    monkeypatch.setattr(operations, "installed", list)

    addons = Addons()
    addons.refresh()
    assert first_entered.wait(timeout=2.0)
    assert pop_first_entered.wait(timeout=2.0)

    addons.refresh()
    for _ in range(100):
        if addons.state == "ready" and addons.popular.get("author.clock", {}).get("week") == 50:
            break
        wait(20)

    assert addons.state == "ready"
    assert addons.error == ""
    assert len(addons.addons) == 1 and addons.addons[0]["id"] == "author.clock"
    assert addons.popular == {"author.clock": {"week": 50, "month": 200}}

    release_first.set()
    release_pop_first.set()
    wait(100)

    assert addons.state == "ready"
    assert addons.error == ""
    assert len(addons.addons) == 1 and addons.addons[0]["id"] == "author.clock"
    assert addons.popular == {"author.clock": {"week": 50, "month": 200}}
    addons.wait()


def test_addons_003_case_insensitive_busy_guard_prevents_concurrent_same_folder_install(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_entered = threading.Event()
    release_first = threading.Event()
    install_calls: list[str] = []
    call_lock = threading.Lock()

    def fake_index() -> dict[str, Any]:
        return {
            "author.clock": {
                "id": "author.clock",
                "type": "widget",
                "title": "Clock",
                "versions": [{"version": 1, "sha256": "0" * 64}],
            }
        }

    def fake_install(addon_id: str, _kind: str, _unpack: Any) -> Path | None:
        with call_lock:
            install_calls.append(addon_id)
        if len(install_calls) == 1:
            first_entered.set()
            release_first.wait(timeout=3.0)
        return None

    monkeypatch.setattr(operations, "addons_index", fake_index)
    monkeypatch.setattr(operations, "install", fake_install)
    monkeypatch.setattr(operations, "installed", list)

    addons = Addons()
    addons._addons = [{"id": "author.clock", "type": "widget"}]

    addons.install("author.clock")
    assert first_entered.wait(timeout=2.0)

    addons.install("Author.Clock")
    addons.install("AUTHOR.CLOCK")
    wait(50)

    assert install_calls == ["author.clock"]
    assert addons.busy == ["author.clock"]

    release_first.set()
    addons.wait()
    wait(50)
    assert addons.busy == []


def test_addons_003_update_all_deduplicates_case_variant_ids(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    addons = Addons()
    addons._installed = [
        {"id": "Author.Clock", "type": "widget", "title": "Clock", "update": 2, "folder": "f1"},
        {"id": "author.clock", "type": "widget", "title": "Clock", "update": 2, "folder": "f2"},
        {"id": "author.other", "type": "widget", "title": "Other", "update": 2, "folder": "f3"},
    ]
    addons._busy = ["author.clock"]
    started: list[str] = []
    monkeypatch.setattr(addons, "update", started.append)

    addons.updateAll()
    assert started == ["author.other"]
