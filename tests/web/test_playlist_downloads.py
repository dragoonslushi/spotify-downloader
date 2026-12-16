"""
Tests for downloading track, playlist, album and artist URLs through the web UI.
"""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from spotdl.download.progress_handler import ProgressHandler
from spotdl.types.options import DownloaderOptions
from spotdl.types.song import Song
from spotdl.utils import web as web_utils
from spotdl.utils.config import DOWNLOADER_OPTIONS
from spotdl.utils.web import Client, app_state
from spotdl.web import routes

PLAYLIST = "https://open.spotify.com/playlist/1Ft2TksegpwhljNNeKNpRe"
ALBUM = "https://open.spotify.com/album/1weenld61qoidwYuZ1GESA"
ARTIST = "https://open.spotify.com/artist/0gxyHStUsqpMadRV0Di1Qt"
TRACK = "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
BAD = "https://open.spotify.com/playlist/0000000000000000000000"  # well-formed ID that Spotify cannot find


def make_song(index: int) -> Song:
    """Build a Song without touching Spotify"""

    return Song.from_dict(
        {
            "name": f"Song {index}",
            "artists": ["Artist"],
            "artist": "Artist",
            "genres": [],
            "disc_number": 1,
            "disc_count": 1,
            "album_name": "Album",
            "album_artist": "Artist",
            "duration": 100,
            "year": 2020,
            "date": "2020-01-01",
            "track_number": index,
            "tracks_count": 3,
            "song_id": f"id{index}",
            "explicit": False,
            "publisher": "Publisher",
            "url": f"https://open.spotify.com/track/id{index}",
            "isrc": None,
            "copyright_text": None,
            "cover_url": None,
        }
    )


@pytest.fixture(autouse=True)
def fake_app_state(monkeypatch):
    """Set up the parts of the app state that clients use"""

    monkeypatch.setattr(
        app_state,
        "downloader_settings",
        DownloaderOptions(**DOWNLOADER_OPTIONS),  # type: ignore
        raising=False,
    )
    monkeypatch.setattr(
        app_state, "web_settings", {"web_use_output_dir": False}, raising=False
    )
    monkeypatch.setattr(app_state, "loop", None, raising=False)
    monkeypatch.setattr(
        app_state, "logger", logging.getLogger("spotdl-test"), raising=False
    )
    monkeypatch.setattr(app_state, "clients", {})
    routes._background_tasks.clear()
    # ProgressTracker.songs is shared by every tracker, so reset it per test
    ProgressHandler(simple_tui=True).progress_tracker.songs.clear()


@pytest.fixture(autouse=True)
def fake_downloader(monkeypatch):
    """Don't create a real downloader, it needs ffmpeg"""

    monkeypatch.setattr(
        web_utils,
        "Downloader",
        lambda settings, loop=None: SimpleNamespace(
            settings=dict(settings), progress_handler=ProgressHandler(simple_tui=True)
        ),
    )


@pytest.fixture()
def client():
    client = Client("test-client")
    app_state.clients[client.client_id] = client

    return client


async def read_events(handler, signals, limit=None):
    """Call a datastar route handler and return the events it sends as text.

    limit stops after that many chunks, for streams that never end.
    """

    response = await handler(signals)
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk if isinstance(chunk, str) else chunk.decode())
        if limit is not None and len(chunks) >= limit:
            break

    await response.body_iterator.aclose()
    return "".join(chunks)


async def finish_background_tasks():
    """Wait for background downloads started by the search handler"""

    while routes._background_tasks:
        await asyncio.gather(*list(routes._background_tasks))


def search_signals(term):
    return {
        "client_id": "test-client",
        "search_term": term,
        "datastar": json.dumps({}),
    }


def queued(client):
    return client.downloader.progress_handler.progress_tracker.songs


@pytest.mark.parametrize(
    "url, count",
    [(PLAYLIST, 6), (ALBUM, 3), (ARTIST, 4), (TRACK, 1)],
)
async def test_url_is_expanded_and_all_songs_queued(client, monkeypatch, url, count):
    """Playlist, album, artist and track URLs are expanded and queued up front"""

    resolved = []

    def fake_get_simple_songs(query, **kwargs):
        resolved.append(query)
        return [make_song(i) for i in range(count)]

    downloaded = []
    release = asyncio.Event()

    async def fake_pool_download(song):
        # Nothing is downloaded until the test lets it, so we can check
        # that every song is already in the queue
        await release.wait()
        downloaded.append(song.name)
        return song, Path("/tmp/song.mp3")

    monkeypatch.setattr(routes, "get_simple_songs", fake_get_simple_songs)
    client.downloader.pool_download = fake_pool_download

    body = await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": url},
    )

    assert resolved == [[url]]
    assert "/downloads" in body
    assert len(queued(client)) == count
    assert all(entry.message == "Queued" for entry in queued(client).values())
    assert downloaded == []

    release.set()
    await finish_background_tasks()

    assert sorted(downloaded) == sorted(f"Song {i}" for i in range(count))
    assert client.download_errors == {}
    assert client.active_download_urls == set()


async def test_url_search_does_not_fall_through_to_text_search(client, monkeypatch):
    """After handling a URL, the search handler doesn't also search for it as text"""

    searches = []
    monkeypatch.setattr(
        routes, "get_search_results", lambda term: searches.append(term) or []
    )
    monkeypatch.setattr(
        routes, "get_simple_songs", lambda query, **kwargs: [make_song(0)]
    )

    async def fake_pool_download(song):
        return song, Path("/tmp/song.mp3")

    client.downloader.pool_download = fake_pool_download

    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": TRACK},
    )
    await finish_background_tasks()

    assert searches == []


