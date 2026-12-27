# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import core.services.quick_launch.providers.binance as binance_mod
import core.services.quick_launch.providers.emoji as emoji_mod
import core.services.quick_launch.providers.github_notifications as gh_mod
import core.services.quick_launch.providers.hacker_news as hn_mod
import core.services.quick_launch.providers.snippets as snippets_mod
import core.services.quick_launch.providers.world_clock as wc_mod
from core.services.quick_launch.base_provider import ProviderResult


def test_qlweb001_github_stale_gen_does_not_clobber_active_fetch_gen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch_entered = threading.Event()
    fetch_release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def fake_fetch(_cls: type[Any], _token: str) -> list[dict[str, Any]]:
        nonlocal calls
        with calls_lock:
            calls += 1
        fetch_entered.set()
        fetch_release.wait(2.0)
        return []

    monkeypatch.setattr(gh_mod.GitHubDataManager, "fetch_all_notifications", classmethod(fake_fetch))
    monkeypatch.setattr(gh_mod.GitHubDataManager, "get_token", classmethod(lambda _cls: ""))

    provider = gh_mod.GithubNotificationsProvider({"prefix": "gh", "token": "tok"})
    try:
        # Simulate refresh bumping _fetch_generation from 0 -> 1 before an older caller enters.
        with provider._lock:
            provider._fetch_generation = 1

        # Start legitimate generation-1 fetch.
        provider._fetch_in_background(gen=1)
        assert fetch_entered.wait(2.0)
        assert provider._active_fetch_gen == 1
        assert calls == 1

        # Late caller from generation 0 must NOT clobber _active_fetch_gen or spawn another fetch.
        provider._fetch_in_background(gen=0)
        time.sleep(0.05)

        assert provider._active_fetch_gen == 1
        assert provider._fetching is True
        assert calls == 1
    finally:
        fetch_release.set()
        provider.shutdown()


def test_qlweb002_hacker_news_disk_cache_ignores_stale_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_file = tmp_path / "hacker_news.json"
    monkeypatch.setattr(hn_mod, "_CACHE_FILE", str(cache_file))

    provider = hn_mod.HackerNewsProvider({"prefix": "hn", "cache_ttl": 300})
    now = time.time()
    newer_items = [{"title": "Newer Story", "link": "https://example.com/new"}]
    older_items = [{"title": "Stale Story", "link": "https://example.com/old"}]

    provider._save_disk_cache("frontpage:", now, newer_items)
    provider._save_disk_cache("frontpage:", now - 10.0, older_items)

    on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
    assert on_disk["frontpage:"]["items"] == newer_items
    assert on_disk["frontpage:"]["ts"] == pytest.approx(now)


def test_qlweb003_snippets_concurrent_save_delete_keeps_disk_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snippets_file = tmp_path / "snippets.json"
    monkeypatch.setattr(snippets_mod, "_SNIPPETS_FILE", str(snippets_file))

    provider = snippets_mod.SnippetsProvider({"prefix": "sn"})
    provider.handle_preview_action(
        "save_snippet",
        ProviderResult(title="New", provider="snippets"),
        {"title": "Alpha", "content": "hello"},
    )
    snip_id = provider._snippets[0]["id"]

    orig_write = provider._write_snippets_atomic
    first_entered = threading.Event()
    allow_first = threading.Event()

    def slow_first_write(payload: list[dict[str, Any]]) -> None:
        if any(s.get("id") == snip_id for s in payload) and not first_entered.is_set():
            first_entered.set()
            allow_first.wait(0.2)
        orig_write(payload)

    monkeypatch.setattr(provider, "_write_snippets_atomic", slow_first_write)

    target = ProviderResult(title="Alpha", provider="snippets", action_data={"snippet_id": snip_id})
    t_save = threading.Thread(
        target=provider.handle_preview_action,
        args=("save_snippet", target, {"title": "Alpha edited", "content": "updated"}),
    )
    t_del = threading.Thread(
        target=provider.execute_context_menu_action,
        args=("delete", target),
    )
    t_save.start()
    assert first_entered.wait(2.0)
    t_del.start()
    allow_first.set()
    t_save.join(2.0)
    t_del.join(2.0)

    on_disk = json.loads(snippets_file.read_text(encoding="utf-8"))
    assert on_disk == provider._snippets


def test_qlweb004_emoji_concurrent_pin_unpin_keeps_disk_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pins_file = tmp_path / "emoji_pins.json"
    monkeypatch.setattr(emoji_mod, "_PINNED_FILE", str(pins_file))

    provider = emoji_mod.EmojiProvider({"prefix": ":"})
    orig_save = provider._save_pinned
    first_entered = threading.Event()
    allow_first = threading.Event()

    def slow_first_save(snapshot: dict[str, str] | None = None) -> None:
        if snapshot and "🔥" in snapshot and not first_entered.is_set():
            first_entered.set()
            allow_first.wait(0.2)
        orig_save(snapshot)

    monkeypatch.setattr(provider, "_save_pinned", slow_first_save)

    t_pin = threading.Thread(target=provider.pin_emoji, args=("🔥", "fire"))
    t_unpin = threading.Thread(target=provider.unpin_emoji, args=("🔥",))
    t_pin.start()
    assert first_entered.wait(2.0)
    t_unpin.start()
    allow_first.set()
    t_pin.join(2.0)
    t_unpin.join(2.0)

    on_disk = json.loads(pins_file.read_text(encoding="utf-8"))
    assert on_disk == provider._pinned


def test_qlweb005_world_clock_concurrent_toggle_pin_keeps_disk_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pins_file = tmp_path / "world_clock_pins.json"
    monkeypatch.setattr(wc_mod, "_PINNED_FILE", str(pins_file))

    provider = wc_mod.WorldClockProvider({"prefix": "tz"})
    orig_save = provider._save_pinned
    first_entered = threading.Event()
    allow_first = threading.Event()

    def slow_first_save(snapshot: list[str] | None = None) -> None:
        if snapshot and "Tokyo" in snapshot and not first_entered.is_set():
            first_entered.set()
            allow_first.wait(0.2)
        orig_save(snapshot)

    monkeypatch.setattr(provider, "_save_pinned", slow_first_save)

    item = ProviderResult(title="Tokyo", provider="world_clock", action_data={"city": "Tokyo"})
    t1 = threading.Thread(target=provider.execute_context_menu_action, args=("toggle_pin", item))
    t2 = threading.Thread(target=provider.execute_context_menu_action, args=("toggle_pin", item))
    t1.start()
    assert first_entered.wait(2.0)
    t2.start()
    allow_first.set()
    t1.join(2.0)
    t2.join(2.0)

    on_disk = json.loads(pins_file.read_text(encoding="utf-8"))
    assert on_disk == provider._pinned


def test_qlweb006_binance_set_error_ignored_after_shutdown() -> None:
    provider = binance_mod.BinanceProvider({"prefix": "bn"})
    provider._set_error("Initial error")
    assert provider._error_msg == "Initial error"

    provider.shutdown()
    provider._set_error("Post-shutdown error")
    assert provider._error_msg == "Initial error"

    provider._set_error(None)
    assert provider._error_msg == "Initial error"
