#!/usr/bin/env python3

import argparse
import errno
import hashlib
import io
import json
import logging
import math
import mimetypes
import os
import posixpath
import re
import shutil
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import mutagen
import requests
from bs4 import BeautifulSoup
from markdownify import markdownify
from mutagen.id3 import (
    APIC,
    COMM,
    ID3,
    ID3NoHeaderError,
    TALB,
    TCON,
    TDRC,
    TIT2,
    TPE1,
    TXXX,
    WOAS,
)
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm, MP4Tags
from PIL import Image
import resvg_py


BASE_URL = "https://shibbydex.com"

AUDIO_MIME_TYPES = {
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "audio/webm": ".webm",
}

ARTWORK_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".svg",
}

SCRIPT_EXTENSIONS = {
    ".json",
    ".txt",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/140.0 Safari/537.36"
    )
}

SESSION_COOKIE_NAME = "__Secure-shibbydex_session"

UUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

CHUNK_SIZE = 256 * 1024

# progress(fraction 0..1, stage label)
ProgressCallback = Callable[[float, str], None]


log = logging.getLogger("shibbydex")


class DownloadCancelled(Exception):
    """Raised when a download is aborted through its cancel event."""


class DownloadIncomplete(RuntimeError):
    """Raised when some of a page's files (media, funscripts) failed."""

    def __init__(self, failures: list[str]):
        self.failures = failures
        super().__init__("Could not download: " + "; ".join(failures))


def file_exists_error(path: Path) -> FileExistsError:
    return FileExistsError(errno.EEXIST, "File exists", str(path))


def backup_name(path: Path) -> Path:
    """The first free <name>.bak, <name>.bak1, <name>.bak2, ... next to path."""
    candidate = path.with_name(f"{path.name}.bak")
    number = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak{number}")
        number += 1
    return candidate


def replace_file(source: Path, destination: Path, *, backup: bool) -> Path | None:
    """
    Move a finished update (source) over destination.

    With backup, an existing destination is first moved to backup_name()
    and that path is returned; otherwise it is overwritten.
    """
    moved = None

    if backup and destination.exists():
        moved = backup_name(destination)
        destination.rename(moved)
        log.info("  ⟲ %s → %s", destination.name, moved.name)

    try:
        source.replace(destination)
    except BaseException:
        if moved and not destination.exists():
            moved.rename(destination)
        raise

    return moved


def describe_error(exc: Exception) -> str:
    """Short, user-facing description of why a file failed."""
    if isinstance(exc, DownloadIncomplete):
        return str(exc)

    if isinstance(exc, FileExistsError) and exc.filename:
        return f"{Path(exc.filename).name} already exists"

    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code} {exc.response.reason}"

    return f"{type(exc).__name__}: {exc}"


# ------------------------------------------------------------
# Rate limiting
# ------------------------------------------------------------

# /play/<id> and /haptic/<id>/<type> (the redirects to the asset CDN) are
# throttled by the site (Laravel throttle:60,1): 60 requests per minute,
# counted together, in a fixed window that starts with the first request.
# Over the limit they answer 429 with Retry-After and X-RateLimit-Reset.
# File pages, playlists, series and the CDN itself are not throttled. A file
# takes 4 throttled requests (audio + 3 haptics), so ~15 files per minute.
RATE_LIMITED_PATHS = ("/play/", "/haptic/")

# A margin below 60 for a browser using the same account and clock skew.
RATE_LIMIT_REQUESTS = 55
RATE_LIMIT_WINDOW = 60.0

# 429 handling: retries per request, and the wait when the server gives none.
MAX_RETRIES = 5
DEFAULT_RETRY_AFTER = 60.0
MAX_RETRY_AFTER = 300.0

# Called with the seconds left while a request waits for the rate limit,
# then with 0 when the wait is over. Set by process_url for its progress.
wait_listener: ContextVar[Callable[[float], None] | None] = ContextVar(
    "wait_listener",
    default=None,
)


class RateLimiter:
    """
    Sliding-window limiter shared by every session and thread.

    It allows at most `requests` request starts in any `window` seconds,
    which also keeps the server's fixed window under the limit.
    """

    def __init__(self, requests: int, window: float):
        self.requests = requests
        self.window = window
        self.lock = threading.Lock()
        # Start times (time.monotonic) of the recent and reserved requests.
        self.starts: deque[float] = deque()
        self.blocked_until = 0.0

    def reserve(self) -> float:
        """Reserve a request slot and return the seconds until it starts."""
        with self.lock:
            now = time.monotonic()

            while self.starts and self.starts[0] <= now - self.window:
                self.starts.popleft()

            start = max(now, self.blocked_until)

            if len(self.starts) >= self.requests:
                start = max(start, self.starts[-self.requests] + self.window)

            self.starts.append(start)
            return start - now

    def block(self, seconds: float) -> None:
        """Hold every request back for seconds (after a 429)."""
        with self.lock:
            self.blocked_until = max(
                self.blocked_until,
                time.monotonic() + seconds,
            )


RATE_LIMITER = RateLimiter(RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW)


def is_rate_limited(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.hostname == urlparse(BASE_URL).hostname and parsed.path.startswith(
        RATE_LIMITED_PATHS
    )


def wait(seconds: float, cancel: threading.Event | None = None) -> None:
    """Sleep, reporting the countdown to wait_listener; cancel aborts it."""
    listener = wait_listener.get()
    deadline = time.monotonic() + seconds

    try:
        while (left := deadline - time.monotonic()) > 0:
            if listener:
                listener(left)

            step = min(left, 1.0)
            if cancel:
                if cancel.wait(step):
                    raise DownloadCancelled()
            else:
                time.sleep(step)
    finally:
        if listener:
            listener(0)


def retry_after(response: requests.Response) -> float:
    """Seconds to wait after a 429, from Retry-After or X-RateLimit-Reset."""
    seconds = None
    value = response.headers.get("Retry-After", "").strip()

    if value.isdigit():
        seconds = float(value)
    elif value:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError):
            pass

    reset = response.headers.get("X-RateLimit-Reset", "").strip()
    if seconds is None and reset.isdigit():
        seconds = float(reset) - time.time()

    if seconds is None:
        seconds = DEFAULT_RETRY_AFTER

    # One extra second so the server's window has surely rolled over.
    return min(max(seconds, 0) + 1, MAX_RETRY_AFTER)


def fetch(
    session: requests.Session,
    url: str,
    *,
    method: str = "GET",
    cancel: threading.Event | None = None,
    **kwargs,
) -> requests.Response:
    """
    session.request() that respects the site's rate limit (HEAD requests
    count against it as well).

    Throttled URLs (RATE_LIMITED_PATHS) wait for a slot of RATE_LIMITER
    first. A 429 is retried up to MAX_RETRIES times after the wait the
    server asks for, and holds back all other throttled requests too. The
    last response is returned as is (no raise_for_status). Setting cancel
    during a wait raises DownloadCancelled.
    """
    limited = is_rate_limited(url)

    for attempt in range(1, MAX_RETRIES + 2):
        if limited:
            delay = RATE_LIMITER.reserve()
            if delay > 0:
                log.info("  … rate limit: waiting %.0f s", delay)
                wait(delay, cancel)

        response = session.request(method, url, **kwargs)

        if response.status_code != 429 or attempt > MAX_RETRIES:
            return response

        delay = retry_after(response)
        response.close()

        log.warning(
            "  ! HTTP 429 Too Many Requests, retrying in %.0f s (%d/%d)",
            delay,
            attempt,
            MAX_RETRIES,
        )

        if limited:
            RATE_LIMITER.block(delay)
        else:
            wait(delay, cancel)

    raise AssertionError("unreachable")


def make_session(session_cookie: str | None = None) -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)

    if session_cookie:
        session.cookies.set(
            SESSION_COOKIE_NAME,
            session_cookie,
            domain=urlparse(BASE_URL).hostname,
            path="/",
            secure=True,
        )

    return session


