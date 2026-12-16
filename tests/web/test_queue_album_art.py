"""
Tests for album art and album names in the web UI queue.

Playlist songs are expanded without album details, because the playlist
response leaves each track's album empty. The queue used to render those
missing values as the text "None": a broken image (src="None") in the Queue
strip and "None" on the subtitle line under each song title.
"""

# pylint: disable=redefined-outer-name

import asyncio
import dataclasses
from pathlib import Path

import pytest

from spotdl.download.progress_handler import ClientSongDownload
from spotdl.web import routes
from tests.web import test_playlist_downloads as playlist_tests

client = playlist_tests.client
fake_app_state = playlist_tests.fake_app_state
fake_downloader = playlist_tests.fake_downloader
PLAYLIST = playlist_tests.PLAYLIST
ALBUM = playlist_tests.ALBUM
TRACK = playlist_tests.TRACK
finish_background_tasks = playlist_tests.finish_background_tasks
make_song = playlist_tests.make_song
queued = playlist_tests.queued
read_events = playlist_tests.read_events

COVER = "https://i.scdn.co/image/ab67616d0000b2730000000000000000000000{:02d}"


def playlist_song(index: int):
    """A song as expanded from a playlist: name and artist, but no album details"""

    song = make_song(index)
    song.album_name = None  # type: ignore
    song.album_id = None
    song.cover_url = None
    return song


def album_song(index: int):
    """A song as expanded from an album: album details included"""

    song = make_song(index)
    song.album_name = "Album Name"
    song.cover_url = COVER.format(index)
    return song


def with_album_details(song, index: int):
    """What the downloader returns after reinitializing a song from Spotify"""

    full = dataclasses.replace(song)
    full.album_name = f"Real Album {index}"
    full.album_id = f"album{index}"
    full.cover_url = COVER.format(index)
    return full


async def downloads_page():
    return await read_events(
        routes.handle_get_client_downloads, {"client_id": "test-client"}, limit=1
    )


def add_entry(client, song, progress=0, message="Queued"):
    queued(client)[song.url] = ClientSongDownload(
        song=song, progress=progress, message=message
    )


async def run_download(client, monkeypatch, url, songs, download):
    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **kwargs: songs)
    client.downloader.pool_download = download
    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": url},
    )
    await finish_background_tasks()


# --- template guards ---------------------------------------------------------


async def test_missing_cover_renders_placeholder_not_broken_image(client):
    add_entry(client, playlist_song(0))

    page = await downloads_page()
    assert 'src="None"' not in page
    assert "<img" not in page
    assert "carousel-item" in page


async def test_missing_album_name_renders_blank_not_none(client):
    add_entry(client, playlist_song(0))

    page = await downloads_page()
    html = "\n".join(line.removeprefix("data: elements") for line in page.splitlines())
    subtitles = [block.split("</p>")[0].strip() for block in html.split("<p>")[1:]]
    assert subtitles == [""]
    assert "None" not in page


async def test_present_cover_and_album_name_still_render(client):
    add_entry(client, album_song(1))

    page = await downloads_page()
    assert f'<img src="{COVER.format(1)}"' in page
    assert "Album Name" in page


async def test_cover_url_is_escaped(client):
    song = album_song(1)
    song.cover_url = 'https://example.com/a.png" onerror="alert(1)'
    add_entry(client, song)

    page = await downloads_page()
    assert 'onerror="alert(1)"' not in page
    assert "&#34; onerror=&#34;alert(1)" in page


# --- metadata flows back to the queue ----------------------------------------


@pytest.mark.parametrize("url", [PLAYLIST])
async def test_playlist_songs_get_album_art_and_name_after_download(
    client, monkeypatch, url
):
    songs = [playlist_song(i) for i in range(3)]

    async def download(song):
        index = int(song.name.split()[-1])
        return with_album_details(song, index), Path("/tmp/song.mp3")

    await run_download(client, monkeypatch, url, songs, download)

    for i, song in enumerate(songs):
        entry = queued(client)[song.url]
        assert entry.song.cover_url == COVER.format(i)
        assert entry.song.album_name == f"Real Album {i}"

    page = await downloads_page()
    for i in range(3):
        assert f'<img src="{COVER.format(i)}"' in page
        assert f"Real Album {i}" in page
    assert "None" not in page
    assert 'src="None"' not in page


async def test_album_songs_keep_their_album_art_and_name(client, monkeypatch):
    songs = [album_song(i) for i in range(3)]

    async def download(song):
        return song, Path("/tmp/song.mp3")

    await run_download(client, monkeypatch, ALBUM, songs, download)

    page = await downloads_page()
    for i in range(3):
        assert f'<img src="{COVER.format(i)}"' in page
    assert page.count("Album Name") == 3
    assert "None" not in page


async def test_single_track_keeps_its_album_art_and_name(client, monkeypatch):
    song = album_song(0)

    async def download(s):
        return s, Path("/tmp/song.mp3")

    await run_download(client, monkeypatch, TRACK, [song], download)

    page = await downloads_page()
    assert f'<img src="{COVER.format(0)}"' in page
    assert "Album Name" in page
    assert "None" not in page


async def test_existing_album_name_is_not_overwritten(client, monkeypatch):
    """Playlist numbering sets the album name to the list name on purpose"""

    song = playlist_song(0)
    song.album_name = "My Playlist"

    async def download(s):
        return with_album_details(s, 0), Path("/tmp/song.mp3")

    await run_download(client, monkeypatch, PLAYLIST, [song], download)

    entry = queued(client)[song.url]
    assert entry.song.album_name == "My Playlist"
    assert entry.song.cover_url == COVER.format(0)


async def test_failed_download_still_gets_album_details(client, monkeypatch):
    songs = [playlist_song(0)]

    async def download(song):
        return with_album_details(song, 0), None

    await run_download(client, monkeypatch, PLAYLIST, songs, download)

    entry = queued(client)[songs[0].url]
    assert entry.message == "Error"
    assert entry.song.cover_url == COVER.format(0)
    assert entry.song.album_name == "Real Album 0"


async def test_download_exception_leaves_placeholder(client, monkeypatch):
    songs = [playlist_song(0)]

    async def download(song):
        raise RuntimeError("boom")

    await run_download(client, monkeypatch, PLAYLIST, songs, download)

    entry = queued(client)[songs[0].url]
    assert entry.message == "Error"
    page = await downloads_page()
    assert 'src="None"' not in page
    assert "None" not in page


async def test_art_appears_as_each_song_finishes(client, monkeypatch):
    """A finished song gets its art while other songs are still downloading"""

    songs = [playlist_song(0), playlist_song(1)]
    release = asyncio.Event()

    async def download(song):
        if song.name == "Song 1":
            await release.wait()
        return with_album_details(song, int(song.name.split()[-1])), Path("/tmp/s.mp3")

    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **kwargs: songs)
    client.downloader.pool_download = download
    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": PLAYLIST},
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert queued(client)[songs[0].url].song.cover_url == COVER.format(0)
    assert queued(client)[songs[1].url].song.cover_url is None

    release.set()
    await finish_background_tasks()
    assert queued(client)[songs[1].url].song.cover_url == COVER.format(1)
