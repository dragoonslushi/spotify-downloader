"""
Tests for web UI URL validation, escaping, cancellation and expansion options.
"""

# pylint: disable=redefined-outer-name

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from spotdl.web import routes
from tests.web import test_playlist_downloads as playlist_tests

# Reuse the fixtures and helpers of the playlist download tests
client = playlist_tests.client
fake_app_state = playlist_tests.fake_app_state
fake_downloader = playlist_tests.fake_downloader
ALBUM = playlist_tests.ALBUM
ARTIST = playlist_tests.ARTIST
PLAYLIST = playlist_tests.PLAYLIST
TRACK = playlist_tests.TRACK
finish_background_tasks = playlist_tests.finish_background_tasks
make_song = playlist_tests.make_song
queued = playlist_tests.queued
read_events = playlist_tests.read_events

NOT_FOUND_PLAYLIST = "https://open.spotify.com/playlist/0000000000000000000000"

HOSTILE_URLS = [
    # QA SSRF probe: local address with spotify.link and open.spotify.com inside
    "http://127.0.0.1:18972/internal?x=https://spotify.link/abc"
    "&y=://open.spotify.com/playlist/zzz",
    "https://spotify.link/abc",
    "spotify.link/abc",
    "https://evil.example/?u=https://open.spotify.com/playlist/1Ft2TksegpwhljNNeKNpRe",
    "https://open.spotify.com.evil.example/playlist/1Ft2TksegpwhljNNeKNpRe",
    "http://open.spotify.com/playlist/1Ft2TksegpwhljNNeKNpRe",
    "https://open.spotify.com/show/1Ft2TksegpwhljNNeKNpRe",
    "https://open.spotify.com/episode/1Ft2TksegpwhljNNeKNpRe",
    "https://open.spotify.com/playlist/doesnotexist000",
    "https://open.spotify.com/playlist/1Ft2TksegpwhljNNeKNpRe/extra",
    "https://open.spotify.com/playlist/1Ft2TksegpwhljNNeKNpR!",
    "spotify:playlist:1Ft2TksegpwhljNNeKNpRe",
]


@pytest.fixture()
def no_downloads(client):  # noqa: F811
    """Make downloads succeed without touching the network"""

    async def fake_pool_download(song):
        return song, Path("/tmp/song.mp3")

    client.downloader.pool_download = fake_pool_download
    return client


@pytest.mark.parametrize(
    "url, normalized",
    [
        (PLAYLIST, PLAYLIST),
        (ALBUM, ALBUM),
        (ARTIST, ARTIST),
        (TRACK, TRACK),
        (PLAYLIST + "?si=abc123", PLAYLIST),
        (
            "https://open.spotify.com/intl-de/album/61H9p7WayFFuWjIfb1dI3T?si=x",
            "https://open.spotify.com/intl-de/album/61H9p7WayFFuWjIfb1dI3T",
        ),
        ("  " + PLAYLIST + "  ", PLAYLIST),
    ],
)
def test_normalize_accepts_spotify_urls(url, normalized):
    assert routes.normalize_spotify_url(url) == normalized


@pytest.mark.parametrize("url", HOSTILE_URLS + [None, 42])
def test_normalize_rejects_other_urls(url):
    assert routes.normalize_spotify_url(url) is None


@pytest.mark.parametrize("term", HOSTILE_URLS)
async def test_hostile_search_terms_are_rejected_before_lookup(
    no_downloads, monkeypatch, term
):
    """Unsupported links show an error and never reach get_simple_songs"""

    calls = []
    searches = []
    monkeypatch.setattr(
        routes, "get_simple_songs", lambda query, **kwargs: calls.append(query) or []
    )
    monkeypatch.setattr(
        routes, "get_search_results", lambda term: searches.append(term) or []
    )

    body = await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": term},
    )
    await finish_background_tasks()

    assert "/downloads" in body
    assert calls == []
    assert searches == []
    assert no_downloads.download_errors == {term: routes.INVALID_URL_MESSAGE}
    assert no_downloads.active_download_urls == set()
    assert len(queued(no_downloads)) == 0

    page = await read_events(
        routes.handle_get_client_downloads, {"client_id": "test-client"}, limit=1
    )
    assert "Not a supported Spotify URL" in page


@pytest.mark.parametrize("term", HOSTILE_URLS)
async def test_hostile_button_urls_are_rejected_before_lookup(
    no_downloads, monkeypatch, term
):
    """POST /client/download/ validates song_url the same way"""

    calls = []
    monkeypatch.setattr(
        routes, "get_simple_songs", lambda query, **kwargs: calls.append(query) or []
    )

    body = await read_events(
        routes.handle_post_client_download,
        {"client_id": "test-client", "song_url": term},
    )

    assert calls == []
    assert "error-line" in body
    assert no_downloads.download_errors == {term: routes.INVALID_URL_MESSAGE}
    assert no_downloads.active_download_urls == set()


async def test_ssrf_probe_makes_no_requests_with_real_lookup(no_downloads):
    """The QA probe, with the real get_simple_songs, sends nothing to a local listener"""

    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):  # pylint: disable=invalid-name
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        do_GET = do_HEAD  # pylint: disable=invalid-name

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    probe = (
        f"http://127.0.0.1:{port}/internal?x=https://spotify.link/abc"
        "&y=://open.spotify.com/playlist/zzz"
    )
    try:
        await read_events(
            routes.handle_get_client_search,
            {"client_id": "test-client", "search_term": probe},
        )
        await finish_background_tasks()
        await read_events(
            routes.handle_post_client_download,
            {
                "client_id": "test-client",
                "song_url": f"http://127.0.0.1:{port}/x?y=https://spotify.link/a",
            },
        )
    finally:
        server.shutdown()
        server.server_close()

    assert hits == []
    assert len(no_downloads.download_errors) == 2


