"""
Module which contains the web client routes and functions.
"""

import asyncio
import dataclasses
import re
import uuid
from html import escape
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, cast

# from datastar_py.sse import DatastarEvent
from datastar_py.fastapi import ReadSignals
from datastar_py.fastapi import (
    ServerSentEventGenerator as SSE,  # DatastarResponse,; read_signals,
)
from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates

from spotdl._version import __version__
from spotdl.download.downloader import AUDIO_PROVIDERS, LYRICS_PROVIDERS
from spotdl.download.progress_handler import ClientSongDownload
from spotdl.types.song import Song
from spotdl.utils.config import get_spotdl_path
from spotdl.utils.ffmpeg import FFMPEG_FORMATS
from spotdl.utils.search import get_search_results, get_simple_songs
from spotdl.utils.storage_target import storage_target_link_for
from spotdl.utils.web import Client, app_state, validate_search_term
from spotdl.web.utils import Signals, datastar_response, handle_signals

__all__ = ["router"]

router = APIRouter()

# Strong references to background download tasks. asyncio only keeps weak
# references to tasks, so without this a task can be garbage collected mid-run.
_background_tasks: set = set()

templates = Jinja2Templates(directory=Path(__file__).parent / "components")
# The templates end in .j2, which Jinja's default autoescape doesn't cover
templates.env.autoescape = True

# Only plain open.spotify.com track, album, playlist and artist URLs are accepted.
# Anything else (spotify.link, other hosts, http://) is rejected before any lookup.
SPOTIFY_URL_REGEX = re.compile(
    r"^https://open\.spotify\.com/(intl-[a-z]{2}/)?(track|album|playlist|artist)/"
    r"[A-Za-z0-9]{22}(\?[^\s]*)?$"
)
INVALID_URL_MESSAGE = (
    "Not a supported Spotify URL. Use a track, album, playlist or artist link "
    "starting with https://open.spotify.com/"
)


# PATHS


@router.get("/")
async def home(request: Request):
    """
    Handle the home page request.
    """
    return templates.TemplateResponse(
        request=request,
        name="home.html.j2",
        context={"__version__": __version__},
    )


@router.get("/search")
async def search(q: Optional[str], request: Request):
    """
    Handle the search input.
    """
    return templates.TemplateResponse(
        request=request,
        name="search.html.j2",
        context={"__version__": __version__, "search_term": q},
    )


@router.get("/downloads")
async def downloads(request: Request):
    """
    Handle the downloads page request.
    """
    return templates.TemplateResponse(
        request=request,
        name="downloads.html.j2",
        context={
            "__version__": __version__,
        },
    )


def get_storage_target_links(entries: Any) -> Dict[str, str]:
    """
    Build "Open storage target" links for finished songs.

    Only songs that finished successfully (Done or Skipped, not Error) and
    have a recorded file path get a link. Songs whose album folder is
    outside the mapped local root are left out.

    ### Arguments
    - entries: The client's ClientSongDownload entries.

    ### Returns
    - Mapping of song URL to link.
    """

    config = getattr(app_state, "storage_target_config", None)
    if config is None:
        return {}

    links: Dict[str, str] = {}
    for entry in entries:
        if entry.progress != 100 or entry.message == "Error":
            continue
        link = storage_target_link_for(entry.path, config)
        if link is not None:
            links[entry.song.url] = link

    return links


# ACTIONS


@router.get("/client/load")
@datastar_response
async def handle_get_client_load(datastar_signals: ReadSignals):
    """
    Handle the loading of the client.
    """
    app_state.logger.info("Loading client...")
    signals = handle_signals(datastar_signals)
    if not signals.client_id:
        # Generate a new client ID if not provided
        app_state.logger.warning("No client ID provided, generating a new one.")
        signals.client_id = uuid.uuid4().hex
        client = Client(signals.client_id)
    else:
        found_client = Client.get_instance(signals.client_id)
        if found_client is None:
            # Create a new client if not found
            app_state.logger.warning(
                f"Client {signals.client_id} not found, creating new client..."
            )
            signals.client_id = uuid.uuid4().hex
            client = Client(signals.client_id)
        else:
            client = found_client
    await client.connect()

    # First send the client ID and then the home template.
    yield SSE.patch_elements("""<div id="status"></div>""")
    # Send the client ID to the client
    yield SSE.patch_signals(
        {
            "client_id": client.client_id,
        }
    )
    try:
        while True:
            yield SSE.patch_elements(f"""<div id="overall-completed-tasks">
                {len(client.downloader.progress_handler.progress_tracker.songs)}
                </div>""")
            await asyncio.sleep(1)
    finally:
        app_state.logger.info(f"[{signals.client_id}] Unloading client...")
        await client.disconnect()


