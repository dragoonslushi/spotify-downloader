"""
Tests for the "Open storage target" File Station link in the web UI.
"""

# pylint: disable=redefined-outer-name

import json
import os
from argparse import Namespace
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from spotdl.download.progress_handler import ClientSongDownload
from spotdl.utils import config as config_utils
from spotdl.utils.storage_target import (
    build_storage_target_link,
    storage_target_link_for,
    validate_dsm_base_url,
    validate_storage_target_settings,
)
from spotdl.utils.web import WEB_EDITABLE_SETTINGS, app_state
from spotdl.web import routes
from tests.web import test_playlist_downloads as playlist_tests

client = playlist_tests.client
fake_app_state = playlist_tests.fake_app_state
fake_downloader = playlist_tests.fake_downloader
TRACK = playlist_tests.TRACK
finish_background_tasks = playlist_tests.finish_background_tasks
make_song = playlist_tests.make_song
queued = playlist_tests.queued
read_events = playlist_tests.read_events

DSM = "https://nas.example:5001"
PREFIX = f"{DSM}/?launchApp=SYNO.SDS.App.FileStation3.Instance&launchParam="


@pytest.fixture()
def roots(tmp_path):
    """A fake NAS mount with an output folder"""

    root = tmp_path / "Storage"
    album = root / "Artist" / "Album"
    album.mkdir(parents=True)
    song = album / "Song.mp3"
    song.write_bytes(b"x")
    return root, album, song


def configure(monkeypatch, root, dsm=DSM, share="/Music"):
    """Enable the link with a validated config"""

    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": dsm,
            "web_storage_local_root": str(root),
            "web_storage_share_path": share,
        }
    )
    monkeypatch.setattr(app_state, "storage_target_config", config, raising=False)
    return config


def decode_link(link):
    """Return the share folder that a link opens (undo the double encoding)"""

    query = parse_qs(urlsplit(link).query)
    launch_param = query["launchParam"][0]
    assert launch_param.startswith("openfile=")
    return unquote(launch_param[len("openfile=") :])


def add_entry(client, index, path, progress=100, message="Done"):
    """Put a song in the client's queue"""

    song = make_song(index)
    songs = queued(client)
    songs[song.url] = ClientSongDownload(
        song=song, progress=progress, message=message, path=str(path) if path else None
    )
    return song


async def downloads_page():
    return await read_events(
        routes.handle_get_client_downloads, {"client_id": "test-client"}, limit=1
    )


# --- DSM base URL validation -------------------------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://nas.example:5001", "https://nas.example:5001"),
        ("https://nas.example:5001/", "https://nas.example:5001"),
        ("http://nas.example", "http://nas.example"),
        ("  http://192.0.2.10:5000  ", "http://192.0.2.10:5000"),
        ("https://[2001:db8::1]:5001", "https://[2001:db8::1]:5001"),
    ],
)
def test_dsm_url_accepts_plain_http_urls(url, expected):
    assert validate_dsm_base_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "javascript://nas.example/%0aalert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "ftp://nas.example",
        "//nas.example:5001",
        "nas.example:5001",
        "https://user:pass@nas.example:5001",
        "https://user@nas.example",
        "https://nas.example:5001/dsm",
        "https://nas.example:5001/../x",
        "https://nas.example:5001/?launchApp=x",
        "https://nas.example:5001/#frag",
        "https://nas.example:5001?",
        "https://nas.example:5001#",
        "https://nas example",
        "https://nas.example/\\@evil.example",
        "https://nas.example%2f.evil.example",
        'https://nas.example"onclick="alert(1)',
        "https://nas.example:99999",
        "https://",
        "",
        None,
        5,
    ],
)
def test_dsm_url_rejects_unsafe_urls(url):
    assert validate_dsm_base_url(url) is None


# --- settings ---------------------------------------------------------------