def probe_session(session: requests.Session) -> bool | None:
    """
    Check whether the session is logged in.

    /settings answers 200 for a logged-in session and redirects to /login
    otherwise. Returns None when the site can't be reached.
    """
    try:
        response = session.get(
            f"{BASE_URL}/settings",
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException as e:
        log.warning("Session probe failed: %s", describe_error(e))
        return None

    log.info(
        "Session probe: /settings -> %s %s",
        response.status_code,
        response.headers.get("Location", ""),
    )

    if response.status_code == 200:
        return True

    if response.is_redirect or response.status_code in {401, 403, 419}:
        return False

    return None


def safe_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name.rstrip(". ") or "unknown"


def camel_case_filename(name: str) -> str:
    """Return an ASCII CamelCase filename stem derived from a title."""
    words = re.findall(r"[A-Za-z0-9]+", name.replace("'", ""))
    filename = "".join(word[:1].upper() + word[1:] for word in words)
    return filename or "Unknown"


def absolute_url(base: str, value: str) -> str:
    return urljoin(base, value)


def get_url_extension(url: str) -> str:
    return Path(urlparse(url).path).suffix.lower()


def download(
    session: requests.Session,
    url: str,
    destination: Path,
    *,
    detect_extension: bool = False,
    on_progress: Callable[[int, int | None], None] | None = None,
    cancel: threading.Event | None = None,
    created: list[Path] | None = None,
    info: dict | None = None,
) -> Path:
    """
    Download URL.

    If detect_extension=True, determine the extension from HTTP headers
    instead of trusting the URL. on_progress receives (bytes done, total
    bytes or None). Setting cancel aborts with DownloadCancelled. The
    written path is appended to created, and info (if given) receives
    the response's fingerprint (see remote_fingerprint).

    Existing files are never overwritten (FileExistsError). A partially
    written file is removed on any error.
    """
    if not detect_extension and destination.exists():
        raise file_exists_error(destination)

    log.info("  ↓ %s", loggable(url))

    with fetch(
        session,
        url,
        cancel=cancel,
        stream=True,
        timeout=120,
        allow_redirects=True,
    ) as response:
        log.debug(
            "    HTTP %s, final URL %s, Content-Type %s, Content-Length %s",
            response.status_code,
            loggable(response.url),
            response.headers.get("Content-Type"),
            response.headers.get("Content-Length"),
        )
        response.raise_for_status()

        if detect_extension:
            extension = detect_file_extension(response)

            if extension:
                destination = destination.with_suffix(extension)

        destination.parent.mkdir(parents=True, exist_ok=True)

        total = int(response.headers.get("Content-Length") or 0) or None
        done = 0

        # A stalled read would only notice the cancel event on the next
        # chunk, so closing the response from a watcher aborts it at once.
        finished = threading.Event()

        def close_on_cancel():
            while not finished.wait(0.2):
                if cancel.is_set():
                    response.close()
                    return

        if cancel:
            threading.Thread(target=close_on_cancel, daemon=True).start()

        if info is not None:
            info.update(remote_fingerprint(response))

        opened = False

        try:
            # "x" mode fails if the file already exists.
            with destination.open("xb") as f:
                opened = True

                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if cancel and cancel.is_set():
                        raise DownloadCancelled()

                    if chunk:
                        f.write(chunk)
                        done += len(chunk)

                        if on_progress:
                            on_progress(done, total)

            if cancel and cancel.is_set():
                raise DownloadCancelled()
        except BaseException as e:
            if opened:
                destination.unlink(missing_ok=True)

            if (
                cancel
                and cancel.is_set()
                and not isinstance(e, (DownloadCancelled, FileExistsError))
            ):
                raise DownloadCancelled() from e
            raise
        finally:
            finished.set()

    log.debug("    wrote %s (%s bytes)", destination.name, done)

    if created is not None:
        created.append(destination)

    return destination


def remote_fingerprint(response: requests.Response) -> dict:
    """
    {"etag", "size"} of a CDN response.

    assets.shibbydex.com (S3 behind Cloudflare) answers with the MD5 of
    the file as ETag (a multipart upload has "<hash>-<parts>" instead).
    A partial (206) response's size comes from Content-Range.
    """
    etag = response.headers.get("ETag", "").strip().removeprefix("W/").strip('"')
    size = None
    content_range = response.headers.get("Content-Range", "")

    if "/" in content_range and content_range.rsplit("/", 1)[1].isdigit():
        size = int(content_range.rsplit("/", 1)[1])
    elif (length := response.headers.get("Content-Length", "")).isdigit():
        size = int(length)

    return {"etag": etag or None, "size": size}


def detect_file_extension(response: requests.Response) -> str | None:
    """
    Determine the real file extension from HTTP response headers.

    Priority:
      1. Content-Disposition filename
      2. Content-Type
      3. Final redirected URL
    """

    # ------------------------------------------------------------
    # Content-Disposition
    # ------------------------------------------------------------

    content_disposition = response.headers.get("Content-Disposition", "")

    match = re.search(
        r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?',
        content_disposition,
        re.IGNORECASE,
    )

    if match:
        filename = match.group(1)
        extension = Path(filename).suffix.lower()

        if extension:
            return extension

    # ------------------------------------------------------------
    # Content-Type
    # ------------------------------------------------------------

    content_type = response.headers.get("Content-Type", "")

    # Remove charset etc.
    content_type = content_type.split(";", 1)[0].strip().lower()

    if content_type in AUDIO_MIME_TYPES:
        return AUDIO_MIME_TYPES[content_type]

    extension = mimetypes.guess_extension(content_type)

    if extension:
        return extension

    # ------------------------------------------------------------
    # Final URL after redirects
    # ------------------------------------------------------------

    extension = get_url_extension(response.url)

    if extension:
        return extension

    return None


def extract_description(soup: BeautifulSoup) -> str:
    """
    Extract the main description between the H1 and the first H2.

    This intentionally excludes Notes, Haptics, Details, Tags, etc.
    """
    h1 = soup.find("h1")

    if not h1:
        return ""

    parts = []

    for element in h1.find_all_next():
        if element.name in {"h2", "h3"}:
            break

        if element.name in {
            "script",
            "style",
            "audio",
        }:
            continue

        # Only take meaningful block-level content.
        if element.name in {
            "p",
            "ul",
            "ol",
            "blockquote",
            "div",
        }:
            parts.append(str(element))

    if not parts:
        return ""

    html = "".join(parts)

    return markdownify(
        html,
        heading_style="ATX",
        bullets="-",
        strip=["script", "style", "audio"],
    ).strip()


def extract_tags(soup: BeautifulSoup) -> list[str]:
    """Extract the links under the ## Tags heading."""
    tags_heading = None

    for heading in soup.find_all(["h2", "h3"]):
        if heading.get_text(" ", strip=True).lower() == "tags":
            tags_heading = heading
            break

    if not tags_heading:
        return []

    tags = []

    for element in tags_heading.find_all_next():
        if (
            element.name in {"h2", "h3"}
            and element is not tags_heading
        ):
            break

        if element.name != "a":
            continue

        text = element.get_text(" ", strip=True)

        if text and text not in tags:
            tags.append(text)

    return tags


def extract_release_date(soup: BeautifulSoup) -> str | None:
    """
    Extract Release Date from the Details section.

    Returns ISO format: YYYY-MM-DD
    """

    # Find the Details heading.
    details_heading = None

    for heading in soup.find_all(["h2", "h3"]):
        if heading.get_text(" ", strip=True).lower() == "details":
            details_heading = heading
            break

    if not details_heading:
        return None

    # Search the text following Details for "Release Date".
    text = details_heading.parent.get_text(
        " ",
        strip=True,
    )

    match = re.search(
        r"Release Date\s+(\d{2})/(\d{2})/(\d{4})",
        text,
        re.IGNORECASE,
    )

    if not match:
        return None

    day, month, year = match.groups()

    return f"{year}-{month}-{day}"


def extract_detail(soup: BeautifulSoup, label: str) -> str | None:
    """Return the value of a labelled entry in the Details definition list."""
    for term in soup.find_all("dt"):
        if term.get_text(" ", strip=True).lower() != label.lower():
            continue

        value = term.find_next_sibling("dd")
        if value:
            return value.get_text(" ", strip=True)

    return None


def extract_variant(soup: BeautifulSoup) -> str | None:
    """
    Return the name of the current variant, e.g. "Extended (Contract)".

    Pages with several versions list them as .sd-variant-card links; the
    one for this page has the is-current class.
    """
    card = soup.select_one("a.sd-variant-card.is-current")

    if not card:
        return None

    name = card.select_one("span.fw-bold")
    text = name.get_text(" ", strip=True) if name else card.get("title", "")

    return text.strip() or None


def extract_variants(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """Return (file id, name) of every variant card, in page order."""
    variants = []

    for card in soup.select("a.sd-variant-card"):
        match = re.search(rf"/file/({UUID_PATTERN})", card.get("href", ""))

        if not match:
            continue

        name = card.select_one("span.fw-bold")
        text = name.get_text(" ", strip=True) if name else card.get("title", "")
        variants.append((match.group(1).lower(), text.strip() or match.group(1)))

    return variants


def extract_instructions(soup: BeautifulSoup) -> str:
    return extract_detail(soup, "Instructions") or ""


def extract_assets(
    soup: BeautifulSoup,
    page_url: str,
    file_id: str,
) -> dict[str, list[str]]:
    assets = {
        "audio": [f"{BASE_URL}/play/{file_id}"],
        "artwork": [],
        "scripts": [
            ("vibrator", f"{BASE_URL}/haptic/{file_id}/vibe"),
            ("buttplug", f"{BASE_URL}/haptic/{file_id}/plug"),
            ("stroker", f"{BASE_URL}/haptic/{file_id}/stroker"),
        ],
    }

    def add(kind: str, url: str | None):
        if not url:
            return

        url = absolute_url(page_url, url)

        if url not in assets[kind]:
            assets[kind].append(url)

    # ------------------------------------------------------------
    # Artwork
    # ------------------------------------------------------------

    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""

    candidates = []

    for img in soup.find_all("img"):
        src = img.get("src")

        if not src:
            continue

        extension = get_url_extension(src)

        if extension not in ARTWORK_EXTENSIONS:
            continue

        alt = img.get("alt", "")

        score = 0

        if title and title.lower() in alt.lower():
            score += 100

        if title and title.lower() in src.lower():
            score += 20

        candidates.append((score, src))

    candidates.sort(reverse=True)

    if candidates:
        add("artwork", candidates[0][1])

    # OpenGraph fallback.
    if not assets["artwork"]:
        for meta in soup.find_all("meta"):
            if meta.get("property") == "og:image":
                add("artwork", meta.get("content"))
                break

    return assets


def genre_name(tag: str) -> str:
    """
    Return a site tag as a genre value Jellyfin won't split.

    Jellyfin splits genre values on "|" (e.g. "Friends to D|s" became
    "Friends to D" and "s"), and "/" is a delimiter too, so "|" becomes
    the lookalike "∣" (U+2223 DIVIDES).
    """
    return tag.replace("|", "\u2223")


def artist_names(artist: str | None) -> list[str]:
    """
    Split the Artist detail into separate artist values.

    The site lists several artists as one comma-separated link (e.g.
    "Shibby, Monika, Embrr"). Like genres, "|" and "/" become lookalikes
    because Jellyfin splits on them.
    """
    if not artist:
        return []

    return [
        name.strip().replace("|", "\u2223").replace("/", "\u2215")
        for name in artist.split(",")
        if name.strip()
    ]


def make_comment(description: str, instructions: str) -> str:
    """Build the Markdown text embedded as the audio comment."""
    parts = [description] if description else []

    if instructions:
        parts += ["# Instructions", instructions]

    return "\n\n".join(parts)


def copy_exclusive(source: Path, destination: Path) -> None:
    """Copy source to destination, failing if destination exists."""
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst)


# SVG artwork is rendered at least this wide before the JPEG conversion.
SVG_RENDER_WIDTH = 1000


def is_svg(path: Path) -> bool:
    if path.suffix.lower() in (".svg", ".svgz"):
        return True
    with path.open("rb") as f:
        head = f.read(1024).lstrip().lower()
    return head.startswith((b"<?xml", b"<svg")) and b"<svg" in head


def cover_jpeg(source: Path) -> bytes:
    """
    Convert artwork (SVG, WebP, PNG, GIF, ...) to RGB JPEG bytes.

    Jellyfin handles embedded SVG, WebP and transparent PNG covers badly,
    so transparency is flattened onto a black background.
    """
    if is_svg(source):
        png = resvg_py.svg_to_bytes(
            svg_path=str(source),
            width=SVG_RENDER_WIDTH,
        )
        image = Image.open(io.BytesIO(bytes(png)))
    else:
        image = Image.open(source)

    with image:
        rgba = image.convert("RGBA")
        flattened = Image.new("RGB", rgba.size, (0, 0, 0))
        flattened.paste(rgba, mask=rgba.getchannel("A"))
        buffer = io.BytesIO()
        flattened.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


# ------------------------------------------------------------
# Audio tags
# ------------------------------------------------------------

# Audio formats whose metadata can be written.
TAGGABLE_EXTENSIONS = {".mp3", ".m4a", ".mp4"}

# The sync record: what was downloaded (CDN fingerprints of the audio and
# the artwork), as JSON in a TXXX frame (MP3) or a freeform atom (MP4).
# Updates compare it with the site.
SYNC_DESC = "ShibbyDex"
SYNC_MP4_KEY = "----:com.shibbydex:sync"


def write_tags(
    path: Path,
    kind: str,
    *,
    title: str,
    artist: str | None,
    album: str | None,
    release_date: str | None,
    genres: list[str],
    comment: str,
    source_url: str,
    cover: bytes | None = None,
    sync: dict | None = None,
) -> None:
    """
    Write the metadata into the audio file at path, in place.

    kind is the audio extension (path may be a temporary name). The
    artist is split into separate values (artist_names). Values that are
    empty are left as they are; a cover or sync record of None
    keeps the embedded one.
    """
    kind = kind.lower()
    artists = artist_names(artist)

    if kind == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()

        tags.delall("TIT2")
        tags.add(TIT2(encoding=3, text=title))
        if artists:
            tags.delall("TPE1")
            tags.add(TPE1(encoding=3, text=artists))
        if album:
            tags.delall("TALB")
            tags.add(TALB(encoding=3, text=album))
        if release_date:
            tags.delall("TDRC")
            tags.add(TDRC(encoding=3, text=release_date[:4]))
        if genres:
            tags.delall("TCON")
            tags.add(TCON(encoding=3, text=genres))
        if comment:
            tags.delall("COMM")
            tags.add(COMM(encoding=3, lang="eng", desc="", text=comment))
        tags.delall("WOAS")
        tags.add(WOAS(url=source_url))
        if cover is not None:
            tags.delall("APIC")
            tags.add(APIC(
                encoding=3,
                mime="image/jpeg",
                type=3,
                desc="Cover",
                data=cover,
            ))
        if sync is not None:
            tags.delall(f"TXXX:{SYNC_DESC}")
            tags.add(TXXX(encoding=3, desc=SYNC_DESC, text=json.dumps(sync, sort_keys=True)))
        tags.save(path)
        return

    if kind in {".m4a", ".mp4"}:
        tags = MP4(path)
        tags["\xa9nam"] = [title]
        if artists:
            tags["\xa9ART"] = artists
        if album:
            tags["\xa9alb"] = [album]
        if release_date:
            tags["\xa9day"] = [release_date[:4]]
        if genres:
            tags["\xa9gen"] = genres
        if comment:
            tags["\xa9cmt"] = [comment]
        if cover is not None:
            tags["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        if sync is not None:
            tags[SYNC_MP4_KEY] = [MP4FreeForm(json.dumps(sync, sort_keys=True).encode())]
        tags.save()
        return

    raise ValueError(f"metadata embedding is unsupported for {kind}")


def read_tags(path: Path) -> dict:
    """
    The metadata write_tags writes, read back from an audio file, plus the
    duration in seconds. Missing values are None (artist, genres: []).
    """
    result = {
        "title": None,
        "artist": [],
        "album": None,
        "year": None,
        "genres": [],
        "comment": None,
        "source_url": None,
        "cover": None,
        "sync": {},
        "duration": None,
    }
    audio = mutagen.File(path)

    if audio is None:
        return result

    if audio.info and audio.info.length:
        result["duration"] = float(audio.info.length)

    tags = audio.tags
    sync = None

    if isinstance(tags, ID3):
        def text(key: str) -> str | None:
            frame = tags.get(key)
            return str(frame.text[0]) if frame and frame.text else None

        result["title"] = text("TIT2")
        result["artist"] = [str(a) for a in tags["TPE1"].text] if "TPE1" in tags else []
        result["album"] = text("TALB")
        result["year"] = (text("TDRC") or "")[:4] or None
        result["genres"] = [str(g) for g in tags["TCON"].text] if "TCON" in tags else []
        comments = [c for c in tags.getall("COMM") if c.desc == "" and c.text]
        result["comment"] = str(comments[0].text[0]) if comments else None
        woas = tags.getall("WOAS")
        result["source_url"] = woas[0].url if woas else None
        pictures = tags.getall("APIC")
        result["cover"] = pictures[0].data if pictures else None
        sync = text(f"TXXX:{SYNC_DESC}")
    elif isinstance(tags, MP4Tags):
        def first(key: str):
            values = tags.get(key)
            return values[0] if values else None

        result["title"] = first("\xa9nam")
        result["artist"] = list(tags.get("\xa9ART") or [])
        result["album"] = first("\xa9alb")
        result["year"] = (first("\xa9day") or "")[:4] or None
        result["genres"] = list(tags.get("\xa9gen") or [])
        result["comment"] = first("\xa9cmt")
        cover = first("covr")
        result["cover"] = bytes(cover) if cover is not None else None
        freeform = first(SYNC_MP4_KEY)
        sync = bytes(freeform).decode("utf-8", "replace") if freeform is not None else None

    if sync:
        try:
            result["sync"] = json.loads(sync)
        except ValueError:
            log.warning("  ! unreadable sync record in %s", path.name)

    return result


# ------------------------------------------------------------
# File page
# ------------------------------------------------------------

# Haptic type on the site (/haptic/<id>/<type>, sd-player-data) -> the
# funscript name (<Stem>.<name>.funscript).
HAPTIC_TYPES = {
    "vibe": "vibrator",
    "plug": "buttplug",
    "stroker": "stroker",
}


def extract_player_file(soup: BeautifulSoup, file_id: str) -> dict | None:
    """The file's entry (queue[].file) in the page's sd-player-data JSON."""
    script = soup.find("script", id="sd-player-data")

    if not script or not script.string:
        return None

    try:
        queue = json.loads(script.string).get("queue", [])
    except ValueError:
        return None

    for item in queue:
        file = dict(item.get("file") or {})
        if str(file.get("id", "")).lower() == file_id.lower():
            file.setdefault("duration", item.get("duration"))
            return file

    return None


def extract_duration(soup: BeautifulSoup, file_id: str) -> float | None:
    """Return the duration in seconds from the page's sd-player-data JSON."""
    file = extract_player_file(soup, file_id) or {}
    duration = file.get("duration")
    return float(duration) if isinstance(duration, (int, float)) and duration > 0 else None


def extract_haptics(soup: BeautifulSoup, file_id: str) -> dict[str, bool] | None:
    """
    Which haptic types (HAPTIC_TYPES keys) the file has, from
    sd-player-data (null = none). None when the page doesn't say.
    """
    haptics = (extract_player_file(soup, file_id) or {}).get("haptics")

    if not isinstance(haptics, dict):
        return None

    return {kind: bool(haptics.get(kind)) for kind in HAPTIC_TYPES}


@dataclass
class Page:
    """Everything a file page says about the file."""

    file_id: str
    url: str
    title: str
    variant: str | None
    track_title: str
    artist: str | None
    album: str | None
    release_date: str | None
    genres: list[str]
    comment: str
    artwork: str | None
    duration: float | None
    haptics: dict[str, bool] | None

    @property
    def stem(self) -> str:
        """
        File name stem. Variants of a page share its title, so the names
        always carry the variant (e.g. "BigBuckBunny_ExtendedContract").
        """
        stem = camel_case_filename(self.title)
        if self.variant:
            stem += f"_{camel_case_filename(self.variant)}"
        return stem

    @property
    def folder_name(self) -> str:
        return safe_filename(f"{self.title} [{self.file_id}]")

    def tags(self) -> dict:
        """Keyword arguments for write_tags."""
        return {
            "title": self.track_title,
            "artist": self.artist,
            "album": self.album,
            "release_date": self.release_date,
            "genres": self.genres,
            "comment": self.comment,
            "source_url": self.url,
        }


def parse_page(
    soup: BeautifulSoup,
    page_url: str,
    file_id: str,
    *,
    append_variant: bool = False,
) -> Page:
    """
    Read a file page. A file with variants gets its plain title (without
    the variant) as album, which groups all its variants into one album;
    with append_variant its title tag is "<title> - <variant>".
    """
    h1 = soup.find("h1")

    if not h1:
        raise RuntimeError("Could not find page title (<h1>)")

    title = h1.get_text(" ", strip=True)
    variant = extract_variant(soup)
    artwork = extract_assets(soup, page_url, file_id)["artwork"]

    return Page(
        file_id=file_id,
        url=page_url,
        title=title,
        variant=variant,
        track_title=f"{title} - {variant}" if append_variant and variant else title,
        artist=extract_detail(soup, "Artist"),
        album=title if variant else None,
        release_date=extract_release_date(soup),
        genres=[genre_name(tag) for tag in extract_tags(soup)],
        comment=make_comment(extract_description(soup), extract_instructions(soup)),
        artwork=artwork[0] if artwork else None,
        duration=extract_duration(soup, file_id),
        haptics=extract_haptics(soup, file_id),
    )


def fetch_page(
    session: requests.Session,
    file_id: str,
    *,
    append_variant: bool = False,
    cancel: threading.Event | None = None,
) -> Page:
    """Fetch and parse a file page (not throttled)."""
    page_url = f"{BASE_URL}/file/{file_id}"
    response = fetch(session, page_url, cancel=cancel, timeout=60)
    log.debug("  page HTTP %s (%s)", response.status_code, response.url)
    response.raise_for_status()

    return parse_page(
        BeautifulSoup(response.text, "html.parser"),
        page_url,
        file_id,
        append_variant=append_variant,
    )


# ------------------------------------------------------------
# Download (new files only)
# ------------------------------------------------------------


def find_folders(output_dir: Path, file_id: str) -> list[Path]:
    """All `<title> [<uuid>]` folders of a file (the title may have changed)."""
    if not output_dir.is_dir():
        return []

    return sorted(
        folder
        for folder in output_dir.iterdir()
        if folder.is_dir() and folder.name.lower().endswith(f"[{file_id.lower()}]")
    )


def find_folder(output_dir: Path, file_id: str) -> Path | None:
    """The folder of a file: the one with tagged audio, else the first."""
    folders = find_folders(output_dir, file_id)

    for folder in folders:
        if find_audio(folder)[1]:
            return folder

    return folders[0] if folders else None


def process_url(
    session: requests.Session,
    page_url: str,
    output_dir: Path,
    *,
    progress: ProgressCallback | None = None,
    cancel: threading.Event | None = None,
    append_variant: bool = False,
) -> Path | None:
    """
    Download what is missing of one file page and return the tagged
    audio path.

    The media (audio + cover, tagged into <Stem>.<ext>) and each funscript
    are attempted independently. Existing files are never touched: a
    sub-file that is already there is skipped (updating it is
    update_file's job). If any sub-file failed, DownloadIncomplete lists
    them once the others have been tried.

    progress is called with (fraction 0..1, stage). When cancel is set, the
    files written so far are deleted and DownloadCancelled is raised.
    """
    created: list[Path] = []

    with progress_reporter(progress) as report:
        try:
            return _process_url(
                session,
                page_url,
                output_dir,
                progress=report,
                cancel=cancel,
                created=created,
                append_variant=append_variant,
            )
        except DownloadCancelled:
            for path in reversed(created):
                if path.is_dir():
                    if not any(path.iterdir()):
                        path.rmdir()
                else:
                    path.unlink(missing_ok=True)
            log.info("  Cancelled, removed %d new file(s)", len(created))
            raise


@contextmanager
def progress_reporter(progress: ProgressCallback | None):
    """
    Yield a progress callback that also shows rate-limit waits as the
    stage (through wait_listener) and then restores the previous stage.
    """
    progress = progress or (lambda fraction, stage: None)
    last = [0.0, ""]

    def report(fraction: float, stage: str):
        last[:] = [fraction, stage]
        progress(fraction, stage)

    def on_wait(seconds: float):
        if seconds > 0:
            progress(last[0], f"Rate limited, waiting {math.ceil(seconds)} s")
        else:
            progress(*last)

    token = wait_listener.set(on_wait)

    try:
        yield report
    finally:
        wait_listener.reset(token)


# Share of the overall progress taken by each stage.
PROGRESS_PAGE = 0.05
PROGRESS_AUDIO = 0.75
PROGRESS_COVER = 0.05
PROGRESS_TAGGING = 0.05


def check_cancel(cancel: threading.Event | None):
    if cancel and cancel.is_set():
        raise DownloadCancelled()


def _process_url(
    session: requests.Session,
    page_url: str,
    output_dir: Path,
    *,
    progress: ProgressCallback,
    cancel: threading.Event | None,
    created: list[Path],
    append_variant: bool,
) -> Path | None:
    log.info("=== %s ===", page_url)
    progress(0.0, "Fetching page")

    match = re.search(rf"/file/({UUID_PATTERN})", urlparse(page_url).path)
    file_id = match.group(1).lower() if match else "unknown"

    response = fetch(session, page_url, cancel=cancel, timeout=60)
    log.debug("  page HTTP %s (%s)", response.status_code, response.url)
    response.raise_for_status()
    check_cancel(cancel)

    page = parse_page(
        BeautifulSoup(response.text, "html.parser"),
        page_url,
        file_id,
        append_variant=append_variant,
    )

    # An earlier (partial) download keeps its folder and file names, even
    # if the title changed since.
    folder = find_folder(output_dir, file_id) or output_dir / page.folder_name
    if not folder.exists():
        created.append(folder)
    folder.mkdir(parents=True, exist_ok=True)

    audio, tagged = find_audio(folder)
    stem = audio.stem.removesuffix("_raw") if audio else page.stem

    log.info("Title: %s", page.title)
    log.info("Folder: %s", folder)
    log.info("  Variant: %s", page.variant)
    log.info("  Track title: %s", page.track_title)
    log.info("  Artist: %s", page.artist)
    log.info("  Album: %s", page.album)
    log.info("  Tags: %d", len(page.genres))
    log.info("  Release date: %s", page.release_date)
    log.info("  Artwork: %s", page.artwork)
    log.info("  Haptics: %s", page.haptics)

    failures: list[str] = []

    def fail(label: str, exc: Exception):
        log.error("  ✗ %s: %s", label, describe_error(exc))
        if not isinstance(exc, FileExistsError):
            log.debug("    %s failure details", label, exc_info=exc)
        failures.append(f"{label} ({describe_error(exc)})")

    # ------------------------------------------------------------
    # Media: audio + cover, tagged into <Stem>.<ext>
    # ------------------------------------------------------------

    tagged_audio_path = audio if tagged else None

    if tagged:
        log.info("  = %s already downloaded", audio.name)
    else:
        progress(PROGRESS_PAGE, "Downloading audio")
        try:
            tagged_audio_path = download_media(
                session,
                page,
                folder,
                stem,
                progress=progress,
                cancel=cancel,
                created=created,
                fail=fail,
            )
        except DownloadCancelled:
            raise
        except Exception as e:
            fail("media", e)

    # ------------------------------------------------------------
    # Funscripts
    # ------------------------------------------------------------

    progress_before_scripts = (
        PROGRESS_PAGE + PROGRESS_AUDIO + PROGRESS_COVER + PROGRESS_TAGGING
    )

    for index, (kind, name) in enumerate(HAPTIC_TYPES.items()):
        progress(
            progress_before_scripts
            + (1 - progress_before_scripts) * index / len(HAPTIC_TYPES),
            "Downloading funscripts",
        )
        script_path = folder / f"{stem}.{name}.funscript"

        if script_path.exists():
            log.info("  = %s already downloaded", script_path.name)
            continue

        # Saves a throttled request for each type the file doesn't have.
        if page.haptics is not None and not page.haptics[kind]:
            log.info("  - no %s script", name)
            continue

        try:
            download(
                session,
                f"{BASE_URL}/haptic/{file_id}/{kind}",
                script_path,
                cancel=cancel,
                created=created,
            )
        except DownloadCancelled:
            raise
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                log.info("  - no %s script", name)
                continue
            fail(f"{name} funscript", exc)
            continue
        except Exception as exc:
            fail(f"{name} funscript", exc)
            continue

        log.info("  ✓ %s", script_path.name)

    progress(1.0, "Done")

    if failures:
        raise DownloadIncomplete(failures)

    log.info("  Done.")

    return tagged_audio_path


def remove_intermediates(folder: Path, stem: str):
    """Delete raw audio and artwork left behind by an interrupted run."""
    for path in folder.iterdir():
        if not path.is_file():
            continue
        raw = path.stem == f"{stem}_raw" and path.suffix.lower() in set(AUDIO_MIME_TYPES.values()) | {".bin"}
        artwork = path.stem == "artwork" and path.suffix.lower() in ARTWORK_EXTENSIONS | {".bin"}
        part = path.name.endswith(".part")

        if raw or artwork or part:
            log.info("  - removing leftover %s", path.name)
            path.unlink()


def make_sync(audio: dict | None, cover: dict | None, old: dict | None = None) -> dict:
    """The sync record for write_tags; None values keep those of old."""
    sync = dict(old or {})
    if audio:
        sync["audio"] = {"etag": audio.get("etag"), "size": audio.get("size")}
    if cover:
        sync["cover"] = {"url": cover.get("url"), "etag": cover.get("etag")}
    return sync


def fetch_media(
    session: requests.Session,
    page: Page,
    folder: Path,
    stem: str,
    audio_url: str,
    *,
    progress: ProgressCallback,
    cancel: threading.Event | None,
    created: list[Path],
    fail: Callable[[str, Exception], None],
    old_tags: dict | None = None,
) -> Path:
    """
    Download the audio and cover and return a tagged copy of the audio,
    named <stem>.<ext>.part. The caller moves it into place.

    The raw audio is removed afterwards, except when its format can't be
    tagged (it is then kept as <stem>_raw.<ext> and RuntimeError raised).
    A cover failure is reported through fail; the copy then keeps the
    cover of old_tags.
    """
    remove_intermediates(folder, stem)
    raw_audio_path = None
    keep_raw = False
    audio_info: dict = {}

    def on_audio_progress(done: int, total: int | None):
        if total:
            fraction = PROGRESS_PAGE + PROGRESS_AUDIO * min(done / total, 1)
            progress(fraction, "Downloading audio")

    try:
        raw_audio_path = download(
            session,
            audio_url,
            folder / f"{stem}_raw.bin",
            detect_extension=True,
            on_progress=on_audio_progress,
            cancel=cancel,
            created=created,
            info=audio_info,
        )
        log.info("  ✓ %s", raw_audio_path.name)

        if raw_audio_path.suffix.lower() not in TAGGABLE_EXTENSIONS:
            keep_raw = True
            raise RuntimeError(
                f"metadata embedding is unsupported for "
                f"{raw_audio_path.suffix}, kept {raw_audio_path.name}"
            )

        # A missing cover is reported but doesn't stop the tagging.
        progress(PROGRESS_PAGE + PROGRESS_AUDIO, "Downloading cover")
        cover, cover_info = None, None

        if page.artwork:
            try:
                cover, cover_info = download_cover(
                    session,
                    page.artwork,
                    folder,
                    cancel=cancel,
                    created=created,
                )
                log.info("  ✓ cover art")
            except DownloadCancelled:
                raise
            except Exception as e:
                fail("cover art", e)
        else:
            log.warning("  ! no cover art found on the page")

        check_cancel(cancel)
        progress(PROGRESS_PAGE + PROGRESS_AUDIO + PROGRESS_COVER, "Writing metadata")

        old_tags = old_tags or {}
        if cover is None:
            cover = old_tags.get("cover")

        part = folder / f"{stem}{raw_audio_path.suffix}.part"
        part.unlink(missing_ok=True)

        try:
            copy_exclusive(raw_audio_path, part)
            write_tags(
                part,
                raw_audio_path.suffix,
                **page.tags(),
                cover=cover,
                sync=make_sync(audio_info, cover_info, old_tags.get("sync")),
            )
        except BaseException:
            part.unlink(missing_ok=True)
            raise

        return part
    finally:
        if raw_audio_path and not keep_raw:
            raw_audio_path.unlink(missing_ok=True)


def download_media(
    session: requests.Session,
    page: Page,
    folder: Path,
    stem: str,
    *,
    progress: ProgressCallback,
    cancel: threading.Event | None,
    created: list[Path],
    fail: Callable[[str, Exception], None],
) -> Path:
    """Download the audio and cover and write the tagged <Stem>.<ext>."""
    part = fetch_media(
        session,
        page,
        folder,
        stem,
        f"{BASE_URL}/play/{page.file_id}",
        progress=progress,
        cancel=cancel,
        created=created,
        fail=fail,
    )
    tagged_audio_path = folder / part.name.removesuffix(".part")

    try:
        if tagged_audio_path.exists():
            raise file_exists_error(tagged_audio_path)
        part.rename(tagged_audio_path)
    finally:
        part.unlink(missing_ok=True)

    created.append(tagged_audio_path)
    log.info("  ✓ %s", tagged_audio_path.name)
    return tagged_audio_path


def download_cover(
    session: requests.Session,
    url: str,
    folder: Path,
    *,
    cancel: threading.Event | None,
    created: list[Path],
) -> tuple[bytes, dict]:
    """Download the artwork; return it as JPEG and its fingerprint."""
    info = {"url": url}
    artwork_path = download(
        session,
        url,
        folder / "artwork.bin",
        detect_extension=True,
        cancel=cancel,
        created=created,
        info=info,
    )

    try:
        return cover_jpeg(artwork_path), info
    finally:
        artwork_path.unlink(missing_ok=True)


# ------------------------------------------------------------
# Updates
# ------------------------------------------------------------

# A duration difference (seconds) between the page and the audio that
# counts as changed audio.
DURATION_TOLERANCE = 2.0

# Bytes compared at each end of the MP3 audio data (see mp3_matches).
MP3_SAMPLE = 64 * 1024

METADATA_LABELS = {
    "title": "Title",
    "artist": "Artist",
    "album": "Album",
    "year": "Year",
    "genres": "Tags",
    "comment": "Description",
    "source_url": "Source URL",
}


@dataclass
class Check:
    """
    The result of check_file.

    changes maps a part (metadata field, "cover", "audio" or
    "funscript:<name>") to a description of what changed. checked holds
    the parts that were compared: the others keep an earlier verdict.
    verified holds fingerprints of parts confirmed unchanged without a
    sync record (older downloads), for the caller to pass back as known.
    remote holds the CDN URLs found, for update_file.
    """

    page: Page
    folder: Path
    audio: Path
    tags: dict
    changes: dict[str, str] = field(default_factory=dict)
    checked: set[str] = field(default_factory=set)
    verified: dict = field(default_factory=dict)
    remote: dict = field(default_factory=dict)


def md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def is_md5(etag: str | None) -> bool:
    return bool(etag and re.fullmatch(r"[0-9a-f]{32}", etag))


def resolve_asset(
    session: requests.Session,
    url: str,
    *,
    cancel: threading.Event | None = None,
) -> str | None:
    """
    The CDN URL a throttled /play or /haptic URL redirects to, or None if
    it answers 404 (e.g. a haptic type the file doesn't have).
    """
    response = fetch(session, url, method="HEAD", cancel=cancel, allow_redirects=False, timeout=30)
    log.debug("    HEAD %s -> %s %s", url, response.status_code, loggable(response.headers.get("Location", "")))

    if response.status_code == 404:
        return None
    if response.is_redirect and response.headers.get("Location"):
        return absolute_url(url, response.headers["Location"])

    response.raise_for_status()
    raise RuntimeError(f"{url} did not redirect (HTTP {response.status_code})")


def head_fingerprint(
    session: requests.Session,
    url: str,
    *,
    cancel: threading.Event | None = None,
) -> dict:
    """
    {"url", "etag", "size"} of a CDN file.

    A one-byte range GET instead of HEAD: paid files redirect to presigned
    R2 URLs, which are signed for GET only (HEAD gets 403).
    """
    response = fetch(
        session,
        url,
        cancel=cancel,
        headers={"Range": "bytes=0-0"},
        allow_redirects=True,
        timeout=30,
    )
    response.close()
    response.raise_for_status()
    return {"url": url, **remote_fingerprint(response)}


def loggable(url: str) -> str:
    """URL without its query: presigned CDN URLs carry a signature."""
    return url.split("?", 1)[0]


def id3_spans(head: bytes, tail: bytes) -> tuple[int, int]:
    """Bytes taken by an ID3v2 tag at the start and an ID3v1 tag at the end."""
    start = 0
    if len(head) >= 10 and head[:3] == b"ID3":
        start = 10 + (head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9])
        if head[5] & 0x10:
            start += 10
    end = 128 if len(tail) >= 128 and tail[-128:-125] == b"TAG" else 0
    return start, end


def mp3_matches(
    session: requests.Session,
    url: str,
    size: int,
    local: Path,
    *,
    cancel: threading.Event | None = None,
) -> bool:
    """
    Whether a remote MP3 has the same audio data as a local (re-tagged)
    copy, for downloads without a sync record.

    Tagging replaces the source's ID3 tags, so the files themselves
    differ. Compared are the length of the audio data between the tags
    and MP3_SAMPLE bytes at each end of it, all through range requests
    to the CDN (not throttled).
    """
    def remote(start: int, end: int) -> bytes:
        response = fetch(
            session,
            url,
            cancel=cancel,
            headers={"Range": f"bytes={start}-{end}"},
            timeout=60,
        )
        response.raise_for_status()
        if response.status_code != 206:
            raise RuntimeError(f"{loggable(url)} ignored the range request")
        return response.content

    local_size = local.stat().st_size

    with local.open("rb") as f:
        local_head = f.read(10)
        f.seek(max(local_size - 128, 0))
        local_tail = f.read(128)
        local_start, local_end = id3_spans(local_head, local_tail)
        local_length = local_size - local_start - local_end

        remote_start, remote_end = id3_spans(remote(0, 9), remote(max(size - 128, 0), size - 1))
        remote_length = size - remote_start - remote_end

        if local_length != remote_length:
            log.debug("    audio data %d vs %d bytes", local_length, remote_length)
            return False

        sample = min(MP3_SAMPLE, local_length)
        for offset in (0, local_length - sample):
            f.seek(local_start + offset)
            mine = f.read(sample)
            theirs = remote(remote_start + offset, remote_start + offset + sample - 1)
            if mine != theirs:
                return False

    return True


def check_file(
    session: requests.Session,
    folder: Path,
    file_id: str,
    *,
    full: bool = False,
    append_variant: bool = False,
    known: dict | None = None,
    cancel: threading.Event | None = None,
) -> Check:
    """
    Compare a download with the site, without writing anything.

    The quick check only fetches the file page (not throttled): metadata
    (against the tags), cover (CDN fingerprint against the sync record),
    new funscripts and a changed audio duration. The full check also
    resolves the audio and each funscript through the throttled /play and
    /haptic redirects and compares their CDN fingerprints: the audio with
    the sync record, a funscript with the MD5 of the local file.

    Downloads without a sync record (made before it existed) are compared
    by content instead: the cover is downloaded and converted, MP3 audio
    compared by mp3_matches. known holds fingerprints a previous check
    confirmed this way (Check.verified), so it isn't repeated.
    """
    audio, tagged = find_audio(folder)

    if not tagged:
        raise RuntimeError("no tagged audio to update")

    known = known or {}
    page = fetch_page(session, file_id, append_variant=append_variant, cancel=cancel)
    tags = read_tags(audio)
    sync = tags["sync"]
    check = Check(page=page, folder=folder, audio=audio, tags=tags)
    changes = check.changes

    log.info("Checking %s (%s)", page.title, "full" if full else "quick")

    # Metadata ---------------------------------------------------

    expected = page.tags()
    expected["year"] = (page.release_date or "")[:4] or None
    expected["artist"] = artist_names(page.artist)
    del expected["release_date"]

    if audio.suffix.lower() not in {".mp3"}:
        del expected["source_url"]  # only MP3 has a URL frame

    for key, label in METADATA_LABELS.items():
        if key not in expected:
            continue
        check.checked.add(key)
        new, old = expected[key], tags[key]
        # Like write_tags, empty values on the page leave the tag alone.
        if key != "title" and not new:
            continue
        if new != old:
            if key in {"comment", "genres"}:
                changes[key] = f"{label} changed"
            elif key == "artist":
                changes[key] = f'{label}: "{", ".join(old)}" → "{", ".join(new)}"'
            else:
                changes[key] = f'{label}: "{old or ""}" → "{new}"'

    check_cancel(cancel)

    # Cover ------------------------------------------------------

    check.checked.add("cover")

    if page.artwork:
        remote_cover = head_fingerprint(session, page.artwork, cancel=cancel)
        check.remote["cover"] = remote_cover
        record = sync.get("cover") or known.get("cover")

        if not tags["cover"]:
            changes["cover"] = "Cover art missing"
        elif record:
            if record.get("url") != page.artwork or (
                record.get("etag") and remote_cover["etag"] and record["etag"] != remote_cover["etag"]
            ):
                changes["cover"] = "Cover art changed"
        else:
            # No record: compare with the embedded cover.
            with tempfile.TemporaryDirectory(prefix="shibbydex-") as tmp:
                cover, _ = download_cover(session, page.artwork, Path(tmp), cancel=cancel, created=[])
            if cover == tags["cover"]:
                check.verified["cover"] = {"url": page.artwork, "etag": remote_cover["etag"]}
            else:
                changes["cover"] = "Cover art changed"

    check_cancel(cancel)

    # Audio ------------------------------------------------------

    if page.duration and tags["duration"] and abs(page.duration - tags["duration"]) > DURATION_TOLERANCE:
        check.checked.add("audio")
        changes["audio"] = (
            f"Audio: duration {format_seconds(tags['duration'])} → {format_seconds(page.duration)}"
        )
    elif full:
        check.checked.add("audio")
        url = resolve_asset(session, f"{BASE_URL}/play/{file_id}", cancel=cancel)
        if not url:
            raise RuntimeError("the audio is no longer available (HTTP 404)")
        remote_audio = head_fingerprint(session, url, cancel=cancel)
        check.remote["audio"] = remote_audio
        record = sync.get("audio") or known.get("audio")

        raw = audio.with_name(f"{audio.stem}_raw{audio.suffix}")

        if record:
            if record.get("etag") != remote_audio["etag"] or record.get("size") != remote_audio["size"]:
                changes["audio"] = "Audio file changed"
        elif raw.exists() and is_md5(remote_audio["etag"]):
            # Older downloads kept the untagged audio.
            if md5_file(raw) == remote_audio["etag"]:
                check.verified["audio"] = {"etag": remote_audio["etag"], "size": remote_audio["size"]}
            else:
                changes["audio"] = "Audio file changed"
        elif audio.suffix.lower() == ".mp3" and remote_audio["size"]:
            if mp3_matches(session, url, remote_audio["size"], audio, cancel=cancel):
                check.verified["audio"] = {"etag": remote_audio["etag"], "size": remote_audio["size"]}
            else:
                changes["audio"] = "Audio file changed"
        else:
            log.info("  ? %s: no sync record, the audio can only be compared by duration", audio.name)

    check_cancel(cancel)

    # Funscripts -------------------------------------------------

    stem = audio.stem

    for kind, name in HAPTIC_TYPES.items():
        key = f"funscript:{name}"
        path = folder / f"{stem}.{name}.funscript"
        available = page.haptics[kind] if page.haptics is not None else None

        if not path.exists():
            if available:
                check.checked.add(key)
                changes[key] = f"New {name} funscript"
            elif available is False:
                check.checked.add(key)
            continue

        if available is False:
            check.checked.add(key)
            log.info("  ? %s is no longer on the site (kept)", path.name)
            continue

        if not full:
            continue

        check.checked.add(key)
        url = resolve_asset(session, f"{BASE_URL}/haptic/{file_id}/{kind}", cancel=cancel)

        if not url:
            log.info("  ? %s is no longer on the site (kept)", path.name)
            continue

        remote_script = head_fingerprint(session, url, cancel=cancel)
        check.remote[key] = remote_script

        if is_md5(remote_script["etag"]):
            changed = remote_script["etag"] != md5_file(path)
        else:
            changed = remote_script["size"] != path.stat().st_size

        if changed:
            changes[key] = f"{name.capitalize()} funscript changed"

        check_cancel(cancel)

    for description in changes.values():
        log.info("  ~ %s", description)
    if not changes:
        log.info("  = up to date")

    return check


def format_seconds(seconds: float) -> str:
    s = round(seconds)
    h, m = divmod(s // 60, 60)
    return f"{h}:{m:02}:{s % 60:02}" if h else f"{m}:{s % 60:02}"


def update_file(
    session: requests.Session,
    folder: Path,
    file_id: str,
    *,
    append_variant: bool = False,
    backup: bool = False,
    known: dict | None = None,
    progress: ProgressCallback | None = None,
    cancel: threading.Event | None = None,
) -> Check:
    """
    Bring a download up to date with the site (after a full check_file)
    and return that check; its changes are what was updated.

    File and folder names never change. Metadata and cover changes are
    written into the audio file in place. Changed audio is downloaded
    and tagged again, changed and new funscripts downloaded; they replace
    the old file, which with backup is first moved to <name>.bak (.bak1,
    ...). The sync record is written with every change.

    Each part is attempted independently; failures are raised together
    as DownloadIncomplete. Cancel stops between parts (temporary files
    are removed, finished parts stay updated).
    """
    with progress_reporter(progress) as report:
        return _update_file(
            session,
            folder,
            file_id,
            append_variant=append_variant,
            backup=backup,
            known=known,
            progress=report,
            cancel=cancel,
        )


def _update_file(
    session: requests.Session,
    folder: Path,
    file_id: str,
    *,
    append_variant: bool,
    backup: bool,
    known: dict | None,
    progress: ProgressCallback,
    cancel: threading.Event | None,
) -> Check:
    log.info("=== Update %s ===", folder.name)
    progress(0.0, "Checking for updates")

    check = check_file(
        session,
        folder,
        file_id,
        full=True,
        append_variant=append_variant,
        known=known,
        cancel=cancel,
    )
    changes, page, tags = check.changes, check.page, check.tags

    if not changes:
        progress(1.0, "Up to date")
        return check

    failures: list[str] = []
    created: list[Path] = []
    stem = check.audio.stem

    def fail(label: str, exc: Exception):
        log.error("  ✗ %s: %s", label, describe_error(exc))
        log.debug("    %s failure details", label, exc_info=exc)
        failures.append(f"{label} ({describe_error(exc)})")

    sync = make_sync(check.verified.get("audio"), check.verified.get("cover"), tags["sync"])

    try:
        if "audio" in changes:
            # A new file, tagged from scratch (metadata and cover too).
            progress(PROGRESS_PAGE, "Downloading audio")
            try:
                part = fetch_media(
                    session,
                    page,
                    folder,
                    stem,
                    (check.remote.get("audio") or {}).get("url") or f"{BASE_URL}/play/{file_id}",
                    progress=progress,
                    cancel=cancel,
                    created=created,
                    fail=fail,
                    old_tags={**tags, "sync": sync},
                )
                destination = folder / part.name.removesuffix(".part")
                try:
                    replace_file(part, destination, backup=backup)
                finally:
                    part.unlink(missing_ok=True)
                if destination != check.audio:
                    # A different format: the old file goes too.
                    if backup:
                        check.audio.rename(backup_name(check.audio))
                    else:
                        check.audio.unlink()
                log.info("  ✓ %s replaced", destination.name)
            except DownloadCancelled:
                raise
            except Exception as e:
                fail("audio", e)
        elif set(changes) & (set(METADATA_LABELS) | {"cover"}) or check.verified:
            progress(PROGRESS_PAGE + PROGRESS_AUDIO, "Writing metadata")
            cover = None
            if "cover" in changes and page.artwork:
                try:
                    cover, cover_info = download_cover(session, page.artwork, folder, cancel=cancel, created=created)
                    sync = make_sync(None, cover_info, sync)
                except DownloadCancelled:
                    raise
                except Exception as e:
                    fail("cover art", e)
            check_cancel(cancel)
            try:
                write_tags(check.audio, check.audio.suffix, **page.tags(), cover=cover, sync=sync)
                log.info("  ✓ %s metadata updated", check.audio.name)
            except Exception as e:
                fail("metadata", e)

        scripts = [key for key in changes if key.startswith("funscript:")]
        start = PROGRESS_PAGE + PROGRESS_AUDIO + PROGRESS_COVER + PROGRESS_TAGGING

        for index, key in enumerate(scripts):
            check_cancel(cancel)
            progress(start + (1 - start) * index / len(scripts), "Downloading funscripts")
            name = key.split(":", 1)[1]
            kind = next(k for k, n in HAPTIC_TYPES.items() if n == name)
            path = folder / f"{stem}.{name}.funscript"
            part = path.with_name(path.name + ".part")
            part.unlink(missing_ok=True)
            url = (check.remote.get(key) or {}).get("url") or f"{BASE_URL}/haptic/{file_id}/{kind}"

            try:
                download(session, url, part, cancel=cancel, created=created)
                replace_file(part, path, backup=backup)
                log.info("  ✓ %s", path.name)
            except DownloadCancelled:
                raise
            except Exception as e:
                fail(f"{name} funscript", e)
            finally:
                part.unlink(missing_ok=True)
    except DownloadCancelled:
        log.info("  Update cancelled")
        raise

    progress(1.0, "Done")

    if failures:
        raise DownloadIncomplete(failures)

    log.info("  Updated.")
    return check


def playlist_id_from_url(url: str) -> str | None:
    match = re.search(
        rf"/playlist/({UUID_PATTERN})",
        urlparse(url).path,
    )
    return match.group(1) if match else None


def expand_playlist(
    session: requests.Session,
    playlist_id: str,
) -> list[str]:
    """
    Return the file page URLs of a playlist, in playlist order.

    The track list is rendered client-side from the JSON embedded in the
    page's <script id="sd-player-data">.
    """
    playlist_url = f"{BASE_URL}/playlist/{playlist_id}/show"
    log.info("Expanding playlist %s", playlist_url)

    response = fetch(session, playlist_url, timeout=60)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    script = soup.find("script", id="sd-player-data")

    if not script or not script.string:
        raise RuntimeError("Could not find playlist data (sd-player-data)")

    queue = json.loads(script.string).get("queue", [])

    file_urls = [
        f"{BASE_URL}/file/{item['file']['id']}"
        for item in queue
        if item.get("kind") == "file" and item.get("file", {}).get("id")
    ]

    log.info("  %d file(s)", len(file_urls))
    return file_urls


def series_id_from_url(url: str) -> str | None:
    match = re.search(
        rf"/serie/({UUID_PATTERN})",
        urlparse(url).path,
    )
    return match.group(1).lower() if match else None


class Series:
    def __init__(self, id: str, name: str, files: list[tuple[str, str]]):
        self.id = id
        self.name = name
        # (file id, title), in series order
        self.files = files


def fetch_series(
    session: requests.Session,
    series_id: str,
) -> Series:
    """Return a series' name and the files listed on its page."""
    response = fetch(session, f"{BASE_URL}/serie/{series_id}", timeout=60)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    h1 = soup.find("h1")
    files = []

    for link in soup.select("h3.card-title a.card-link"):
        match = re.search(rf"/file/({UUID_PATTERN})", link.get("href", ""))

        if match and match.group(1).lower() not in dict(files):
            files.append((match.group(1).lower(), link.get_text(" ", strip=True)))

    return Series(
        series_id,
        h1.get_text(" ", strip=True) if h1 else series_id,
        files,
    )


# A tag page lists 30 files per page; this caps a broken "next" chain.
MAX_TAG_PAGES = 500


def tag_slug_from_url(url: str) -> str | None:
    match = re.search(r"/tag/([^/?#]+)", urlparse(url).path)
    return match.group(1) if match else None


def fetch_tag(
    session: requests.Session,
    slug: str,
) -> Series:
    """
    Return a tag's name and every file listed under it (one variant each),
    following the page's "next" links (/tag/<slug>?page=N).
    """
    url = f"{BASE_URL}/tag/{slug}"
    name = slug
    files: dict[str, str] = {}
    seen = set()

    while url and url not in seen and len(seen) < MAX_TAG_PAGES:
        seen.add(url)
        response = fetch(session, url, timeout=60)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        if len(seen) == 1 and (h1 := soup.find("h1")):
            name = h1.get_text(" ", strip=True)

        for link in soup.select("h3.card-title a.card-link"):
            match = re.search(rf"/file/({UUID_PATTERN})", link.get("href", ""))

            if match:
                files.setdefault(match.group(1).lower(), link.get_text(" ", strip=True))

        next_link = soup.select_one('ul.pagination a[rel="next"][href]')
        url = absolute_url(url, next_link["href"]) if next_link else None

    return Series(slug, name, list(files.items()))


def fetch_variants(
    session: requests.Session,
    file_id: str,
) -> list[tuple[str, str]]:
    """
    Return (file id, variant name) of every variant of a file.

    A page without variant cards is its own only variant, named after
    its title.
    """
    response = fetch(session, f"{BASE_URL}/file/{file_id}", timeout=60)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    variants = extract_variants(soup)

    if variants:
        return variants

    h1 = soup.find("h1")
    return [(file_id, h1.get_text(" ", strip=True) if h1 else file_id)]


def fetch_metadata(
    session: requests.Session,
    file_id: str,
) -> dict:
    """
    Return what the web UI table shows for a file, from its page only
    (no throttled /play or /haptic request, nothing written to disk):
    title (plain, without variant), variant, artist, release date
    (ISO), duration (seconds) and artwork URL.
    """
    page = fetch_page(session, file_id)

    return {
        "title": page.title,
        "variant": page.variant,
        "artist": page.artist,
        "release_date": page.release_date,
        "duration": page.duration,
        "artwork": page.artwork,
    }


def file_id_from_url(url: str) -> str | None:
    match = re.search(
        rf"/file/({UUID_PATTERN})",
        urlparse(url).path,
    )
    return match.group(1).lower() if match else None


def variant_urls(
    session: requests.Session,
    url: str,
) -> list[str]:
    """
    Return the URLs of all variants of a file URL.

    If the variants can't be fetched, the URL itself is returned; its
    download then reports the problem.
    """
    file_id = file_id_from_url(url)

    if not file_id:
        return [url]

    try:
        variants = fetch_variants(session, file_id)
    except Exception as e:
        log.error("Could not fetch the variants of %s: %s", url, describe_error(e))
        log.debug("Variant failure details", exc_info=e)
        return [url]

    log.info("Variants of %s: %d", url, len(variants))
    return [f"{BASE_URL}/file/{variant_id}" for variant_id, _ in variants]


def find_audio(folder: Path) -> tuple[Path | None, bool]:
    """Return (audio file, whether it is the tagged copy) of a download folder."""
    raw = None

    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in set(AUDIO_MIME_TYPES.values()):
            continue

        if path.stem.endswith("_raw"):
            raw = raw or path
        else:
            return path, True

    return raw, False


def find_download(output_dir: Path, file_id: str) -> Path | None:
    """Return the tagged audio of a file in its `<title> [<uuid>]` folder."""
    if not output_dir.is_dir():
        return None

    for folder in sorted(output_dir.iterdir()):
        if folder.is_dir() and folder.name.lower().endswith(f"[{file_id}]"):
            audio, tagged = find_audio(folder)

            if tagged:
                return audio

    return None


def write_playlist(
    playlists_dir: Path,
    audio_dir: Path,
    name: str,
    file_ids: list[str],
    *,
    audio_path: str | None = None,
) -> Path:
    """
    Write <playlists_dir>/<name>.m3u8 with the downloaded files among
    file_ids, in that order.

    Each entry is audio_path + "/<title> [<uuid>]/<file>". audio_path is
    the audio folder as the player sees it, absolute or relative to the
    playlist; by default it is the relative path between the two folders
    here, which only fits when the player sees the same layout. Files that aren't downloaded (yet) are left out. Unlike
    downloads, the playlist is rewritten every time.
    """
    if audio_path is None:
        audio_path = Path(os.path.relpath(audio_dir, playlists_dir)).as_posix()

    path = playlists_dir / f"{safe_filename(name)}.m3u8"
    entries = [
        posixpath.join(audio_path, audio.relative_to(audio_dir).as_posix())
        for file_id in file_ids
        if (audio := find_download(audio_dir, file_id))
    ]

    playlists_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(["#EXTM3U", *entries]) + "\n", encoding="utf-8")
    tmp.replace(path)

    log.info("Playlist %s: %d of %d file(s)", path.name, len(entries), len(file_ids))
    return path


def resolve_urls(
    session: requests.Session,
    urls: list[str],
    *,
    all_variants: bool = False,
) -> tuple[list[str], list[str], list[tuple[str, list[str]]]]:
    """
    Replace playlist, series and tag URLs with the file URLs they contain.

    A series or tag expands to the files listed on its page(s) (one
    variant each); only series get a playlist.
    With all_variants, every file URL is then replaced by the URLs of all
    its variants.

    Returns (file URLs without duplicates, playlist/series/tag URLs that
    failed, [(series name, file ids)] for writing the series playlists).
    """
    file_urls = []
    failed = []
    series_members: list[tuple[str, list[str]]] = []

    for url in urls:
        playlist_id = playlist_id_from_url(url)
        series_id = series_id_from_url(url)
        tag_slug = tag_slug_from_url(url)

        if not playlist_id and not series_id and not tag_slug:
            file_urls.append(url)
            continue

        try:
            if playlist_id:
                file_urls.extend(expand_playlist(session, playlist_id))
            elif tag_slug:
                log.info("Expanding tag %s", url)
                tag = fetch_tag(session, tag_slug)
                log.info("  %s: %d file(s)", tag.name, len(tag.files))
                file_urls.extend(f"{BASE_URL}/file/{file_id}" for file_id, _ in tag.files)
            else:
                log.info("Expanding series %s", url)
                series = fetch_series(session, series_id)
                log.info("  %s: %d file(s)", series.name, len(series.files))
                members = [f"{BASE_URL}/file/{file_id}" for file_id, _ in series.files]
                series_members.append((series.name, members))
                file_urls.extend(members)
        except Exception as e:
            failed.append(url)
            log.error("ERROR: %s\n  %s", url, describe_error(e))
            log.debug("Playlist/series/tag failure details", exc_info=e)

    if all_variants:
        variants = {url: variant_urls(session, url) for url in dict.fromkeys(file_urls)}
        file_urls = [v for url in file_urls for v in variants[url]]
        series_members = [
            (name, [v for url in members for v in variants[url]])
            for name, members in series_members
        ]

    playlists = [
        (name, list(dict.fromkeys(file_id_from_url(url) for url in members)))
        for name, members in series_members
    ]

    return list(dict.fromkeys(file_urls)), failed, playlists


HELP_EPILOG = """\
output:
  Each file is saved to <output>/<title> [<uuid>]/ as <Stem>.<ext> (MP3 or
  M4A) plus every haptic funscript the page has
  (<Stem>.vibrator|buttplug|stroker.funscript). Title, artist, year, cover,
  the site's tags (as genres) and the description and instructions (as a
  Markdown comment) are embedded in the audio tags. Other audio formats
  can't be tagged: they are kept as <Stem>_raw.<ext> and count as failed.

existing files:
  Nothing is ever overwritten. Parts of a download that already exist (the
  audio, a funscript) are skipped and only missing parts are downloaded.
  Use --update to bring downloaded files up to date with the site instead.

playlists, series and tags:
  A playlist URL (/playlist/<uuid>) expands to the files it lists, a tag
  URL (/tag/<name>) to every file on all pages of the tag. A series
  URL (/serie/<uuid>) expands to the files on the series page and also
  writes <series name>.m3u8 into --playlists, listing the downloaded files
  in series order, for players such as VLC. If the player sees the files
  under other paths (another machine or container), set
  --playlist-audio-path to the audio folder as it sees it. Files listed
  more than once are downloaded once.

variants and albums:
  File names always include the variant (e.g. Title_ExtendedContract.mp3),
  so variants of one file never collide. A file with variants gets its
  plain title as the album tag, so all its variants group into one album.

authentication:
  Public files need no login. Protected files need your
  __Secure-shibbydex_session browser cookie (DevTools > Application >
  Cookies > https://shibbydex.com). Prefer the SHIBBYDEX_SESSION
  environment variable over --session-cookie, which can end up in your
  shell history.

rate limit:
  The site allows about 60 audio/funscript requests per minute (roughly
  15 files per minute). The downloader paces itself and waits when
  limited.
"""


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Download ShibbyDex audio, funscripts, "
            "artwork and metadata."
        ),
        epilog=HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "urls",
        nargs="*",
        help="ShibbyDex file, playlist, series or tag URLs",
    )

    parser.add_argument(
        "-i",
        "--input",
        type=Path,
        help=(
            "Text file containing one ShibbyDex file, playlist, "
            "series or tag URL per line (# comments and blank lines are ignored)"
        ),
    )

    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("./shibbydex"),
        help=(
            "Output directory "
            "(default: ./shibbydex)"
        ),
    )

    parser.add_argument(
        "--session-cookie",
        default=os.environ.get("SHIBBYDEX_SESSION"),
        help=(
            "Value of the __Secure-shibbydex_session browser cookie, "
            "needed for protected files. Defaults to the SHIBBYDEX_SESSION "
            "environment variable (preferred: keeps it out of shell history)."
        ),
    )

    parser.add_argument(
        "--append-variant-to-title",
        action="store_true",
        help=(
            'Append the current variant to the title tag, e.g. '
            '"Title - Extended (Contract)". Files without variants keep '
            'their title.'
        ),
    )

    parser.add_argument(
        "--update",
        action="store_true",
        help=(
            "Update files that are already downloaded: metadata and cover "
            "are rewritten in place, changed audio and funscripts are "
            "downloaded again. Without it, existing files are skipped."
        ),
    )

    parser.add_argument(
        "--backup",
        action="store_true",
        help=(
            "With --update, move audio and funscripts that are replaced to "
            "<name>.bak (then .bak1, .bak2, ...) instead of overwriting them"
        ),
    )

    parser.add_argument(
        "--all-variants",
        action="store_true",
        help=(
            "Download every variant of each file (e.g. F4A, F4M, "
            "Extended), not just the linked one"
        ),
    )

    parser.add_argument(
        "--playlists",
        type=Path,
        help=(
            "Where series playlists (.m3u8) are written "
            "(default: <output>/Playlists)"
        ),
    )

    parser.add_argument(
        "--playlist-audio-path",
        help=(
            "The output directory as the player sees it, used in the "
            "playlist entries: absolute, or relative to the playlists "
            "directory (default: the relative path from --playlists to "
            "--output)"
        ),
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Log HTTP details and tracebacks",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s",
    )
    # Keep third-party debug output (urllib3, PIL) out of --verbose.
    for name in ("urllib3", "PIL"):
        logging.getLogger(name).setLevel(logging.WARNING)

    urls = list(args.urls)

    if args.input:
        urls.extend(
            line.strip()
            for line in args.input.read_text(
                encoding="utf-8"
            ).splitlines()
            if (
                line.strip()
                and not line.lstrip().startswith("#")
            )
        )

    urls = list(dict.fromkeys(urls))

    if not urls:
        parser.error(
            "Provide URLs or --input FILE"
        )

    session = make_session(args.session_cookie)

    args.output.mkdir(
        parents=True,
        exist_ok=True,
    )

    urls, failed_playlists, series_playlists = resolve_urls(
        session,
        urls,
        all_variants=args.all_variants,
    )
    failed = len(failed_playlists)

    for url in urls:
        try:
            file_id = file_id_from_url(url)
            folder = find_folder(args.output, file_id) if file_id else None

            if args.update and folder and find_audio(folder)[1]:
                update_file(
                    session,
                    folder,
                    file_id,
                    append_variant=args.append_variant_to_title,
                    backup=args.backup,
                )
            else:
                process_url(
                    session,
                    url,
                    args.output,
                    append_variant=args.append_variant_to_title,
                )
        except Exception as e:
            failed += 1

            log.error("ERROR: %s\n  %s", url, describe_error(e))
            if not isinstance(e, DownloadIncomplete):
                log.debug("Failure details", exc_info=e)

    for name, file_ids in series_playlists:
        try:
            write_playlist(
                args.playlists or args.output / "Playlists",
                args.output,
                name,
                file_ids,
                audio_path=args.playlist_audio_path,
            )
        except Exception as e:
            failed += 1
            log.error("ERROR: playlist %s\n  %s", name, describe_error(e))

    log.info("")
    log.info("Processed: %d", len(urls) + len(failed_playlists))
    log.info("Failed:    %d", failed)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())