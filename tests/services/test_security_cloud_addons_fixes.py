"""Regression tests for markdown filtering, junction-safe archiving, staged encryption, and addon updates/backups."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.addons import operations
from core.cli.addons import CLIAddonsHandler
from core.cloud.encryption import stream
from core.cloud.errors import FormatError
from core.cloud.restore import create_safety_archive
from core.utils.markdown import strip_images_and_html


def test_strip_images_and_html_blocks_bypasses() -> None:
    payload = "\n".join(
        [
            "![alt][ref]",
            "![outer [inner]](https://evil.example/a.png)",
            "!<img src=x>[alt](https://evil.example/b.png)",
            "Keep <https://example.com> autolink",
            "```python",
            "print('<script>safe()</script>')",
            "```",
            "``inline `<img src=x>` code``",
        ]
    )
    cleaned = strip_images_and_html(payload)
    assert "evil.example" not in cleaned
    assert "![alt][ref]" not in cleaned
    assert "<https://example.com>" in cleaned
    assert "print('<script>safe()</script>')" in cleaned
    assert "``inline `<img src=x>` code``" in cleaned
    assert "evil.example" not in strip_images_and_html("```info`not-a-fence\n<img src=https://evil.example/c.png>")


def test_safety_archive_skips_junctions_and_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "cfg"
    safety = tmp_path / "safety"
    root.mkdir()
    (root / "config.yaml").write_text("bars: {}\n", encoding="utf-8")
    junction_dir = root / "linked"
    junction_dir.mkdir()
    (junction_dir / "secret.txt").write_text("outside", encoding="utf-8")

    real_scandir = os.scandir

    class _WrappedEntry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self._entry = entry
            self.path = entry.path
            self.name = entry.name

        def is_symlink(self) -> bool:
            return self._entry.is_symlink()

        def is_junction(self) -> bool:
            return Path(self._entry.path) == junction_dir

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            return self._entry.is_dir(follow_symlinks=follow_symlinks)

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            return self._entry.is_file(follow_symlinks=follow_symlinks)

    class _WrappedScanDir:
        def __init__(self, path: os.PathLike[str] | str) -> None:
            self._cm = real_scandir(path)

        def __enter__(self) -> list[_WrappedEntry]:
            return [_WrappedEntry(e) for e in self._cm.__enter__()]

        def __exit__(self, *args: object) -> None:
            self._cm.__exit__(None, None, None)

    def fake_scandir(path: os.PathLike[str] | str) -> _WrappedScanDir:
        return _WrappedScanDir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)

    archive = create_safety_archive(root, safety)
    assert archive is not None and archive.is_file()
    with zipfile.ZipFile(archive) as zf:
        assert zf.namelist() == ["config.yaml"]


def test_encrypt_snapshot_same_path_and_truncation(tmp_path: Path) -> None:
    src = tmp_path / "snap.tar"
    src.write_bytes(b"hello world")
    key = bytes(range(32))

    with pytest.raises(FormatError, match="different files"):
        stream.encrypt_snapshot(src, src, key)

    dst = tmp_path / "snap.ysb"
    original_stat = Path.stat

    def fake_stat(self_path: Path, *args: Any, **kwargs: Any) -> Any:
        st = original_stat(self_path, *args, **kwargs)
        if self_path == src:
            return SimpleNamespace(st_size=len(b"hello world") + 10)
        return st

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "stat", fake_stat)
        with pytest.raises(FormatError, match="shrank"):
            stream.encrypt_snapshot(src, dst, key)

    assert not dst.exists()
    assert not list(tmp_path.glob(".snap.ysb.*.tmp"))


def test_per_addon_value_error_does_not_poison_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    a = tmp_path / "author.bad"
    b = tmp_path / "author.good"
    a.mkdir()
    b.mkdir()
    manifests: dict[Path, dict[str, Any]] = {
        a: {"id": "author.bad", "type": "widget", "version": 1},
        b: {"id": "author.good", "type": "widget", "version": 1},
    }

    def fake_installed() -> list[tuple[str, str, Path]]:
        return [("author.bad", "widget", a), ("author.good", "widget", b)]

    def fake_read_manifest(folder: Path) -> dict[str, Any]:
        return manifests[folder]

    def fake_index() -> dict[str, dict[str, Any]]:
        return {}

    def fake_newer(folder: Path, _data: dict[str, Any]) -> int | str:
        if folder == a:
            raise ValueError("No enabled version")
        return 2

    monkeypatch.setattr(operations, "installed", fake_installed)
    monkeypatch.setattr(operations, "read_manifest", fake_read_manifest)
    monkeypatch.setattr(operations, "addons_index", fake_index)
    monkeypatch.setattr(operations, "newer", fake_newer)
    cli = CLIAddonsHandler()
    code = cli.update()
    out = capsys.readouterr().out
    assert code == 1
    assert "author.bad: could not check" in out
    assert "author.good" in out
    assert "1 update available." in out


def test_backup_config_handles_collision(tmp_path: Path) -> None:
    cfg = tmp_path / "yasb"
    old_cfg = tmp_path / "old-cfg"
    cfg.mkdir()
    old_cfg.mkdir()
    (old_cfg / "config.yaml").write_text("bars: {}\n", encoding="utf-8")

    first = operations._backup_config(cfg, old_cfg)  # pyright: ignore[reportPrivateUsage]
    second = operations._backup_config(cfg, old_cfg)  # pyright: ignore[reportPrivateUsage]
    assert first.is_file() and second.is_file()
    assert first != second


def test_addons_qml_case_insensitive_id_matching() -> None:
    repo = Path(__file__).resolve().parents[2]
    installed = (repo / "src/core/qml/Yasb/Addons/InstalledPage.qml").read_text(encoding="utf-8")
    state = (repo / "src/core/qml/Yasb/Addons/AddonsState.qml").read_text(encoding="utf-8")
    assert "toLowerCase()" in installed
    assert "busy.some(" in installed
    assert "toLowerCase()" in state