def test_settings_unset_disables_link(roots):
    root, _, _ = roots
    assert validate_storage_target_settings({}) is None
    assert (
        validate_storage_target_settings(
            {
                "web_storage_dsm_url": None,
                "web_storage_local_root": None,
                "web_storage_share_path": None,
            }
        )
        is None
    )
    # Partially configured: disabled
    assert validate_storage_target_settings({"web_storage_dsm_url": DSM}) is None
    assert (
        validate_storage_target_settings(
            {
                "web_storage_dsm_url": DSM,
                "web_storage_local_root": str(root),
            }
        )
        is None
    )


@pytest.mark.parametrize(
    "key, value",
    [
        ("web_storage_dsm_url", "javascript:alert(1)"),
        ("web_storage_local_root", "relative/path"),
        ("web_storage_local_root", 3),
        ("web_storage_share_path", "Music"),
        ("web_storage_share_path", "/Music/../etc"),
        ("web_storage_share_path", "/Mu\\sic"),
        ("web_storage_share_path", "/Mu\nSic"),
    ],
)
def test_settings_invalid_value_disables_link(roots, key, value):
    root, _, _ = roots
    settings = {
        "web_storage_dsm_url": DSM,
        "web_storage_local_root": str(root),
        "web_storage_share_path": "/Music",
    }
    settings[key] = value
    assert validate_storage_target_settings(settings) is None


def test_settings_are_not_editable_from_web_ui():
    for key in (
        "web_storage_dsm_url",
        "web_storage_local_root",
        "web_storage_share_path",
    ):
        assert key not in WEB_EDITABLE_SETTINGS


def test_config_file_and_cli_flags(monkeypatch, tmp_path, roots):
    """The new keys load from config.json and from CLI flags"""

    root, _, _ = roots
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "load_config": True,
                "web_storage_dsm_url": DSM,
                "web_storage_local_root": str(root),
                "web_storage_share_path": "/Music",
            }
        )
    )
    monkeypatch.setattr(config_utils, "get_config_file", lambda: config_file)

    _, _, web = config_utils.create_settings(Namespace(config=False))
    assert web["web_storage_dsm_url"] == DSM
    assert web["web_storage_share_path"] == "/Music"

    _, _, web = config_utils.create_settings(
        Namespace(config=False, web_storage_dsm_url="http://other.example")
    )
    assert web["web_storage_dsm_url"] == "http://other.example"

    _, _, web = config_utils.create_settings(Namespace(config=False))
    config_file.write_text(json.dumps({"load_config": True}))
    _, _, web = config_utils.create_settings(Namespace(config=False))
    assert web["web_storage_dsm_url"] is None


# --- link building and mapping ----------------------------------------------


def test_link_format_double_encodes_path():
    link = build_storage_target_link(DSM, "/Music/A B/C")
    assert link == PREFIX + "openfile%3D%252FMusic%252FA%2520B%252FC%252F"
    assert decode_link(link) == "/Music/A B/C/"


def test_link_for_finished_file(roots):
    root, _, song = roots
    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": DSM,
            "web_storage_local_root": str(root),
            "web_storage_share_path": "/Music",
        }
    )
    link = storage_target_link_for(str(song), config)
    assert decode_link(link) == "/Music/Artist/Album/"


def test_link_uses_share_path_mapping(roots):
    root, _, song = roots
    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": DSM,
            "web_storage_local_root": str(root),
            "web_storage_share_path": "/Music/",
        }
    )
    assert decode_link(storage_target_link_for(str(song), config)) == (
        "/Music/Artist/Album/"
    )


def test_file_directly_in_root(roots):
    root, _, _ = roots
    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": DSM,
            "web_storage_local_root": str(root),
            "web_storage_share_path": "/Music",
        }
    )
    assert decode_link(storage_target_link_for(str(root / "x.mp3"), config)) == (
        "/Music/"
    )