@router.get("/client/search")
@datastar_response
async def handle_get_client_search(datastar_signals: ReadSignals):
    """
    Handle the search input.
    """
    app_state.logger.info("Loading search...")
    signals = handle_signals(datastar_signals)
    app_state.logger.info(f"[{signals.client_id}] Search term: {signals.search_term}")
    is_valid_url = validate_search_term(signals.search_term)

    if is_valid_url or looks_like_url(signals.search_term):
        # redirect client to downloads page
        app_state.logger.info(
            f"[{signals.client_id}] Valid URL detected, redirecting to downloads..."
        )
        signals.song_url = signals.search_term
        # Resolve the URL before redirecting, so the queue already lists every
        # song (or the error) when the downloads page opens.
        songs_to_download = await prepare_download(signals)

        # Download in the background. The redirect closes this SSE connection,
        # which would cancel a download that ran inside this generator.
        # Nothing to start if the URL was rejected, failed to resolve, or is
        # already being downloaded.
        if songs_to_download:
            start_background_download(signals, songs_to_download)

        yield SSE.redirect("/downloads")
        return

    songs = get_search_results(signals.search_term)
    yield SSE.patch_elements(
        templates.get_template("search-list.html.j2").render(
            songs=songs,
        )
    )


@router.get("/client/downloads")
@datastar_response
async def handle_get_client_downloads(datastar_signals: ReadSignals):
    """
    Handle the retrieval of client downloads.
    """
    app_state.logger.info("Loading downloads...")
    signals = handle_signals(datastar_signals)
    app_state.logger.info(f"[{signals.client_id}] Downloads requested.")
    client = Client.get_instance(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"[{signals.client_id}] Client not found, cannot load downloads."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return
    while True:
        client_song_downloads = (
            client.downloader.progress_handler.progress_tracker.songs
        )
        yield SSE.patch_elements(
            templates.get_template("download-list.html.j2").render(
                client_song_downloads=client_song_downloads.values(),
                download_errors=client.download_errors,
                resolving=bool(client.active_download_urls),
                storage_target_links=get_storage_target_links(
                    client_song_downloads.values()
                ),
            )
        )
        await asyncio.sleep(1)


@router.get("/client/settings")
@datastar_response
async def handle_get_client_settings(datastar_signals: ReadSignals):
    """
    Handle the retrieval of client settings.
    """
    signals = handle_signals(datastar_signals)
    client = Client.get_instance(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"Client {signals.client_id} not found, cannot update settings."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return
    app_state.logger.info(f"[{signals.client_id}] Sending client settings...")
    yield SSE.patch_signals(
        {
            "downloader_settings": cast(Any, client.downloader_settings),
        }
    )


@router.post("/client/settings")
@datastar_response
async def handle_post_client_settings(datastar_signals: ReadSignals):
    """
    Handle the update of client settings.
    """
    signals = handle_signals(datastar_signals)
    client = Client.get_instance(signals.client_id)
    error = None
    if client is not None and signals.downloader_settings is not None:
        app_state.logger.info(f"[{signals.client_id}] Updating settings...")
        try:
            client.update_settings(signals.downloader_settings)
        except ValueError as exception:
            error = str(exception)
            app_state.logger.warning(
                f"[{signals.client_id}] Invalid settings, not saved: {error}"
            )

    if client is not None and error is None:
        yield SSE.patch_elements("""
                <div id="settings-status">
                    <div id="settings-is-saved" class="alert alert-success shadow-lg">
                        <div>
                            <svg 
                            xmlns="http://www.w3.org/2000/svg" 
                            class="stroke-current flex-shrink-0 h-6 w-6" 
                            fill="none"
                            viewBox="0 0 24 24">
                                <path 
                                stroke-linecap="round" 
                                stroke-linejoin="round" 
                                stroke-width="2"
                                d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
                            </svg>
                            <span>Changes saved</span>
                        </div>
                    </div>
                </div>
            """)
        yield SSE.patch_signals(
            {
                "downloader_settings": cast(Any, client.downloader_settings),
            }
        )
    else:
        if client is None:
            app_state.logger.warning(
                f"[{signals.client_id}] Client not found, cannot update settings."
            )
            yield SSE.patch_elements(
                templates.get_template("status-disconnected.html.j2").render()
            )
        else:
            # Put the settings shown in the UI back to the saved ones
            yield SSE.patch_signals(
                {
                    "downloader_settings": cast(Any, client.downloader_settings),
                }
            )
        yield SSE.patch_elements("""
                <div id="settings-status">
                    <div id="settings-is-not-saved" class="alert alert-error shadow-lg">
                        <div>
                            <svg 
                            xmlns="http://www.w3.org/2000/svg" 
                            class="stroke-current 
                            flex-shrink-0 h-6 w-6" 
                            fill="none"
                            viewBox="0 0 24 24">
                                <path 
                                stroke-linecap="round" 
                                stroke-linejoin="round" 
                                stroke-width="2"
                d="M10 14l2-2m0 0l2-2m-2 2l-2-2m2 2l2 2m7-2a9 9 0 11-18 0 9 9 0 0118 0z" 
                            />
                            </svg>
                            <span>Error! Unable to save settings</span>
                        </div>
                    </div>
                </div>
            """)
    #  sleep for 3 seconds then clear the status message
    await asyncio.sleep(3)
    yield SSE.patch_elements("""
            <div id="settings-status">
            </div>
        """)


@router.post("/client/download/")
@datastar_response
async def handle_post_client_download(datastar_signals: ReadSignals):
    """
    Handle the download request from the client.
    """
    signals = handle_signals(datastar_signals)
    async for update in gen_download(signals):
        yield update


# HELPERS


async def gen_download(
    signals: Signals, songs: Optional[List[Song]] = None
) -> AsyncIterator[Any]:
    """
    Generate the download process for the client.

    ### Arguments
    - signals: The signals sent by the client.
    - songs: Songs already resolved from the URL, if any.
    """
    client = Client.get_instance(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"Client {signals.client_id} not found, cannot load downloads."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return

    url = signals.song_url
    app_state.logger.info(f"[{signals.client_id}] Download requested: {url}")
    safe_url = escape(url, quote=True)
    yield SSE.patch_elements(f"""
            <button id="download-{safe_url}" class="btn btn-primary btn-square loading">
                </button>
        """)

    try:
        if songs is None:
            songs = await prepare_download(signals)

        if songs is None:
            # Duplicate request for a URL that is still being downloaded
            return

        # prepare_download replaces signals.song_url with the normalized URL
        # (unchanged if the URL was rejected)
        url = signals.song_url

        if not songs:
            # prepare_download already recorded the error
            yield error_button(url)
            return

        failed = await download_songs(client, songs)
    finally:
        # Also runs when the SSE connection is cancelled. A duplicate request
        # (songs is None) must not clear the mark of the download in progress.
        # prepare_download replaces signals.song_url with the normalized URL.
        if songs is not None:
            client.active_download_urls.discard(signals.song_url)

    if failed:
        client.download_errors[url] = (
            f"{len(failed)} of {len(songs)} song(s) failed: " + ", ".join(failed)
        )
        yield error_button(url)
        return

    client.download_errors.pop(url, None)
    yield SSE.patch_elements(f"""
            <button id="download-{safe_url}" class="btn btn-primary btn-square">
                    <iconify-icon icon="clarity:check-line" style="font-size: 24px"></iconify-icon>
                </button>
        """)


def error_button(url: str) -> Any:
    """
    Build the SSE event that turns a search result's download button into an error icon.
    """
    return SSE.patch_elements(
        f'<button id="download-{escape(url, quote=True)}" class="btn btn-error btn-square">'
        '<iconify-icon icon="clarity:error-line" style="font-size: 24px">'
        "</iconify-icon></button>"
    )


def normalize_spotify_url(url: Any) -> Optional[str]:
    """
    Check that a URL is a plain open.spotify.com track, album, playlist or
    artist URL, and drop its query string.

    ### Arguments
    - url: The URL to check.

    ### Returns
    - The URL without its query string, or None if it isn't supported.
    """
    if not isinstance(url, str):
        return None

    url = url.strip()
    if SPOTIFY_URL_REGEX.match(url) is None:
        return None

    return url.split("?", 1)[0]


def looks_like_url(search_term: Any) -> bool:
    """
    Check if a search term was meant to be a link, so unsupported links
    are rejected with an error instead of being searched for as text.
    """
    if not isinstance(search_term, str):
        return False

    search_term = search_term.strip().lower()
    return (
        "://" in search_term
        or search_term.startswith("spotify:")
        or "spotify.link/" in search_term
    )


async def prepare_download(signals: Signals) -> Optional[List[Song]]:
    """
    Expand a track, playlist, album or artist URL into songs, the same way the
    CLI does, and add them to the client's queue so they show up right away.

    Errors are stored on the client so the downloads page can show them.

    ### Arguments
    - signals: The signals sent by the client.

    ### Returns
    - The songs to download, an empty list if the URL couldn't be resolved,
      or None if this URL is already being downloaded for this client.
    """
    client = Client.get_instance(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"Client {signals.client_id} not found, cannot prepare download."
        )
        return []

    url = normalize_spotify_url(signals.song_url)
    if url is None:
        app_state.logger.warning(
            f"[{signals.client_id}] Rejected unsupported URL: {signals.song_url}"
        )
        client.download_errors[str(signals.song_url)] = INVALID_URL_MESSAGE
        return []

    # Use the normalized URL from here on, so the same link with and
    # without ?si=... is treated as one URL
    signals.song_url = url

    if url in client.active_download_urls:
        app_state.logger.info(
            f"[{signals.client_id}] Download already in progress for {url}, skipping."
        )
        return None

    # Use the server's output setting, clients can't choose where files go
    if app_state.web_settings.get("web_use_output_dir", False):
        client.downloader.settings["output"] = app_state.downloader_settings["output"]
    else:
        client.downloader.settings["output"] = str(
            (get_spotdl_path() / f"web/sessions/{client.client_id}").absolute()
        )

    client.active_download_urls.add(url)
    resolved = False
    try:
        # get_simple_songs is blocking, so run it off the event loop
        songs = await asyncio.to_thread(
            get_simple_songs,
            [url],
            use_ytm_data=client.downloader_settings.get("ytm_data", False),
            playlist_numbering=client.downloader_settings.get(
                "playlist_numbering", False
            ),
            albums_to_ignore=client.downloader_settings.get("ignore_albums"),
            album_type=client.downloader_settings.get("album_type"),
            playlist_retain_track_cover=client.downloader_settings.get(
                "playlist_retain_track_cover", False
            ),
        )
        if not songs:
            raise ValueError(f"No songs found for: {url}")
        resolved = True
    except Exception as exception:  # pylint: disable=broad-except
        app_state.logger.error(f"Error downloading! {exception}")
        client.download_errors[url] = str(exception) or exception.__class__.__name__
        return []
    finally:
        # On success the URL stays marked until the download finishes.
        # On an error, or if this coroutine is cancelled (for example the
        # browser disconnects while the URL is resolving), clear the mark.
        if not resolved:
            client.active_download_urls.discard(url)

    client.download_errors.pop(url, None)
    tracker = client.downloader.progress_handler.progress_tracker
    for song in songs:
        tracker.add(song)
        if tracker.songs[song.url].progress == 0:
            tracker.songs[song.url].message = "Queued"

    app_state.logger.info(
        f"[{signals.client_id}] Queued {len(songs)} song(s) from: {url}"
    )
    return songs


def update_queued_song_metadata(
    entry: Optional[ClientSongDownload], downloaded: Optional[Song]
) -> None:
    """
    Fill in metadata that the queued song is missing from the song the
    downloader returned, which may have been reinitialized from Spotify.

    Only missing fields are filled, so metadata that was set on purpose when
    the song was expanded (for example by playlist numbering) is kept.

    ### Arguments
    - entry: The queued song's progress entry, if it is still tracked.
    - downloaded: The song returned by the downloader.
    """
    if entry is None or not isinstance(downloaded, Song) or downloaded is entry.song:
        return

    for field in dataclasses.fields(entry.song):
        if (
            getattr(entry.song, field.name, None) is None
            and getattr(downloaded, field.name, None) is not None
        ):
            setattr(entry.song, field.name, getattr(downloaded, field.name))


async def download_songs(client: Client, songs: List[Song]) -> List[str]:
    """
    Download songs concurrently. pool_download limits how many run at once
    with the downloader's semaphore (the "threads" setting).

    ### Arguments
    - client: The client to download for.
    - songs: The songs to download.

    ### Returns
    - The display names of the songs that failed.
    """
    tracker = client.downloader.progress_handler.progress_tracker

    async def download_one(song: Song):
        """Download one song and copy back any metadata the downloader filled in"""
        result = await client.downloader.pool_download(song)
        # Playlist songs are expanded without album details (the playlist
        # response leaves the album empty), so the downloader fills them in
        # on its own copy of the song. Copy them back to the queued song so
        # the queue can show the album art and album name.
        update_queued_song_metadata(tracker.songs.get(song.url), result[0])
        return result

    results = await asyncio.gather(
        *(download_one(song) for song in songs),
        return_exceptions=True,
    )

    tracker = client.downloader.progress_handler.progress_tracker
    failed = []
    for song, result in zip(songs, results):
        if isinstance(result, BaseException):
            app_state.logger.error(f"Error downloading {song.name}! {result}")
            failed.append(song.display_name)
        elif result[1] is None:
            app_state.logger.error(f"Failure downloading {song.name}")
            failed.append(song.display_name)
        else:
            # Skipped songs (file already exists) don't record their path
            # in the progress tracker, but the result has it
            entry = tracker.songs.get(song.url)
            if entry is not None and entry.path is None:
                entry.path = str(result[1])
            continue

        entry = tracker.songs.get(song.url)
        if entry is None:
            tracker.add(song)
            entry = tracker.songs[song.url]
        entry.message = "Error"

    return failed


def start_background_download(
    signals: Signals, songs: Optional[List[Song]] = None
) -> None:
    """
    Run a download in a background task that isn't tied to an SSE connection.

    ### Arguments
    - signals: The signals sent by the client.
    - songs: Songs already resolved from the URL, if any.
    """
    task = asyncio.create_task(run_download(signals, songs))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def run_download(signals: Signals, songs: Optional[List[Song]] = None) -> None:
    """
    Consume gen_download without sending its events anywhere.
    """
    try:
        async for _ in gen_download(signals, songs):
            pass
    except Exception as exception:  # pylint: disable=broad-except
        app_state.logger.error(f"Error downloading! {exception}")
        client = Client.get_instance(signals.client_id)
        if client is not None:
            client.download_errors[signals.song_url] = str(exception)
    finally:
        client = Client.get_instance(signals.client_id)
        if client is not None:
            client.active_download_urls.discard(signals.song_url)


# COMPONENTS


@router.get("/client/component/settings-content")
@datastar_response
async def handle_get_client_component_settings(datastar_signals: ReadSignals):
    """
    Handle the request for the client settings component.
    """
    signals = handle_signals(datastar_signals)
    client = Client.get_instance(signals.client_id)
    if client is None:
        app_state.logger.warning(
            f"Client {signals.client_id} not found, cannot update settings."
        )
        yield SSE.patch_elements(
            templates.get_template("status-disconnected.html.j2").render()
        )
        return
    app_state.logger.info(f"[{signals.client_id}] Loading settings view...")
    # clear state
    yield SSE.patch_elements("""<div id="component-settings-content"></div>""")
    # render the settings content
    yield SSE.patch_elements(
        templates.get_template("settings-content.html.j2").render(
            downloader_settings=client.downloader_settings,
            AUDIO_PROVIDERS=AUDIO_PROVIDERS,
            LYRICS_PROVIDERS=LYRICS_PROVIDERS,
            FORMATS=FFMPEG_FORMATS.keys(),
        )
    )
    # spotify_client = SpotifyClient()
    # print(f"{spotify_client = }")
    yield SSE.patch_signals(
        {
            "downloader_settings": cast(Any, client.downloader_settings),
            # "spotify_settings": {
            #     "client_id": spotify_client.credential_manager.client_id
            # },
        }
    )


@router.get("/client/component/search-input-rotating-placeholder")
@datastar_response
async def handle_client_component_search_input_rotating_placeholder():
    """
    Handle the search input rotating placeholder component.
    """
    app_state.logger.info("Loading rotating-placeholder...")
    placeholder_items = [
        "All Eyes On Me - Bo Burnham",
        "https://open.spotify.com/track/4vfN00PlILRXy5dcXHQE9M?si=e4d9e7c044dd4a8f",
        "Lil Wayne",
        "Drive - Miley Cyrus",
        "Sofia - TMG",
        "Lightning Crashes - Live",
    ]
    index = 0
    while True:
        t = templates.get_template("search-input-rotating-placeholder.html.j2").render(
            placeholder_item=placeholder_items[index]
        )
        yield SSE.patch_elements(t)
        await asyncio.sleep(5)
        index += 1
        if index >= len(placeholder_items):
            index = 0