async def test_query_string_is_stripped_for_duplicates(no_downloads, monkeypatch):
    """The same playlist with and without ?si= is one URL"""

    calls = []

    def fake_get_simple_songs(query, **kwargs):
        calls.append(query)
        return [make_song(0)]

    release = asyncio.Event()

    async def slow_download(song):
        await release.wait()
        return song, Path("/tmp/song.mp3")

    monkeypatch.setattr(routes, "get_simple_songs", fake_get_simple_songs)
    no_downloads.downloader.pool_download = slow_download

    for term in (PLAYLIST, PLAYLIST + "?si=0123456789abcdef"):
        await read_events(
            routes.handle_get_client_search,
            {"client_id": "test-client", "search_term": term},
        )

    assert calls == [[PLAYLIST]]
    release.set()
    await finish_background_tasks()
    assert no_downloads.active_download_urls == set()


async def test_expansion_options_match_cli(no_downloads, monkeypatch):
    """ignore_albums and album_type are passed like in console/download.py"""

    no_downloads.downloader_settings["ignore_albums"] = ["live"]
    no_downloads.downloader_settings["album_type"] = "album"
    seen = {}

    def fake_get_simple_songs(query, **kwargs):
        seen.update(kwargs)
        return [make_song(0)]

    monkeypatch.setattr(routes, "get_simple_songs", fake_get_simple_songs)

    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": ARTIST},
    )
    await finish_background_tasks()

    assert seen["albums_to_ignore"] == ["live"]
    assert seen["album_type"] == "album"


async def test_failed_lookup_does_not_start_background_task(no_downloads, monkeypatch):
    def fail(query, **kwargs):
        raise RuntimeError("Playlist not available")

    monkeypatch.setattr(routes, "get_simple_songs", fail)
    started = []
    monkeypatch.setattr(
        routes, "start_background_download", lambda *args: started.append(args)
    )

    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": NOT_FOUND_PLAYLIST},
    )

    assert started == []
    assert no_downloads.download_errors == {
        NOT_FOUND_PLAYLIST: "Playlist not available"
    }


async def test_script_in_term_and_exception_renders_escaped(no_downloads, monkeypatch):
    """Attacker-controlled text is escaped on the downloads page"""

    def fail(query, **kwargs):
        raise RuntimeError("<img src=x onerror=alert(1)>")

    monkeypatch.setattr(routes, "get_simple_songs", fail)

    term = PLAYLIST + '"><script>alert(1)</script>'
    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": term},
    )
    await finish_background_tasks()

    # A valid-looking URL whose lookup fails with an HTML exception message
    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": ALBUM},
    )
    await finish_background_tasks()

    page = await read_events(
        routes.handle_get_client_downloads, {"client_id": "test-client"}, limit=1
    )

    assert "<script>" not in page
    assert "<img src=x" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page


async def test_script_in_song_metadata_renders_escaped(no_downloads, monkeypatch):
    """Autoescape also covers song names in the queue"""

    song = make_song(0)
    song.name = "<script>alert(2)</script>"
    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **kwargs: [song])

    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": TRACK},
    )
    await finish_background_tasks()

    page = await read_events(
        routes.handle_get_client_downloads, {"client_id": "test-client"}, limit=1
    )
    assert "<script>alert(2)" not in page
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in page


def test_button_ids_are_escaped():
    event = routes.error_button('x" onmouseover="alert(1)')
    text = str(event)
    assert 'onmouseover="alert' not in text
    assert "&#34;" in text or "&quot;" in text


async def test_cancel_while_resolving_clears_in_progress_mark(
    no_downloads, monkeypatch
):
    """Cancelling the search while the URL resolves doesn't block later submits"""

    def slow(query, **kwargs):
        time.sleep(0.5)
        return [make_song(0)]

    monkeypatch.setattr(routes, "get_simple_songs", slow)

    response = await routes.handle_get_client_search(
        {"client_id": "test-client", "search_term": PLAYLIST}
    )
    task = asyncio.ensure_future(response.body_iterator.__anext__())
    await asyncio.sleep(0.1)
    assert no_downloads.active_download_urls == {PLAYLIST}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.6)

    assert no_downloads.active_download_urls == set()

    calls = []

    def quick(query, **kwargs):
        calls.append(query)
        return [make_song(0)]

    monkeypatch.setattr(routes, "get_simple_songs", quick)
    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": PLAYLIST},
    )
    await finish_background_tasks()

    assert calls == [[PLAYLIST]]
    assert no_downloads.active_download_urls == set()


async def test_cancel_button_download_clears_in_progress_mark(
    no_downloads, monkeypatch
):
    """Cancelling POST /client/download/ mid-download clears the mark"""

    monkeypatch.setattr(
        routes, "get_simple_songs", lambda query, **kwargs: [make_song(0)]
    )
    started = asyncio.Event()

    async def never_finishes(song):
        started.set()
        await asyncio.sleep(30)
        return song, Path("/tmp/song.mp3")

    no_downloads.downloader.pool_download = never_finishes

    response = await routes.handle_post_client_download(
        {"client_id": "test-client", "song_url": TRACK}
    )

    async def consume():
        async for _ in response.body_iterator:
            pass

    task = asyncio.ensure_future(consume())
    await asyncio.wait_for(started.wait(), 5)
    assert no_downloads.active_download_urls == {TRACK}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert no_downloads.active_download_urls == set()
