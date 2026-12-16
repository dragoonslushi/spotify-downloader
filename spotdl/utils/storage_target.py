"""
"Open storage target" links for the web UI.

Builds read-only deep links that open a finished song's album folder in
Synology DSM File Station. The DSM base URL and the local mount root to
NAS share path mapping are server-side settings (config file or
`spotdl web` flags). They can't be changed from the web UI, and the
server never contacts the DSM URL.
"""

import logging
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional
from urllib.parse import quote, urlsplit

__all__ = [
    "STORAGE_TARGET_KEYS",
    "build_storage_target_link",
    "storage_target_link_for",
    "validate_storage_target_settings",
    "validate_dsm_base_url",
]

logger = logging.getLogger(__name__)

STORAGE_TARGET_KEYS = (
    "web_storage_dsm_url",
    "web_storage_local_root",
    "web_storage_share_path",
)

FILE_STATION_APP = "SYNO.SDS.App.FileStation3.Instance"

# Host names and IP literals only: letters, digits, dot, hyphen, colon
# (IPv6) and brackets. Anything else (userinfo, encoded characters, ...)
# is rejected.
_HOST_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.:-[]"
)

# Control characters and backslashes have no business in a share path
_BAD_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")


def validate_dsm_base_url(value: Any) -> Optional[str]:
    """
    Check a DSM base URL and return it without a trailing slash.

    Only `http://host[:port]` or `https://host[:port]` are accepted.
    Userinfo, paths (other than a single trailing slash), query strings
    and fragments are rejected.

    ### Arguments
    - value: The configured value.

    ### Returns
    - The normalized base URL, or None if it isn't valid.
    """

    if not isinstance(value, str):
        return None

    url = value.strip()
    if not url or any(char.isspace() or ord(char) < 32 for char in url):
        return None

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None

    valid = (
        parts.scheme in ("http", "https")
        and parts.username is None
        and parts.password is None
        and "@" not in parts.netloc
        and parts.path in ("", "/")
        and not parts.query
        and not parts.fragment
        and "?" not in url
        and "#" not in url
        and bool(parts.hostname)
        and set(parts.netloc) <= _HOST_CHARS
        and (port is None or 0 < port < 65536)
    )
    if not valid:
        return None

    return f"{parts.scheme}://{parts.netloc}"


def _clean_share_path(value: Any) -> Optional[str]:
    """
    Check the NAS share path. It must be absolute, without "." or ".."
    segments, and without control characters or backslashes.
    """

    if not isinstance(value, str):
        return None

    path = value.strip()
    if not path.startswith("/") or _BAD_PATH_CHARS.search(path):
        return None

    segments = [segment for segment in path.split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        return None

    return "/" + "/".join(segments)


def validate_storage_target_settings(
    settings: Mapping[str, Any],
) -> Optional[tuple]:
    """
    Validate the Storage target link settings.

    ### Arguments
    - settings: The web settings.

    ### Returns
    - (dsm base url, resolved local root, share path) if all three are set
      and valid, otherwise None (the link is hidden).
    """

    dsm_url = settings.get("web_storage_dsm_url")
    local_root = settings.get("web_storage_local_root")
    share_path = settings.get("web_storage_share_path")

    if dsm_url is None and local_root is None and share_path is None:
        return None

    base_url = validate_dsm_base_url(dsm_url)
    share = _clean_share_path(share_path)

    root: Optional[Path] = None
    if isinstance(local_root, str) and local_root.strip():
        candidate = Path(local_root.strip()).expanduser()
        if candidate.is_absolute():
            # Resolve symlinks so the containment check below compares real paths
            root = candidate.resolve()

    if base_url is None or share is None or root is None:
        logger.warning(
            "Storage target link disabled: web_storage_dsm_url, "
            "web_storage_local_root and web_storage_share_path must all "
            "be set and valid (dsm url ok: %s, local root ok: %s, share path ok: %s)",
            base_url is not None,
            root is not None,
            share is not None,
        )
        return None

    return base_url, root, share


def build_storage_target_link(base_url: str, share_folder: str) -> str:
    """
    Build a DSM File Station deep link that opens a folder.

    The path is percent-encoded, then the whole `openfile=...` value is
    percent-encoded again, which is the format DSM itself puts in the
    address bar. A trailing slash tells File Station to open the folder.

    ### Arguments
    - base_url: Validated DSM base URL without trailing slash.
    - share_folder: Absolute folder path on the NAS share.

    ### Returns
    - The link.
    """

    folder = share_folder if share_folder.endswith("/") else share_folder + "/"
    launch_param = quote("openfile=" + quote(folder, safe=""), safe="")
    return f"{base_url}/?launchApp={FILE_STATION_APP}" f"&launchParam={launch_param}"


def storage_target_link_for(
    file_path: Optional[str], config: Optional[tuple]
) -> Optional[str]:
    """
    Get the Storage target link for the album folder of a downloaded file.

    The album folder is the parent directory of the actual file, with
    symlinks resolved. If it isn't inside the mapped local root, or the
    feature isn't configured, no link is returned.

    ### Arguments
    - file_path: Path of the finished file, as recorded by the downloader.
    - config: Result of validate_storage_target_settings.

    ### Returns
    - The link, or None if it should be hidden.
    """

    if config is None or not file_path:
        return None

    base_url, root, share = config

    try:
        folder = Path(file_path).resolve().parent
        relative = folder.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None

    parts = relative.parts
    if any(part in ("..", ".") for part in parts):
        return None

    share_folder = str(PurePosixPath(share, *parts))

    # Belt and braces: the result must stay inside the share path
    if share != "/" and not (
        share_folder == share or share_folder.startswith(share + "/")
    ):
        return None

    if os.sep != "/" and os.sep in share_folder:
        return None

    return build_storage_target_link(base_url, share_folder)
