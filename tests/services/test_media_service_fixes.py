# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6.QtGui import QGuiApplication

from core.services.media import media as media_module
from core.services.media.media import MediaService, _Playback, _Timeline


def no_thread(_service: MediaService) -> None:
    pass


def resolve_name(app_id: str) -> str:
    return app_id.title()


def resolve_process(app_id: str) -> str:
    return f"{app_id}.exe"


@pytest.fixture
def service(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[MediaService]:
    monkeypatch.setattr(MediaService, "_run", no_thread)
    monkeypatch.setattr(MediaService, "_instance", None)
    monkeypatch.setattr(media_module, "resolve_source_app_name", resolve_name)
    monkeypatch.setattr(media_module, "get_process_name_for_aumid", resolve_process)
    svc = MediaService.instance()
    yield svc
    svc._loop.close()


class FakeSession:
    """Controllable WinRT MediaSession double for async/callback interleaving tests."""

    def __init__(self, app_id: str) -> None:
        self.source_app_user_model_id = app_id
        self.properties_callbacks: list[Callable[[Any, Any], None]] = []
        self.timeline_callbacks: list[Callable[[Any, Any], None]] = []
        self.playback_callbacks: list[Callable[[Any, Any], None]] = []
        self.properties_queue: list[asyncio.Future[Any]] = []
        self.seek_queue: list[asyncio.Future[bool]] = []
        self.properties_calls = 0

    def add_media_properties_changed(self, handler: Callable[[Any, Any], None]) -> int:
        self.properties_callbacks.append(handler)
        return len(self.properties_callbacks)

    def remove_media_properties_changed(self, _token: int) -> None:
        pass

    def add_timeline_properties_changed(self, handler: Callable[[Any, Any], None]) -> int:
        self.timeline_callbacks.append(handler)
        return len(self.timeline_callbacks)

    def remove_timeline_properties_changed(self, _token: int) -> None:
        pass

    def add_playback_info_changed(self, handler: Callable[[Any, Any], None]) -> int:
        self.playback_callbacks.append(handler)
        return len(self.playback_callbacks)

    def remove_playback_info_changed(self, _token: int) -> None:
        pass

    def try_get_media_properties_async(self) -> Coroutine[Any, Any, Any]:
        self.properties_calls += 1
        fut = self.properties_queue.pop(0)

        async def wait_props() -> Any:
            return await fut

        return wait_props()

    def try_change_playback_position_async(self, _ticks: int) -> Coroutine[Any, Any, bool]:
        fut = self.seek_queue.pop(0)

        async def wait_seek() -> bool:
            return await fut

        return wait_seek()


def fake_props(title: str, artist: str = "", album: str = "", thumbnail: Any = None) -> SimpleNamespace:
    return SimpleNamespace(title=title, artist=artist, album_title=album, thumbnail=thumbnail)


def playback(**changes: Any) -> _Playback:
    fields: dict[str, Any] = {
        "playing": True,
        "rate": 1.0,
        "can_play_pause": True,
        "can_previous": True,
        "can_next": True,
        "can_seek": True,
        "can_shuffle": False,
        "can_repeat": False,
        "shuffle": False,
        "repeat": "none",
    }
    return _Playback(**(fields | changes))


def test_sync_properties_aba_forget_retrack_does_not_overwrite_new_session(
    service: MediaService, monkeypatch: pytest.MonkeyPatch
) -> None:
    art_reads: list[Any] = []

    async def fake_read_art(ref: Any) -> bytes | None:
        art_reads.append(ref)
        return cast(bytes, ref)

    monkeypatch.setattr(media_module, "_read_art", fake_read_art)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        old_session = FakeSession("spotify")
        new_session = FakeSession("spotify")
        old_fut: asyncio.Future[Any] = loop.create_future()
        new_fut: asyncio.Future[Any] = loop.create_future()
        old_session.properties_queue.append(old_fut)
        new_session.properties_queue.append(new_fut)

        service._track("spotify", cast(Any, old_session))
        old_task = asyncio.create_task(service._sync_properties("spotify"))
        await asyncio.sleep(0)

        service._forget("spotify")
        service._track("spotify", cast(Any, new_session))

        new_fut.set_result(fake_props("New Song", "New Artist", "New Album", b"new-art"))
        await service._sync_properties("spotify")

        assert service._players["spotify"].title == "New Song"
        assert service._players["spotify"].art == b"new-art"
        assert service._players["spotify"].art_revision == 1

        old_fut.set_result(fake_props("Old Song", "Old Artist", "Old Album", b"old-art"))
        await old_task

        player = service._players["spotify"]
        assert (player.title, player.artist, player.album) == ("New Song", "New Artist", "New Album")
        assert player.art == b"new-art"
        assert player.art_revision == 1
        assert art_reads == [b"new-art"]

    service._loop.run_until_complete(scenario())


def test_sync_properties_aba_during_art_read_does_not_overwrite_new_session(
    service: MediaService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        old_art_fut: asyncio.Future[bytes | None] = loop.create_future()

        async def fake_read_art(ref: Any) -> bytes | None:
            if ref == "old-thumb":
                return await old_art_fut
            return b"new-art"

        monkeypatch.setattr(media_module, "_read_art", fake_read_art)

        old_session = FakeSession("spotify")
        new_session = FakeSession("spotify")
        old_fut: asyncio.Future[Any] = loop.create_future()
        old_fut.set_result(fake_props("Old Song", "Old Artist", "Old Album", "old-thumb"))
        new_fut: asyncio.Future[Any] = loop.create_future()
        new_fut.set_result(fake_props("New Song", "New Artist", "New Album", "new-thumb"))
        old_session.properties_queue.append(old_fut)
        new_session.properties_queue.append(new_fut)

        service._track("spotify", cast(Any, old_session))
        old_task = asyncio.create_task(service._sync_properties("spotify"))
        await asyncio.sleep(0)

        # Old coroutine is now suspended inside _read_art("old-thumb")
        service._forget("spotify")
        service._track("spotify", cast(Any, new_session))
        await service._sync_properties("spotify")

        assert service._players["spotify"].title == "New Song"
        assert service._players["spotify"].art == b"new-art"
        assert service._art_revision == 1

        old_art_fut.set_result(b"old-art")
        await old_task

        player = service._players["spotify"]
        assert (player.title, player.artist, player.album) == ("New Song", "New Artist", "New Album")
        assert player.art == b"new-art"
        assert player.art_revision == 1
        assert service._art_revision == 1

    service._loop.run_until_complete(scenario())


def test_sync_properties_aba_reused_session_object_blocked_by_monotonic_read(
    service: MediaService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_read_art(ref: Any) -> bytes | None:
        return cast(bytes, ref)

    monkeypatch.setattr(media_module, "_read_art", fake_read_art)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        reused_session = FakeSession("spotify")
        old_fut: asyncio.Future[Any] = loop.create_future()
        new_fut: asyncio.Future[Any] = loop.create_future()
        reused_session.properties_queue.extend([old_fut, new_fut])

        service._track("spotify", cast(Any, reused_session))
        old_task = asyncio.create_task(service._sync_properties("spotify"))
        await asyncio.sleep(0)

        service._forget("spotify")
        service._track("spotify", cast(Any, reused_session))

        # New incarnation has not finished yet, then completes with fresh metadata
        new_fut.set_result(fake_props("Fresh Song", "Fresh Artist", "Fresh Album", b"fresh-art"))
        await service._sync_properties("spotify")

        old_fut.set_result(fake_props("Stale Song", "Stale Artist", "Stale Album", b"stale-art"))
        await old_task

        player = service._players["spotify"]
        assert player.title == "Fresh Song"
        assert player.art == b"fresh-art"
        assert service._property_reads["spotify"] == 2

    service._loop.run_until_complete(scenario())


def test_sync_properties_stale_read_blocked_even_before_new_session_syncs(
    service: MediaService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_read_art(ref: Any) -> bytes | None:
        return cast(bytes, ref)

    monkeypatch.setattr(media_module, "_read_art", fake_read_art)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        old_session = FakeSession("spotify")
        new_session = FakeSession("spotify")
        old_fut: asyncio.Future[Any] = loop.create_future()
        old_session.properties_queue.append(old_fut)

        service._track("spotify", cast(Any, old_session))
        old_task = asyncio.create_task(service._sync_properties("spotify"))
        await asyncio.sleep(0)

        service._forget("spotify")
        service._track("spotify", cast(Any, new_session))

        old_fut.set_result(fake_props("Stale Song", "Stale Artist", "Stale Album", b"stale-art"))
        await old_task

        player = service._players["spotify"]
        assert (player.title, player.artist, player.album, player.art) == ("", "", "", None)

    service._loop.run_until_complete(scenario())


def test_sync_properties_allows_fresh_updates_and_preserves_unchanged_art_revision(
    service: MediaService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_read_art(ref: Any) -> bytes | None:
        return cast(bytes, ref)

    monkeypatch.setattr(media_module, "_read_art", fake_read_art)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        s1 = FakeSession("spotify")
        for props in (
            fake_props("Track 1", "Artist A", "Album 1", b"art-1"),
            fake_props("Track 2", "Artist A", "Album 1", b"art-1"),
        ):
            fut: asyncio.Future[Any] = loop.create_future()
            fut.set_result(props)
            s1.properties_queue.append(fut)

        service._track("spotify", cast(Any, s1))
        await service._sync_properties("spotify")
        assert (service._players["spotify"].title, service._players["spotify"].art_revision) == ("Track 1", 1)

        await service._sync_properties("spotify")
        assert (service._players["spotify"].title, service._players["spotify"].art_revision) == ("Track 2", 1)

        service._forget("spotify")
        s2 = FakeSession("spotify")
        fut3: asyncio.Future[Any] = loop.create_future()
        fut3.set_result(fake_props("Track 3", "Artist B", "Album 2", b"art-2"))
        s2.properties_queue.append(fut3)
        service._track("spotify", cast(Any, s2))
        await service._sync_properties("spotify")
        assert (
            service._players["spotify"].title,
            service._players["spotify"].art,
            service._players["spotify"].art_revision,
        ) == (
            "Track 3",
            b"art-2",
            2,
        )

    service._loop.run_until_complete(scenario())


def test_stale_timeline_and_playback_callbacks_ignored_after_forget_retrack(
    service: MediaService, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_session = FakeSession("spotify")
    new_session = FakeSession("spotify")

    timelines: dict[Any, _Timeline] = {
        old_session: _Timeline(position=15.0, updated=2000.0, duration=300.0),
        new_session: _Timeline(position=40.0, updated=1500.0, duration=180.0),
    }
    playbacks: dict[Any, _Playback] = {
        old_session: playback(playing=False, rate=0.5, shuffle=True, repeat="track"),
        new_session: playback(playing=True, rate=1.5, shuffle=False, repeat="list"),
    }

    def read_timeline(session: Any) -> _Timeline:
        return timelines[session]

    def read_playback(session: Any) -> _Playback:
        return playbacks[session]

    monkeypatch.setattr(media_module, "_read_timeline", read_timeline)
    monkeypatch.setattr(media_module, "_read_playback", read_playback)

    service._track("spotify", cast(Any, old_session))
    old_timeline_cb = old_session.timeline_callbacks[0]
    old_playback_cb = old_session.playback_callbacks[0]

    # Queue stale callbacks from old session before forget/re-track
    old_timeline_cb(old_session, None)
    old_playback_cb(old_session, None)

    service._forget("spotify")
    service._track("spotify", cast(Any, new_session))
    service._apply_playback("spotify", playbacks[new_session])
    service._apply_timeline("spotify", timelines[new_session])

    # Drain queued stale callbacks on the event loop
    service._loop.run_until_complete(asyncio.sleep(0))

    player = service._players["spotify"]
    assert (player.position, player.position_time, player.duration) == (40.0, 1500.0, 180.0)
    assert (player.playing, player.rate, player.shuffle, player.repeat) == (True, 1.5, False, "list")

    # Fresh callbacks from new_session still apply normally
    timelines[new_session] = _Timeline(position=55.0, updated=2100.0, duration=185.0)
    playbacks[new_session] = playback(playing=False, rate=1.0, shuffle=True, repeat="none")
    new_session.timeline_callbacks[0](new_session, None)
    new_session.playback_callbacks[0](new_session, None)
    service._loop.run_until_complete(asyncio.sleep(0))

    player = service._players["spotify"]
    assert player.duration == 185.0
    assert (player.playing, player.rate, player.shuffle, player.repeat) == (False, 1.0, True, "none")


def test_stale_properties_callback_ignored_after_forget_retrack(service: MediaService) -> None:
    old_session = FakeSession("spotify")
    new_session = FakeSession("spotify")

    service._track("spotify", cast(Any, old_session))
    old_session.properties_callbacks[0](old_session, None)

    service._forget("spotify")
    service._track("spotify", cast(Any, new_session))

    async def drain() -> None:
        await asyncio.sleep(0)
        if service._tasks:
            await asyncio.gather(*list(service._tasks))

    service._loop.run_until_complete(drain())

    assert new_session.properties_calls == 0


def test_stale_seek_does_not_overwrite_retracked_session_position(
    service: MediaService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(media_module, "time", SimpleNamespace(time=lambda: 5000.0))

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        old_session = FakeSession("spotify")
        new_session = FakeSession("spotify")
        seek_fut: asyncio.Future[bool] = loop.create_future()
        old_session.seek_queue.append(seek_fut)

        service._track("spotify", cast(Any, old_session))
        seek_task = asyncio.create_task(service._seek("spotify", 99.0))
        await asyncio.sleep(0)

        service._forget("spotify")
        service._track("spotify", cast(Any, new_session))
        service._players["spotify"] = replace(service._players["spotify"], position=5.0, position_time=1000.0)

        seek_fut.set_result(True)
        await seek_task

        player = service._players["spotify"]
        assert (player.position, player.position_time) == (5.0, 1000.0)

    service._loop.run_until_complete(scenario())