def test_hidden_when_unconfigured_or_no_path(roots):
    _, _, song = roots
    assert storage_target_link_for(str(song), None) is None
    root, _, _ = roots
    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": DSM,
            "web_storage_local_root": str(root),
            "web_storage_share_path": "/Music",
        }
    )
    assert storage_target_link_for(None, config) is None
    assert storage_target_link_for("", config) is None


def test_hidden_outside_root(roots, tmp_path):
    root, _, _ = roots
    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": DSM,
            "web_storage_local_root": str(root),
            "web_storage_share_path": "/Music",
        }
    )
    outside = tmp_path / "StorageOther" / "Album"
    outside.mkdir(parents=True)
    assert storage_target_link_for(str(outside / "s.mp3"), config) is None
    assert storage_target_link_for(str(tmp_path / "s.mp3"), config) is None
    # ".." in the path is resolved before the check
    sneaky = root / "Artist" / ".." / ".." / "outside" / "s.mp3"
    assert storage_target_link_for(str(sneaky), config) is None


def test_symlinks(roots, tmp_path):
    root, album, _ = roots
    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": DSM,
            "web_storage_local_root": str(root),
            "web_storage_share_path": "/Music",
        }
    )
    outside = tmp_path / "secret" / "Album"
    outside.mkdir(parents=True)
    (outside / "s.mp3").write_bytes(b"x")

    # A symlink inside the root that points outside: hidden
    escape = root / "escape"
    escape.symlink_to(outside, target_is_directory=True)
    assert storage_target_link_for(str(escape / "s.mp3"), config) is None

    # A symlinked file inside the root pointing outside: hidden
    link_file = album / "linked.mp3"
    link_file.symlink_to(outside / "s.mp3")
    assert storage_target_link_for(str(link_file), config) is None

    # A symlink inside the root pointing inside the root: mapped to the real folder
    inside = root / "inside"
    inside.symlink_to(album, target_is_directory=True)
    assert decode_link(storage_target_link_for(str(inside / "Song.mp3"), config)) == (
        "/Music/Artist/Album/"
    )


@pytest.mark.parametrize(
    "name, encoded",
    [
        ("A B", "A%2520B"),
        ("Beyoncé 日本", "Beyonc%25C3%25A9%2520%25E6%2597%25A5%25E6%259C%25AC"),
        ("A&B", "A%2526B"),
        ("A#B", "A%2523B"),
        ("100%", "100%2525"),
        ("A?B", "A%253FB"),
        ('A"B', "A%2522B"),
        ("A'B", "A%2527B"),
        (
            "<script>alert(1)<_script>",
            "%253Cscript%253Ealert%25281%2529%253C_script%253E",
        ),
        ("..", None),
        ("..dots..", "..dots.."),
        ("a+b=c", "a%252Bb%253Dc"),
    ],
)
def test_special_characters_in_names(roots, name, encoded):
    root, _, _ = roots
    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": DSM,
            "web_storage_local_root": str(root),
            "web_storage_share_path": "/Music",
        }
    )
    folder = root / name
    if name == "..":
        # Can't be a folder name; the parent resolves to the root
        link = storage_target_link_for(str(root / "Artist" / ".." / "s.mp3"), config)
        assert decode_link(link) == "/Music/"
        return

    folder.mkdir()
    song = folder / "s.mp3"
    song.write_bytes(b"x")
    link = storage_target_link_for(str(song), config)
    assert link is not None
    param = link[len(PREFIX) :]
    assert encoded in param
    # Nothing raw that could break out of the query string or HTML
    for char in '&?#<>"\\' + "'":
        assert char not in param
    assert decode_link(link) == f"/Music/{name}/"
    # The decoded share path stays inside the share
    assert decode_link(link).startswith("/Music/")