async def test_text_search_still_returns_results(client, monkeypatch):
    """A plain search term still returns the search results"""

    monkeypatch.setattr(routes, "get_search_results", lambda term: [make_song(0)])

    body = await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": "song 0"},
    )

    assert "search-list" in body
    assert "/downloads" not in body


async def test_bad_url_error_is_shown_on_downloads_page(client, monkeypatch):
    """A URL that can't be resolved is reported on the downloads page"""

    def fail(query, **kwargs):
        raise RuntimeError(f"Invalid URL: {query[0]}")

    monkeypatch.setattr(routes, "get_simple_songs", fail)

    body = await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": BAD},
    )
    await finish_background_tasks()

    assert "/downloads" in body
    assert client.download_errors == {BAD: f"Invalid URL: {BAD}"}

    page = await read_events(
        routes.handle_get_client_downloads, {"client_id": "test-client"}, limit=1
    )
    assert "download-errors" in page
    assert "Invalid URL" in page
    assert client.active_download_urls == set()


async def test_empty_result_is_an_error(client, monkeypatch):
    """A URL that resolves to no songs is reported as an error"""

    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **kwargs: [])

    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": PLAYLIST},
    )
    await finish_background_tasks()

    assert PLAYLIST in client.download_errors
    assert "No songs found" in client.download_errors[PLAYLIST]


async def test_partial_failure_is_reported(client, monkeypatch):
    """If some songs fail, the others still download and the failure is shown"""

    monkeypatch.setattr(
        routes,
        "get_simple_songs",
        lambda query, **kwargs: [make_song(i) for i in range(3)],
    )
    downloaded = []

    async def fake_pool_download(song):
        if song.name == "Song 1":
            raise RuntimeError("boom")
        if song.name == "Song 2":
            return song, None
        downloaded.append(song.name)
        return song, Path("/tmp/song.mp3")

    client.downloader.pool_download = fake_pool_download

    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": PLAYLIST},
    )
    await finish_background_tasks()

    assert downloaded == ["Song 0"]
    assert client.download_errors[PLAYLIST].startswith("2 of 3 song(s) failed")
    assert "Song 1" in client.download_errors[PLAYLIST]
    assert "Song 2" in client.download_errors[PLAYLIST]

    tracker = queued(client)
    assert tracker[make_song(1).url].message == "Error"
    assert tracker[make_song(2).url].message == "Error"

    page = await read_events(
        routes.handle_get_client_downloads, {"client_id": "test-client"}, limit=1
    )
    assert "2 of 3 song(s) failed" in page
    assert "badge-error" in page


async def test_download_button_expands_and_reports_errors(client, monkeypatch):
    """The download button on a search result uses the same expansion and error handling"""

    monkeypatch.setattr(
        routes,
        "get_simple_songs",
        lambda query, **kwargs: [make_song(i) for i in range(2)],
    )

    async def fake_pool_download(song):
        return song, Path("/tmp/song.mp3")

    client.downloader.pool_download = fake_pool_download

    body = await read_events(
        routes.handle_post_client_download,
        {"client_id": "test-client", "song_url": ALBUM},
    )

    assert len(queued(client)) == 2
    assert "check-line" in body

    def fail(query, **kwargs):
        raise RuntimeError("nope")

    monkeypatch.setattr(routes, "get_simple_songs", fail)

    body = await read_events(
        routes.handle_post_client_download,
        {"client_id": "test-client", "song_url": BAD},
    )

    assert "error-line" in body
    assert client.download_errors[BAD] == "nope"


async def test_duplicate_request_is_skipped(client, monkeypatch):
    """Submitting the same URL again while it downloads doesn't start it twice"""

    calls = []

    def fake_get_simple_songs(query, **kwargs):
        calls.append(query)
        return [make_song(0)]

    release = asyncio.Event()

    async def fake_pool_download(song):
        await release.wait()
        return song, Path("/tmp/song.mp3")

    monkeypatch.setattr(routes, "get_simple_songs", fake_get_simple_songs)
    client.downloader.pool_download = fake_pool_download

    for _ in range(2):
        body = await read_events(
            routes.handle_get_client_search,
            {"client_id": "test-client", "search_term": PLAYLIST},
        )
        assert "/downloads" in body

    assert calls == [[PLAYLIST]]

    release.set()
    await finish_background_tasks()
    assert client.active_download_urls == set()


async def test_download_continues_after_search_connection_closes(client, monkeypatch):
    """The download runs in the background, so it survives the redirect"""

    monkeypatch.setattr(
        routes, "get_simple_songs", lambda query, **kwargs: [make_song(0)]
    )
    downloaded = []

    async def fake_pool_download(song):
        await asyncio.sleep(0.01)
        downloaded.append(song.name)
        return song, Path("/tmp/song.mp3")

    client.downloader.pool_download = fake_pool_download

    response = await routes.handle_get_client_search(
        {"client_id": "test-client", "search_term": TRACK}
    )
    # Read the redirect, then drop the connection like a browser would
    iterator = response.body_iterator
    await iterator.__anext__()
    await iterator.aclose()

    await finish_background_tasks()
    assert downloaded == ["Song 0"]