def test_dotdot_folder_name_cannot_escape(roots):
    """A folder literally named '..' can't exist; '..x' stays inside"""

    root, _, _ = roots
    config = validate_storage_target_settings(
        {
            "web_storage_dsm_url": DSM,
            "web_storage_local_root": str(root),
            "web_storage_share_path": "/Music",
        }
    )
    folder = root / "..x" / "Album"
    folder.mkdir(parents=True)
    link = storage_target_link_for(str(folder / "s.mp3"), config)
    assert decode_link(link) == "/Music/..x/Album/"


# --- downloads page ----------------------------------------------------------


async def test_link_shown_for_finished_song(client, monkeypatch, roots):
    root, _, song_path = roots
    configure(monkeypatch, root)
    add_entry(client, 0, song_path)

    page = await downloads_page()
    assert "Open storage target" in page
    assert 'target="_blank"' in page
    assert 'rel="noopener noreferrer"' in page
    assert "launchParam=openfile%3D%252FMusic%252FArtist%252FAlbum%252F" in page
    # "&" between query parameters is escaped in HTML
    assert "Instance&amp;launchParam=" in page


async def test_link_shown_for_skipped_song(client, monkeypatch, roots):
    root, _, song_path = roots
    configure(monkeypatch, root)
    add_entry(client, 0, song_path, message="Skipped")
    assert "Open storage target" in await downloads_page()


async def test_link_hidden_when_unconfigured(client, monkeypatch, roots):
    _, _, song_path = roots
    monkeypatch.setattr(app_state, "storage_target_config", None, raising=False)
    add_entry(client, 0, song_path)
    assert "Open storage target" not in await downloads_page()


async def test_link_hidden_outside_root(client, monkeypatch, roots, tmp_path):
    root, _, _ = roots
    configure(monkeypatch, root)
    add_entry(client, 0, tmp_path / "elsewhere" / "s.mp3")
    assert "Open storage target" not in await downloads_page()


@pytest.mark.parametrize(
    "progress, message",
    [(0, "Queued"), (50, "Downloading"), (0, "Error"), (100, "Error")],
)
async def test_link_hidden_for_unfinished_or_errored(
    client, monkeypatch, roots, progress, message
):
    root, _, song_path = roots
    configure(monkeypatch, root)
    add_entry(client, 0, song_path, progress=progress, message=message)
    assert "Open storage target" not in await downloads_page()


async def test_link_hidden_without_recorded_path(client, monkeypatch, roots):
    root, _, _ = roots
    configure(monkeypatch, root)
    add_entry(client, 0, None)
    assert "Open storage target" not in await downloads_page()


async def test_hostile_folder_names_render_safely(client, monkeypatch, roots):
    root, _, _ = roots
    configure(monkeypatch, root)
    folder = root / '"><script>alert(1)</script>&x=1'
    folder.mkdir(parents=True)
    song_path = folder / "s.mp3"
    song_path.write_bytes(b"x")
    add_entry(client, 0, song_path)

    page = await downloads_page()
    assert "Open storage target" in page
    assert "<script>alert(1)" not in page
    assert '"><script>' not in page
    assert "%253Cscript%253E" in page


async def test_skipped_download_records_path(client, monkeypatch, roots):
    """A song skipped because the file exists still gets a link"""

    root, _, song_path = roots
    configure(monkeypatch, root)
    song = make_song(0)
    monkeypatch.setattr(routes, "get_simple_songs", lambda query, **kwargs: [song])

    async def skip_download(s):
        entry = queued(client)[s.url]
        entry.progress = 100
        entry.message = "Skipped"
        return s, song_path

    client.downloader.pool_download = skip_download

    await read_events(
        routes.handle_get_client_search,
        {"client_id": "test-client", "search_term": TRACK},
    )
    await finish_background_tasks()

    assert queued(client)[song.url].path == str(song_path)
    assert "Open storage target" in await downloads_page()


def test_no_safe_filter_in_template():
    text = (
        Path(routes.__file__).parent / "components" / "download-list.html.j2"
    ).read_text()
    assert "|safe" not in text and "| safe" not in text
    assert os.sep == "/"
