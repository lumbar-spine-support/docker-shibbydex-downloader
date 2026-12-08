#!/usr/bin/env python3
"""NiceGUI web interface for shibbydex_downloader."""

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path


DOWNLOADS_DIR = Path(os.environ.get("DOWNLOADS_DIR", "/downloads"))
PLAYLISTS_DIR = Path(os.environ.get("PLAYLISTS_DIR", "/playlists"))
# The downloads folder as the playlist player sees it, written into the playlists
# (absolute, or relative to the playlists folder).
PLAYLIST_AUDIO_PATH = os.environ.get("PLAYLIST_AUDIO_PATH") or None
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
PORT = int(os.environ.get("PORT", "8080"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
# When to run Fetch All on its own (cron syntax, container local time, set
# TZ to change it); empty or "off" disables it.
FETCH_ALL_SCHEDULE = os.environ.get("FETCH_ALL_SCHEDULE", "0 2 * * *").strip()
# HTTP Basic auth (the browser's own login prompt) for every route, enabled
# when AUTH_PASSWORD is set.
AUTH_USERNAME = os.environ.get("AUTH_USERNAME", "admin")
AUTH_PASSWORD = os.environ.get("AUTH_PASSWORD", "")
# Reverse proxy: the sub-path the UI is served under when the proxy strips it
# (e.g. /shibbydex; a proxy can send X-Forwarded-Prefix instead), and the
# proxy addresses whose X-Forwarded-For/-Proto headers are trusted.
ROOT_PATH = os.environ.get("ROOT_PATH", "").rstrip("/")
FORWARDED_ALLOW_IPS = os.environ.get("FORWARDED_ALLOW_IPS", "").strip()
ASSETS_DIR = Path(__file__).parent / "assets"
# Busts the browser cache when the icon changes.
ICON_VERSION = int((ASSETS_DIR / "icon.svg").stat().st_mtime)

TOKEN_FILE = CONFIG_DIR / "session"
STATE_FILE = CONFIG_DIR / "state.json"
STORAGE_SECRET_FILE = CONFIG_DIR / "storage_secret"

# NiceGUI reads this when it is imported; per-browser settings (dark mode)
# then survive container restarts.
os.environ.setdefault("NICEGUI_STORAGE_PATH", str(CONFIG_DIR / "nicegui"))

import mutagen  # noqa: E402
from fastapi import Request, Response  # noqa: E402
from mutagen.id3 import ID3  # noqa: E402
from mutagen.mp4 import MP4Cover, MP4Tags  # noqa: E402
from nicegui import app, background_tasks, run, ui  # noqa: E402

import shibbydex_downloader as sd  # noqa: E402


log = logging.getLogger("shibbydex.webui")

PROBE_INTERVAL = 30 * 60
LIBRARY_INTERVAL = 5

FOLDER_PATTERN = re.compile(rf"\[({sd.UUID_PATTERN})\]$")
FILE_URL_PATTERN = re.compile(rf"/file/({sd.UUID_PATTERN})")


def file_url(file_id: str) -> str:
    return f"{sd.BASE_URL}/file/{file_id}"


def format_error(exc: Exception) -> str:
    """Error text shown in the status tooltip."""
    if isinstance(exc, sd.DownloadIncomplete):
        return "Could not download:\n" + "\n".join(f"• {f}" for f in exc.failures)

    return sd.describe_error(exc)


def setup_logging():
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for name in ("urllib3", "PIL", "multipart"):
        logging.getLogger(name).setLevel(logging.WARNING)


class BasicAuthMiddleware:
    """Asks for HTTP Basic credentials on every HTTP and WebSocket request.

    Browsers cache the credentials for the origin and also send them with the
    WebSocket handshake, so the built-in login prompt is all the UI needs.
    """

    def __init__(self, app, username: str, password: str):
        self.app = app
        self.expected = (username.encode(), password.encode())

    def authorized(self, scope) -> bool:
        header = dict(scope.get("headers") or []).get(b"authorization", b"")
        scheme, _, value = header.partition(b" ")

        if scheme.lower() != b"basic":
            return False

        try:
            decoded = base64.b64decode(value.strip(), validate=True)
        except ValueError:  # includes binascii.Error
            return False

        username, sep, password = decoded.partition(b":")
        # Compare both, always, so timing doesn't tell which one was wrong.
        ok_user = secrets.compare_digest(username, self.expected[0])
        ok_password = secrets.compare_digest(password, self.expected[1])

        if sep and ok_user and ok_password:
            return True

        client = scope.get("client")
        log.warning("Failed login from %s", client[0] if client else "unknown")
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or self.authorized(scope):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"www-authenticate", b'Basic realm="ShibbyDex Downloader", charset="UTF-8"'),
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": b"Authentication required\n"})


def url_prefix(request: Request) -> str:
    """Path prefix the browser reaches the app under (reverse proxy)."""
    return request.headers.get("X-Forwarded-Prefix", "").rstrip("/") + request.scope.get("root_path", "")


def storage_secret() -> str:
    """Secret for NiceGUI's per-browser storage, kept in /config."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    if not STORAGE_SECRET_FILE.exists():
        fd = os.open(STORAGE_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(secrets.token_urlsafe(32))

    return STORAGE_SECRET_FILE.read_text(encoding="utf-8").strip()


# ----------------------------------------------------------------
# Persistent state (/config)
# ----------------------------------------------------------------


class Store:
    """Session token, settings and the queue of pending / failed URLs."""

    def __init__(self):
        self.lock = threading.Lock()
        # file id -> {"url", "status": "pending"|"error", "error",
        #             "meta": sd.fetch_metadata() result, once fetched}
        self.entries: dict[str, dict] = {}
        # file id -> {"changes": {part: description}, "verified": fingerprints
        #             confirmed by a check (sd.Check.verified), "checked": time,
        #             "error": why the last check or update failed}
        # for downloaded files, filled by Fetch (sd.check_file).
        self.updates: dict[str, dict] = {}
        self.settings: dict = {
            "append_variant": False,
            "all_variants": False,
            "backup_overwritten": False,
        }
        # series id -> {"name", "files": [file id, ...]}: the series playlists
        self.playlists: dict[str, dict] = {}
        # Files on disk that were removed from the list: hidden, and never
        # checked or updated again, until Scan or Add brings them back.
        self.removed: set[str] = set()

    def load(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)

        if STATE_FILE.exists():
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            self.entries = {entry["id"]: entry for entry in data.get("queue", [])}
            self.settings.update(data.get("settings", {}))
            self.playlists = data.get("playlists", {})
            self.updates = data.get("updates", {})
            self.removed = set(data.get("removed", []))

        log.info(
            "Downloads: %s, playlists: %s (audio path %s), config: %s, %d queued entr(ies)",
            DOWNLOADS_DIR,
            PLAYLISTS_DIR,
            PLAYLIST_AUDIO_PATH or "relative",
            CONFIG_DIR,
            len(self.entries),
        )

        if not TOKEN_FILE.exists() and os.environ.get("SHIBBYDEX_SESSION"):
            log.info("Seeding session token from SHIBBYDEX_SESSION")
            self.set_token(os.environ["SHIBBYDEX_SESSION"])

    def _save(self):
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "settings": self.settings,
                    "playlists": self.playlists,
                    "updates": self.updates,
                    "removed": sorted(self.removed),
                    "queue": list(self.entries.values()),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        tmp.replace(STATE_FILE)

    # Settings ---------------------------------------------------

    def set_setting(self, key: str, value):
        with self.lock:
            if self.settings.get(key) == value:
                return
            self.settings[key] = value
            self._save()
        log.info("Setting %s = %s", key, value)

    # Series playlists -------------------------------------------

    def add_to_playlist(self, series: sd.Series, file_ids: list[str]) -> dict:
        """Append file ids to a series playlist; returns a copy of it."""
        with self.lock:
            playlist = self.playlists.setdefault(series.id, {"name": series.name, "files": []})
            playlist["name"] = series.name
            playlist["files"] += [i for i in file_ids if i not in playlist["files"]]
            self._save()
            return {"name": playlist["name"], "files": list(playlist["files"])}

    def playlists_with(self, file_id: str) -> list[dict]:
        with self.lock:
            return [
                {"name": p["name"], "files": list(p["files"])}
                for p in self.playlists.values()
                if file_id in p["files"]
            ]

    # Token ------------------------------------------------------

    def token(self) -> str | None:
        try:
            return TOKEN_FILE.read_text(encoding="utf-8").strip() or None
        except FileNotFoundError:
            return None

    def set_token(self, token: str | None):
        if not token:
            TOKEN_FILE.unlink(missing_ok=True)
            log.info("Session token removed")
            return

        # Never log the value itself.
        log.info("Session token saved (%d characters)", len(token))

        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
        os.chmod(TOKEN_FILE, 0o600)

    # Queue ------------------------------------------------------

    def add(self, file_id: str):
        """Queue a file; a download only fetches its files that are missing."""
        with self.lock:
            # Re-adding moves the entry to the end of the queue.
            old = self.entries.pop(file_id, None) or {}
            self.removed.discard(file_id)
            self.entries[file_id] = {
                "id": file_id,
                "url": file_url(file_id),
                "status": "pending",
                "error": None,
                "meta": old.get("meta"),
            }
            self._save()
        log.info("Queued %s", file_url(file_id))

    def remove(self, file_id: str):
        with self.lock:
            if self.entries.pop(file_id, None):
                self._save()
                log.info("Removed %s from the list", file_id)

    # Remove / restore --------------------------------------------

    def remove_from_list(self, file_ids: list[str], on_disk: set[str]):
        """
        Remove files from the list: queue entries and update checks are
        dropped, and files on disk (on_disk) are hidden. Nothing on disk
        is touched.
        """
        with self.lock:
            for file_id in file_ids:
                self.entries.pop(file_id, None)
                self.updates.pop(file_id, None)
                if file_id in on_disk:
                    self.removed.add(file_id)
            self._save()
        log.info("Removed %d file(s) from the list (%d on disk, kept there)",
                 len(file_ids), len(on_disk & set(file_ids)))

    def restore(self, file_ids: list[str] | None = None) -> int:
        """Show removed files again (all of them by default); returns how many."""
        with self.lock:
            restored = self.removed if file_ids is None else self.removed & set(file_ids)
            count = len(restored)
            if count:
                self.removed -= set(restored)
                self._save()
        if count:
            log.info("Restored %d removed file(s)", count)
        return count

    def is_removed(self, file_id: str) -> bool:
        with self.lock:
            return file_id in self.removed

    def removed_ids(self) -> set[str]:
        with self.lock:
            return set(self.removed)

    def set_error(self, file_id: str, error: str):
        with self.lock:
            if file_id in self.entries:
                self.entries[file_id].update(status="error", error=error)
                self._save()

    def set_meta(self, file_id: str, meta: dict):
        with self.lock:
            if file_id in self.entries:
                self.entries[file_id]["meta"] = meta
                self._save()

    def without_meta(self) -> list[str]:
        """Queued files without metadata that aren't on disk (those show their tags)."""
        with self.lock:
            return [
                i for i, e in self.entries.items()
                if not e.get("meta") and i not in library.items
            ]

    # Updates ----------------------------------------------------

    def set_check(self, file_id: str, check: sd.Check):
        """
        Store a check result. Parts the check didn't compare (a quick
        check skips audio and funscript contents) keep their earlier
        verdict.
        """
        with self.lock:
            old = self.updates.get(file_id) or {}
            changes = {
                key: value
                for key, value in (old.get("changes") or {}).items()
                if key not in check.checked
            }
            changes.update(check.changes)
            self.updates[file_id] = {
                "changes": changes,
                "verified": {**(old.get("verified") or {}), **check.verified},
                "checked": time.time(),
                "error": None,
            }
            self._save()

    def set_updated(self, file_id: str):
        with self.lock:
            entry = self.updates.setdefault(file_id, {})
            entry.update(changes={}, error=None, checked=time.time())
            self._save()

    def set_update_error(self, file_id: str, error: str):
        with self.lock:
            self.updates.setdefault(file_id, {"changes": {}})["error"] = error
            self._save()

    def known(self, file_id: str) -> dict:
        with self.lock:
            return dict((self.updates.get(file_id) or {}).get("verified") or {})

    def updatable(self) -> list[str]:
        """Downloaded files with available updates."""
        with self.lock:
            return [
                file_id
                for file_id, entry in self.updates.items()
                if entry.get("changes")
                and file_id not in self.removed
                and (item := library.items.get(file_id))
                and item.tagged
            ]

    def update_info(self, file_id: str) -> dict:
        with self.lock:
            entry = self.updates.get(file_id) or {}
            return {"changes": dict(entry.get("changes") or {}), "error": entry.get("error")}

    def next_pending(self) -> dict | None:
        with self.lock:
            return next(
                (dict(e) for e in self.entries.values() if e["status"] == "pending"),
                None,
            )

    def snapshot(self) -> list[dict]:
        with self.lock:
            return [dict(e) for e in self.entries.values()]


store = Store()


# ----------------------------------------------------------------
# Downloads folder
# ----------------------------------------------------------------


@dataclass
class LibraryItem:
    id: str
    folder: Path
    audio: Path | None = None
    tagged: bool = False
    title: str = ""
    artist: str = ""
    year: str = ""
    duration: float | None = None
    has_cover: bool = False
    mtime: float = 0.0


def read_tags(item: LibraryItem):
    audio = mutagen.File(item.audio)

    if audio is None:
        return

    if audio.info:
        item.duration = audio.info.length

    tags = audio.tags

    if isinstance(tags, ID3):
        item.title = str(tags.get("TIT2") or "") or item.title
        item.artist = ", ".join(tags["TPE1"].text) if "TPE1" in tags else ""
        item.year = str(tags.get("TDRC") or "")[:4]
        item.has_cover = bool(tags.getall("APIC"))
    elif isinstance(tags, MP4Tags):
        item.title = (tags.get("\xa9nam") or [""])[0] or item.title
        item.artist = ", ".join(tags.get("\xa9ART") or [])
        item.year = (tags.get("\xa9day") or [""])[0][:4]
        item.has_cover = bool(tags.get("covr"))


def read_cover(path: Path) -> tuple[bytes, str] | None:
    audio = mutagen.File(path)
    tags = audio.tags if audio else None

    if isinstance(tags, ID3):
        pictures = tags.getall("APIC")
        if pictures:
            return pictures[0].data, pictures[0].mime or "image/png"
    elif isinstance(tags, MP4Tags) and tags.get("covr"):
        cover = tags["covr"][0]
        mime = "image/png" if cover.imageformat == MP4Cover.FORMAT_PNG else "image/jpeg"
        return bytes(cover), mime

    return None


class Library:
    def __init__(self):
        self.items: dict[str, LibraryItem] = {}
        self.dirty = threading.Event()
        self.dirty.set()

    def scan(self):
        self.dirty.clear()
        items = {}

        if DOWNLOADS_DIR.is_dir():
            for folder in DOWNLOADS_DIR.iterdir():
                match = FOLDER_PATTERN.search(folder.name)

                if not folder.is_dir() or not match:
                    continue

                file_id = match.group(1).lower()
                audio, tagged = sd.find_audio(folder)
                mtime = audio.stat().st_mtime if audio else 0.0

                cached = self.items.get(file_id)
                if cached and cached.audio == audio and cached.mtime == mtime:
                    items[file_id] = cached
                    continue

                item = LibraryItem(
                    id=file_id,
                    folder=folder,
                    audio=audio,
                    tagged=tagged,
                    mtime=mtime,
                    title=FOLDER_PATTERN.sub("", folder.name).strip(),
                )

                # Untagged (raw) audio may still be downloading.
                if audio and tagged:
                    try:
                        read_tags(item)
                    except Exception:
                        log.exception("Could not read tags of %s", audio)

                items[file_id] = item

        self.items = items


library = Library()


# ----------------------------------------------------------------
# Leftovers of the former redownload feature, which moved a file's folder
# to .redownload-<uuid> while downloading it again: restored at startup.
# ----------------------------------------------------------------


def restore_leftover_backups():
    if not DOWNLOADS_DIR.is_dir():
        return

    for backup in DOWNLOADS_DIR.glob(".redownload-*"):
        try:
            for folder in sd.find_folders(DOWNLOADS_DIR, backup.name.removeprefix(".redownload-")):
                shutil.rmtree(folder)
            for folder in backup.iterdir():
                folder.rename(DOWNLOADS_DIR / folder.name)
            backup.rmdir()
            log.info("Restored the interrupted redownload %s", backup.name)
        except Exception:
            log.exception("Could not restore %s", backup)


# ----------------------------------------------------------------
# Session probe
# ----------------------------------------------------------------


@dataclass
class AuthStatus:
    state: str = "unknown"  # none | valid | invalid | unknown | checking
    checked: float | None = None


auth = AuthStatus()


def probe():
    token = store.token()

    if not token:
        auth.state = "none"
    else:
        auth.state = "checking"
        result = sd.probe_session(sd.make_session(token))
        auth.state = {True: "valid", False: "invalid", None: "unknown"}[result]

    log.info("Token status: %s", auth.state)

    auth.checked = time.time()


# ----------------------------------------------------------------
# Jobs: download, fetch and update run one at a time, in a thread each.
# ----------------------------------------------------------------


@dataclass
class Job:
    name = "job"

    running: bool = False
    # The file being processed, its progress (0..1) and stage, for its row.
    current_id: str | None = None
    progress: float = 0.0
    stage: str = ""
    done: int = 0
    total: int = 0
    failed: int = 0
    cancel: threading.Event = field(default_factory=threading.Event)

    def start(self, *args) -> bool:
        with JOB_LOCK:
            if busy():
                return False
            self.running = True

        self.cancel.clear()
        self.done = self.total = self.failed = 0
        threading.Thread(target=self._thread, args=args, daemon=True).start()
        return True

    def stop(self):
        log.info("Cancel requested (%s)", self.name)
        self.cancel.set()

    def _on_progress(self, fraction: float, stage: str):
        self.progress = fraction
        self.stage = stage

    def _thread(self, *args):
        try:
            self._run(*args)
        except Exception:
            log.exception("%s crashed", self.name.capitalize())
        finally:
            self.current_id = None
            self.running = False
            library.dirty.set()

    def _run(self, *args):
        raise NotImplementedError


JOB_LOCK = threading.Lock()


class Downloader(Job):
    """Downloads the pending entries, in order."""

    name = "download"

    def _run(self):
        log.info("Download run started")
        session = sd.make_session(store.token())
        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

        while not self.cancel.is_set():
            entry = store.next_pending()

            if not entry:
                break

            self.current_id = entry["id"]
            self.progress = 0.0
            self.stage = "Starting"

            try:
                sd.process_url(
                    session,
                    entry["url"],
                    DOWNLOADS_DIR,
                    progress=self._on_progress,
                    cancel=self.cancel,
                    append_variant=store.settings["append_variant"],
                )
                store.remove(entry["id"])
                write_playlists(store.playlists_with(entry["id"]))
                self.done += 1
            except sd.DownloadCancelled:
                # The entry stays pending.
                log.info("Cancelled %s, it stays pending", entry["url"])
                break
            except Exception as e:
                self.failed += 1
                if isinstance(e, sd.DownloadIncomplete):
                    log.error("FAILED %s: %s", entry["url"], e)
                else:
                    log.exception("FAILED %s", entry["url"])
                store.set_error(entry["id"], format_error(e))
            finally:
                library.dirty.set()

        log.info(
            "Download run finished: %d downloaded, %d failed%s",
            self.done,
            self.failed,
            " (cancelled)" if self.cancel.is_set() else "",
        )


class Fetcher(Job):
    """
    Fetches the page metadata of queued entries and checks downloaded
    files for updates (sd.check_file), without downloading anything.
    A full fetch ("Fetch All") also compares the audio and funscripts,
    which goes through the site's rate limit.
    """

    name = "fetch"
    full: bool = False

    def _run(self, full: bool):
        self.full = full
        file_ids = store.without_meta()
        removed = store.removed_ids()
        downloaded = sorted(
            (item for item in library.items.values() if item.tagged and item.id not in removed),
            key=lambda item: item.title.lower(),
        )
        self.total = len(file_ids) + len(downloaded)
        log.info(
            "%s started: %d queued, %d downloaded file(s)",
            "Fetch All" if full else "Fetch",
            len(file_ids),
            len(downloaded),
        )
        session = sd.make_session(store.token())
        updates = 0

        for file_id in file_ids:
            if self.cancel.is_set():
                break
            self.current_id = file_id
            try:
                store.set_meta(file_id, sd.fetch_metadata(session, file_id))
            except Exception as e:
                self.failed += 1
                log.error("Could not fetch metadata of %s: %s", file_url(file_id), sd.describe_error(e))
                log.debug("Metadata failure details", exc_info=e)
            self.done += 1

        for item in downloaded:
            if self.cancel.is_set():
                break
            self.current_id = item.id
            self.stage = "Checking for updates"
            try:
                with sd.progress_reporter(self._on_progress):
                    check = sd.check_file(
                        session,
                        item.folder,
                        item.id,
                        full=full,
                        append_variant=store.settings["append_variant"],
                        known=store.known(item.id),
                        cancel=self.cancel,
                    )
                store.set_check(item.id, check)
                updates += bool(store.update_info(item.id)["changes"])
            except sd.DownloadCancelled:
                break
            except Exception as e:
                self.failed += 1
                log.error("Could not check %s: %s", file_url(item.id), sd.describe_error(e))
                log.debug("Check failure details", exc_info=e)
                store.set_update_error(item.id, f"Update check failed: {sd.describe_error(e)}")
            self.done += 1

        log.info(
            "%s finished: %d of %d, %d with updates, %d failed%s",
            "Fetch All" if full else "Fetch",
            self.done,
            self.total,
            updates,
            self.failed,
            " (cancelled)" if self.cancel.is_set() else "",
        )


class Updater(Job):
    """Updates the downloaded files that Fetch found updates for."""

    name = "update"

    def _run(self):
        file_ids = store.updatable()
        self.total = len(file_ids)
        log.info("Update run started: %d file(s)", self.total)
        session = sd.make_session(store.token())

        for file_id in file_ids:
            if self.cancel.is_set():
                break

            item = library.items.get(file_id)
            if not item:
                continue

            self.current_id = file_id
            self.progress = 0.0
            self.stage = "Starting"

            try:
                sd.update_file(
                    session,
                    item.folder,
                    file_id,
                    append_variant=store.settings["append_variant"],
                    backup=store.settings["backup_overwritten"],
                    known=store.known(file_id),
                    progress=self._on_progress,
                    cancel=self.cancel,
                )
                store.set_updated(file_id)
                self.done += 1
            except sd.DownloadCancelled:
                log.info("Update of %s cancelled", file_url(file_id))
                break
            except Exception as e:
                self.failed += 1
                if isinstance(e, sd.DownloadIncomplete):
                    log.error("Update FAILED %s: %s", file_url(file_id), e)
                else:
                    log.exception("Update FAILED %s", file_url(file_id))
                store.set_update_error(file_id, format_error(e).replace("Could not download", "Could not update"))
            finally:
                library.dirty.set()

        log.info(
            "Update run finished: %d updated, %d failed%s",
            self.done,
            self.failed,
            " (cancelled)" if self.cancel.is_set() else "",
        )


downloader = Downloader()
fetcher = Fetcher()
updater = Updater()
JOBS = (downloader, fetcher, updater)


def busy() -> bool:
    return any(job.running for job in JOBS)


def active_job() -> Job | None:
    return next((job for job in JOBS if job.running), None)


def write_playlists(playlists: list[dict]):
    """Rewrite series playlists; a failure is logged, not raised."""
    for playlist in playlists:
        try:
            sd.write_playlist(
                PLAYLISTS_DIR,
                DOWNLOADS_DIR,
                playlist["name"],
                playlist["files"],
                audio_path=PLAYLIST_AUDIO_PATH,
            )
        except Exception:
            log.exception("Could not write playlist %s", playlist["name"])


# ----------------------------------------------------------------
# Schedule (cron syntax)
# ----------------------------------------------------------------


CRON_MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}


class Cron:
    """
    A five-field cron expression (minute hour day-of-month month
    day-of-week) with *, lists, ranges, steps and the @daily-style macros.
    As in cron, a restricted day-of-month and day-of-week match either.
    """

    FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))

    def __init__(self, expression: str):
        self.expression = expression
        fields = CRON_MACROS.get(expression.lower(), expression).split()

        if len(fields) != 5:
            raise ValueError(f"expected 5 fields, got {len(fields)}")

        sets = [self._parse(f, low, high) for f, (low, high) in zip(fields, self.FIELDS)]
        self.minutes, self.hours, self.days, self.months, weekdays = sets
        # 0 and 7 are both Sunday; Python's weekday() has Monday = 0.
        self.weekdays = {(d - 1) % 7 for d in weekdays}
        self.any_day = fields[2] == "*"
        self.any_weekday = fields[4] == "*"

    @staticmethod
    def _parse(field: str, low: int, high: int) -> set[int]:
        values = set()

        for part in field.split(","):
            range_part, _, step = part.partition("/")
            step = int(step) if step else 1

            if range_part == "*":
                start, end = low, high
            elif "-" in range_part:
                start, end = (int(x) for x in range_part.split("-", 1))
            else:
                start = int(range_part)
                end = high if step > 1 else start

            if not (low <= start <= end <= high) or step < 1:
                raise ValueError(f"{part!r} is out of range {low}-{high}")

            values.update(range(start, end + 1, step))

        return values

    def day_matches(self, when: datetime) -> bool:
        if when.month not in self.months:
            return False

        day = when.day in self.days
        weekday = when.weekday() in self.weekdays

        if self.any_day or self.any_weekday:
            return day and weekday
        return day or weekday

    def matches(self, when: datetime) -> bool:
        return when.minute in self.minutes and when.hour in self.hours and self.day_matches(when)

    def next_after(self, when: datetime) -> datetime | None:
        """The first matching minute after when (None if there is none)."""
        start = when.replace(second=0, microsecond=0) + timedelta(minutes=1)
        day = start.replace(hour=0, minute=0)

        # Leap days repeat every 4 years (8 across a skipped century leap day).
        for _ in range(366 * 8):
            if self.day_matches(day):
                for hour in sorted(self.hours):
                    for minute in sorted(self.minutes):
                        candidate = day.replace(hour=hour, minute=minute)
                        if candidate >= start:
                            return candidate
            day += timedelta(days=1)

        return None


def load_schedule() -> Cron | None:
    if FETCH_ALL_SCHEDULE.lower() in {"", "off", "none", "disabled"}:
        log.info("Automatic Fetch All is off")
        return None

    try:
        cron = Cron(FETCH_ALL_SCHEDULE)
    except ValueError as e:
        log.error("FETCH_ALL_SCHEDULE %r is invalid (%s); automatic Fetch All is off", FETCH_ALL_SCHEDULE, e)
        return None

    log.info("Automatic Fetch All: %s (next %s)", cron.expression, cron.next_after(datetime.now()))
    return cron


schedule: Cron | None = None


async def schedule_loop():
    last = None

    while True:
        now = datetime.now().replace(second=0, microsecond=0)

        if schedule and now != last and schedule.matches(now):
            last = now
            if fetcher.start(True):
                log.info("Scheduled Fetch All started")
            else:
                log.warning("Scheduled Fetch All skipped: another job is running")

        await asyncio.sleep(20)


# ----------------------------------------------------------------
# Background tasks and routes
# ----------------------------------------------------------------


def scan_summary() -> tuple[int, int]:
    """(file folders in the downloads folder, how many of them are removed from the list)"""
    on_disk = set(library.items)
    return len(on_disk), len(on_disk & store.removed_ids())


async def library_loop():
    last_scan = 0.0

    while True:
        if library.dirty.is_set() or time.monotonic() - last_scan > LIBRARY_INTERVAL:
            try:
                await run.io_bound(library.scan)
                if not last_scan:
                    found, removed = scan_summary()
                    log.info("Scanned %s: %d file(s), %d of them removed from the list", DOWNLOADS_DIR, found, removed)
            except Exception:
                log.exception("Library scan failed")
            last_scan = time.monotonic()

        await asyncio.sleep(0.5)


async def probe_loop():
    while True:
        await run.io_bound(probe)
        await asyncio.sleep(PROBE_INTERVAL)


@app.on_startup
def startup():
    global schedule
    store.load()
    restore_leftover_backups()
    schedule = load_schedule()
    background_tasks.create(library_loop(), name="library")
    background_tasks.create(probe_loop(), name="probe")
    background_tasks.create(schedule_loop(), name="schedule")


@app.get("/cover/{file_id}")
def cover(file_id: str):
    item = library.items.get(file_id)

    if not item or not item.has_cover:
        return Response(status_code=404)

    result = read_cover(item.audio)

    if not result:
        return Response(status_code=404)

    data, mime = result
    return Response(
        data,
        media_type=mime,
        headers={"Cache-Control": "max-age=86400"},
    )


app.add_static_files("/assets", ASSETS_DIR)

if AUTH_PASSWORD:
    app.add_middleware(BasicAuthMiddleware, username=AUTH_USERNAME, password=AUTH_PASSWORD)


# ----------------------------------------------------------------
# Table rows
# ----------------------------------------------------------------


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    s = round(seconds)
    h, m = divmod(s // 60, 60)
    return f"{h}:{m:02}:{s % 60:02}" if h else f"{m}:{s % 60:02}"


def meta_row(entry: dict) -> dict:
    """Row of a queued file that isn't on disk, from its fetched metadata."""
    meta = entry.get("meta") or {}
    title = meta.get("title") or entry["url"]

    # Same title as the tag the download would write.
    if meta.get("variant") and store.settings["append_variant"]:
        title = f"{title} - {meta['variant']}"

    return {
        "id": entry["id"],
        "cover": meta.get("artwork") or "",
        "title": title,
        "artist": meta.get("artist") or "",
        "year": (meta.get("release_date") or "")[:4],
        "duration": meta.get("duration"),
        "filename": "",
        "url": entry["url"],
    }


def update_tooltip(info: dict) -> str | None:
    lines = []
    if info["changes"]:
        lines.append("Update available:")
        lines += [f"• {change}" for change in info["changes"].values()]
    if info["error"]:
        lines.append(info["error"])
    return "\n".join(lines) or None


def build_rows(prefix: str = "") -> list[dict]:
    rows = {}
    locked = busy()
    job = active_job()

    removed = store.removed_ids()

    for item in library.items.values():
        if item.id in removed:
            continue

        if item.tagged:
            info = store.update_info(item.id)
            status = "update" if info["changes"] else "downloaded"
            error = update_tooltip(info)
        elif item.audio:
            status, error = "error", "Metadata missing: the audio could not be tagged"
        else:
            status, error = "error", "Incomplete download: no audio file"

        rows[item.id] = {
            "id": item.id,
            "cover": f"{prefix}/cover/{item.id}?v={int(item.mtime)}" if item.has_cover else "",
            "title": item.title,
            "artist": item.artist,
            "year": item.year,
            "duration": item.duration,
            "filename": item.audio.name if item.audio else "",
            "url": file_url(item.id),
            "status": status,
            "error": error,
            "queued": False,
        }

    for entry in store.snapshot():
        row = rows.get(entry["id"]) or meta_row(entry)
        row.update(
            status=entry["status"],
            error=entry["error"],
            queued=True,
        )
        rows[entry["id"]] = row

    for row in rows.values():
        # Fetch shows its progress in the summary instead.
        active = job is not None and job is not fetcher and row["id"] == job.current_id
        row["progress"] = round(job.progress, 2) if active else None
        row["stage"] = job.stage if active else ""
        row["locked"] = locked
        row["duration_text"] = format_duration(row["duration"])

    order = {"pending": 0, "error": 1, "update": 2, "downloaded": 3}
    return sorted(
        rows.values(),
        key=lambda r: (order[r["status"]], (r["title"] or "").lower()),
    )


# Quasar breakpoints: xs < 600 px (phones), sm 600-1023 px, md >= 1024 px.
# Phones get one "info" column (cover next to title / artist / duration and
# status) instead of the separate columns; sm hides only the filename.
PHONE = {"classes": "xs", "headerClasses": "xs"}
NOT_PHONE = {"classes": "gt-xs", "headerClasses": "gt-xs"}
WIDE = {"classes": "gt-sm", "headerClasses": "gt-sm"}

COLUMNS = [
    {"name": "info", "label": "Title", "field": "title", "align": "left", "sortable": True, **PHONE},
    {"name": "cover", "label": "", "field": "cover", "align": "left", "style": "width: 72px", **NOT_PHONE},
    {"name": "artist", "label": "Artist", "field": "artist", "align": "left", "sortable": True, **NOT_PHONE},
    {"name": "title", "label": "Title", "field": "title", "align": "left", "sortable": True, **NOT_PHONE},
    {"name": "year", "label": "Year", "field": "year", "align": "left", "sortable": True, **NOT_PHONE},
    {
        "name": "duration",
        "label": "Duration",
        "field": "duration",
        "align": "right",
        "sortable": True,
        ":format": "(v, row) => row.duration_text",
        **NOT_PHONE,
    },
    {"name": "filename", "label": "Filename", "field": "filename", "align": "left", "sortable": True, **WIDE},
    {"name": "status", "label": "Status", "field": "status", "align": "left", "sortable": True, **NOT_PHONE},
    {"name": "actions", "label": "", "field": "id", "align": "right"},
]

# Fixed-size box; contain keeps non-square covers whole instead of cropping.
COVER = r"""
<div class="cover-box rounded-borders" :style="{width: SIZE, height: SIZE}">
  <img v-if="props.row.cover" :src="props.row.cover" loading="lazy" />
  <q-icon v-else name="music_note" size="sm" color="grey-6" />
</div>
"""

TITLE_LINK = r"""<a :href="props.row.url" target="_blank" rel="noopener" class="text-primary"
   style="text-decoration: none; word-break: break-word">{{ props.row.title }}</a>"""

PROGRESS = r"""
<q-linear-progress :value="props.row.progress" size="22px" rounded color="primary" track-color="blue-1">
  <div class="absolute-full flex flex-center">
    <q-badge color="white" text-color="primary"
             :label="Math.round(props.row.progress * 100) + '% · ' + props.row.stage" />
  </div>
</q-linear-progress>
"""

STATUS_BADGE = r"""
<q-badge :color="{downloaded: 'positive', error: 'negative', pending: 'primary', update: 'warning'}[props.row.status]"
         :label="props.row.status === 'update' ? 'Update available' : props.row.status"
         class="text-capitalize">
  <q-icon v-if="props.row.status === 'downloaded' && props.row.error" name="warning" class="q-ml-xs" />
  <q-tooltip v-if="props.row.error" style="white-space: pre-line; font-size: 0.85rem">{{ props.row.error }}</q-tooltip>
</q-badge>
"""

INFO_SLOT = rf"""
<q-td :props="props">
  <div class="row no-wrap items-start" style="gap: 12px">
    {COVER.replace("SIZE", "'64px'")}
    <div class="col" style="min-width: 0">
      <div class="text-body2">{TITLE_LINK}</div>
      <div class="text-caption text-grey-7 ellipsis">{{{{ props.row.artist }}}}</div>
      <div class="row items-center text-caption text-grey-7" style="gap: 8px">
        <span v-if="props.row.duration_text">{{{{ props.row.duration_text }}}}</span>
        <template v-if="props.row.progress === null">{STATUS_BADGE}</template>
      </div>
      <div v-if="props.row.progress !== null" class="q-mt-xs">{PROGRESS}</div>
    </div>
  </div>
</q-td>
"""

COVER_SLOT = rf"""
<q-td :props="props">{COVER.replace("SIZE", "'56px'")}</q-td>
"""

TITLE_SLOT = rf"""
<q-td :props="props">{TITLE_LINK}</q-td>
"""

STATUS_SLOT = rf"""
<q-td :props="props">
  <div v-if="props.row.progress !== null" style="min-width: 200px">{PROGRESS}</div>
  <template v-else>{STATUS_BADGE}</template>
</q-td>
"""

TABLE_CSS = """
.cover-box {
  flex: none;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(127, 127, 127, 0.15);
}
.cover-box img { width: 100%; height: 100%; object-fit: contain; display: block; }
.q-table th { white-space: nowrap; vertical-align: middle; }
"""

ACTIONS_SLOT = r"""
<q-td :props="props" style="white-space: nowrap">
  <q-btn v-if="props.row.status === 'error'" flat dense round icon="replay" size="sm"
         :disable="props.row.locked" @click="() => $parent.$emit('retry', props.row)">
    <q-tooltip>Retry</q-tooltip>
  </q-btn>
  <q-btn v-if="props.row.queued && props.row.progress === null" flat dense round icon="close" size="sm"
         :disable="props.row.locked" @click="() => $parent.$emit('remove', props.row)">
    <q-tooltip>Remove from list</q-tooltip>
  </q-btn>
</q-td>
"""

AUTH_CHIPS = {
    "valid": ("Token valid", "positive", "verified_user"),
    "invalid": ("Token invalid", "negative", "gpp_bad"),
    "none": ("No token", "grey-7", "no_encryption"),
    "unknown": ("Token status unknown", "warning", "help"),
    "checking": ("Checking token…", "grey-7", "hourglass_empty"),
}


# ----------------------------------------------------------------
# Page
# ----------------------------------------------------------------


def is_downloaded(file_id: str) -> bool:
    item = library.items.get(file_id)
    return bool(item and item.tagged)


def parse_urls(text: str) -> tuple[list[str], list[str]]:
    """Return (file, playlist, series or tag URLs, invalid lines)."""
    urls, invalid = [], []

    for line in text.splitlines():
        line = line.strip()

        if not line or line.startswith("#"):
            continue

        if (
            FILE_URL_PATTERN.search(line)
            or sd.playlist_id_from_url(line)
            or sd.series_id_from_url(line)
            or sd.tag_slug_from_url(line)
        ):
            urls.append(line)
        else:
            invalid.append(line)

    return urls, invalid


@ui.page("/")
def index(request: Request):
    prefix = url_prefix(request)
    ui.colors(primary="#1976d2")
    dark = ui.dark_mode(app.storage.user.get("dark", True))

    # Dialogs ----------------------------------------------------

    with ui.dialog() as token_dialog, ui.card().classes("w-[32rem] max-w-full"):
        ui.label("Set session token").classes("text-h6")
        ui.markdown(
            "Paste the value of the `__Secure-shibbydex_session` cookie "
            "from a logged-in browser (DevTools → Application → Cookies)."
        )
        token_input = ui.input(
            "Session cookie",
            password=True,
            password_toggle_button=True,
        ).classes("w-full").props("autocomplete=off")

        async def save_token():
            store.set_token(token_input.value.strip() or None)
            token_input.value = ""
            token_dialog.close()
            await run.io_bound(probe)
            label, _, _ = AUTH_CHIPS[auth.state]
            ui.notify(label, type="positive" if auth.state == "valid" else "warning")

        async def clear_token():
            store.set_token(None)
            token_input.value = ""
            token_dialog.close()
            await run.io_bound(probe)

        with ui.row().classes("w-full justify-end"):
            ui.button("Remove token", on_click=clear_token).props("flat color=negative")
            ui.button("Cancel", on_click=token_dialog.close).props("flat")
            ui.button("Save", on_click=save_token)

    with ui.dialog() as add_dialog, ui.card().classes("w-[40rem] max-w-full"):
        ui.label("Add downloads").classes("text-h6")
        ui.label("One ShibbyDex file, playlist, series or tag URL per line.")
        urls_input = ui.textarea(
            placeholder=(
                "https://shibbydex.com/file/…\nhttps://shibbydex.com/playlist/…\n"
                "https://shibbydex.com/serie/…\nhttps://shibbydex.com/tag/…"
            ),
        ).classes("w-full").props("autogrow outlined autofocus")

        async def add_urls():
            urls, invalid = parse_urls(urls_input.value or "")

            if invalid:
                ui.notify(f"Not a ShibbyDex file/playlist/series/tag URL: {invalid[0]}", type="negative")
                return

            if not urls:
                return

            series_urls = [url for url in urls if sd.series_id_from_url(url)]
            other_urls = [url for url in urls if url not in series_urls]

            add_button.props("loading")
            log.info("Adding %d URL(s): %s", len(urls), urls)
            session = sd.make_session(store.token())
            file_urls, failed, _ = await run.io_bound(
                lambda: sd.resolve_urls(
                    session,
                    other_urls,
                    all_variants=store.settings["all_variants"],
                )
            )

            series_list = []
            for url in series_urls:
                try:
                    series = await run.io_bound(sd.fetch_series, session, sd.series_id_from_url(url))
                    series_list.append(series)
                except Exception as e:
                    log.error("Could not load series %s: %s", url, sd.describe_error(e))
                    failed.append(url)

            add_button.props(remove="loading")

            # Download only fetches new files; downloaded ones are Update's job.
            # Adding a downloaded file that was removed from the list shows it again.
            file_ids = list(dict.fromkeys(FILE_URL_PATTERN.search(url).group(1).lower() for url in file_urls))
            new_ids = [i for i in file_ids if not is_downloaded(i)]
            for file_id in new_ids:
                store.add(file_id)
            store.restore(file_ids)

            urls_input.value = ""
            add_dialog.close()

            if other_urls:
                ui.notify(f"Added {len(new_ids)} file(s)", type="info")
            if len(new_ids) < len(file_ids):
                ui.notify(
                    f"{len(file_ids) - len(new_ids)} file(s) already downloaded: "
                    "use Fetch and Update to bring them up to date",
                    type="info",
                )

            for url in failed:
                ui.notify(f"Could not expand {url}", type="negative")

            # One confirmation dialog per series, one after the other.
            for series in series_list:
                file_ids = await choose_variants(session, series)

                if file_ids is None:
                    log.info("Series %s cancelled", series.name)
                    continue

                for file_id in file_ids:
                    if not is_downloaded(file_id):
                        store.add(file_id)
                store.restore(file_ids)
                # Ticked variants that are already downloaded show up at once.
                playlist = store.add_to_playlist(series, file_ids)
                await run.io_bound(write_playlists, [playlist])
                ui.notify(f"{series.name}: added {len(file_ids)} file(s)", type="info")

        async def choose_variants(session, series: sd.Series) -> list[str] | None:
            """
            Step through the files of a series and let the user tick the
            variants to download. Returns the ticked file ids in series
            order, or None when cancelled.
            """
            # file id -> [(variant file id, name)], loaded when first shown
            variants: dict[str, list[tuple[str, str]]] = {}
            selected: set[str] = set()
            position = 0

            if not series.files:
                ui.notify(f"{series.name} has no files", type="warning")
                return None

            def variant_note(file_id: str) -> str:
                if file_id in library.items and library.items[file_id].tagged:
                    return " · downloaded"
                if file_id in store.entries:
                    return " · in list"
                return ""

            def toggle(file_id: str, value: bool):
                if value:
                    selected.add(file_id)
                else:
                    selected.discard(file_id)
                count.text = f"{len(selected)} selected"

            def render():
                file_id, title = series.files[position]
                content.clear()

                with content:
                    ui.label(f"File {position + 1} of {len(series.files)}").classes("text-caption text-grey-7")
                    ui.link(title, sd.BASE_URL + f"/file/{file_id}", new_tab=True).classes("text-subtitle1")

                    if file_id not in variants:
                        ui.spinner(size="lg")
                    else:
                        for variant_id, name in variants[file_id]:
                            ui.checkbox(
                                name + variant_note(variant_id),
                                value=variant_id in selected,
                                on_change=lambda e, v=variant_id: toggle(v, e.value),
                            )

                back_button.set_enabled(position > 0)
                next_button.set_enabled(position < len(series.files) - 1)

            async def show(index: int):
                nonlocal position
                position = index
                render()

                file_id = series.files[index][0]
                if file_id in variants:
                    return

                try:
                    variants[file_id] = await run.io_bound(sd.fetch_variants, session, file_id)
                except Exception as e:
                    log.error("Could not load variants of %s: %s", file_id, sd.describe_error(e))
                    ui.notify(f"Could not load variants: {sd.describe_error(e)}", type="negative")
                    # Still offer the file as listed on the series page.
                    variants[file_id] = [series.files[index]]

                if position == index:
                    render()

            def accept():
                dialog.submit([
                    variant_id
                    for file_id, _ in series.files
                    for variant_id, _ in variants.get(file_id, [])
                    if variant_id in selected
                ])

            with ui.dialog().props("persistent") as dialog, ui.card().classes("w-[36rem] max-w-full"):
                ui.label(series.name).classes("text-h6")
                ui.label("Tick the variants to download.").classes("text-grey-7")
                # Fixed height, so the buttons stay put while stepping through files.
                content = ui.column().classes("w-full gap-1 q-py-sm no-wrap h-72 overflow-auto")

                with ui.row().classes("w-full items-center"):
                    ui.button("Cancel", on_click=lambda: dialog.submit(None)).props("flat")
                    count = ui.label("0 selected").classes("text-grey-7")
                    ui.space()
                    back_button = ui.button("Back", icon="chevron_left", on_click=lambda: show(position - 1)).props("flat")
                    next_button = ui.button("Next", on_click=lambda: show(position + 1)).props(
                        "flat icon-right=chevron_right"
                    )
                    ui.button("Accept", on_click=accept)

            background_tasks.create(show(0))
            result = await dialog
            dialog.delete()
            return result

        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=add_dialog.close).props("flat")
            add_button = ui.button("Add", on_click=add_urls)

    with ui.dialog() as fetch_dialog, ui.card().classes("w-[32rem] max-w-full"):
        ui.label("Fetch").classes("text-h6")
        ui.markdown(
            "Reads the metadata of the listed files and checks every downloaded "
            "file for updates, without downloading anything.\n\n"
            "- **Fetch** checks the page of each file: title, tags, description, "
            "cover, new funscripts and a changed audio length. It is quick.\n"
            "- **Fetch All** also compares the audio and funscript files themselves. "
            "These requests count against the site's rate limit (about 55 per "
            "minute, up to 4 per file), so it is slower for a large library."
        )

        def start_fetch(full: bool):
            fetch_dialog.close()
            if not fetcher.start(full):
                ui.notify("Another job is running", type="warning")

        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=fetch_dialog.close).props("flat")
            ui.button("Fetch All", on_click=lambda: start_fetch(True)).props("outline")
            ui.button("Fetch", on_click=lambda: start_fetch(False))

    # The file ids the open remove dialog is about.
    to_remove: list[str] = []

    with ui.dialog() as remove_dialog, ui.card().classes("w-[32rem] max-w-full"):
        ui.label("Remove from list").classes("text-h6")
        remove_text = ui.markdown()

        def ask_remove():
            to_remove[:] = [row["id"] for row in table.selected]
            if not to_remove:
                return

            on_disk = sum(i in library.items for i in to_remove)
            # The empty line starts the Markdown list.
            lines = [f"Remove **{len(to_remove)}** file(s) from the list?", ""]
            if on_disk:
                lines.append(
                    f"- {on_disk} downloaded: the files **stay on disk**, but are no "
                    "longer listed, checked or updated. **Scan** lists them again."
                )
            if on_disk < len(to_remove):
                lines.append(f"- {len(to_remove) - on_disk} not downloaded: removed from the queue.")
            remove_text.content = "\n".join(lines)
            remove_dialog.open()

        def confirm_remove():
            remove_dialog.close()
            if busy():
                ui.notify("Another job is running", type="warning")
                return
            store.remove_from_list(list(to_remove), {i for i in to_remove if i in library.items})
            ui.notify(f"Removed {len(to_remove)} file(s) from the list", type="info")
            table.selected = []
            table.update()

        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=remove_dialog.close).props("flat")
            ui.button("Remove", on_click=confirm_remove).props("color=negative")

    async def scan():
        scan_btn.props("loading")
        try:
            await run.io_bound(library.scan)
        finally:
            scan_btn.props(remove="loading")
        restored = store.restore()
        found, _ = scan_summary()
        message = f"Scan: {found} file(s) in the downloads folder"
        if restored:
            message += f", {restored} listed again. Run Fetch to check them for updates."
        ui.notify(message, type="info")

    with ui.dialog() as settings_dialog, ui.card().classes("w-[36rem] max-w-full"):
        ui.label("Settings").classes("text-h6")

        def setting(key: str, label: str, description: str):
            switch = ui.switch(
                label,
                value=store.settings[key],
                on_change=lambda e: store.set_setting(key, e.value),
            )
            ui.label(description).classes("text-caption text-grey-7 q-ml-xl q-mt-none q-mb-sm")
            return switch

        switches = {
            "append_variant": setting(
                "append_variant",
                "Append Variant to Title",
                'Tag the title as "<title> - <variant>" when the file page lists '
                "variants (e.g. Standard / Extended). New downloads use it at once; "
                "Fetch then offers to update the titles of downloaded files.",
            ),
            "all_variants": setting(
                "all_variants",
                "Fetch All Variants",
                "When adding file or playlist URLs, also add every other variant "
                "of each file (e.g. F4A / F4M / Extended).",
            ),
            "backup_overwritten": setting(
                "backup_overwritten",
                "Create backups for overwritten files",
                "When Update replaces changed audio or funscripts, keep the old "
                "file as <name>.bak (then .bak1, .bak2, ...). Metadata and cover "
                "changes are always written into the audio file directly.",
            ),
        }
        ui.separator()
        next_run = schedule.next_after(datetime.now()) if schedule else None
        ui.label(
            f"Automatic Fetch All: {schedule.expression} (next {next_run:%Y-%m-%d %H:%M})"
            if schedule and next_run
            else "Automatic Fetch All: off"
        ).classes("text-caption text-grey-7")
        settings_note = ui.label("Settings can't be changed while a job runs.").classes(
            "text-caption text-warning"
        )

        with ui.row().classes("w-full justify-end"):
            ui.button("Close", on_click=settings_dialog.close).props("flat")

    # Layout -----------------------------------------------------

    with ui.header().classes("items-center bg-grey-10 q-py-sm"):
        ui.image(f"{prefix}/assets/icon.svg?v={ICON_VERSION}").classes("w-10 h-10")
        ui.label("ShibbyDex Downloader").classes("text-h6 gt-xs")
        ui.space()
        ui.switch(
            "Dark",
            value=dark.value,
            on_change=lambda e: (
                dark.set_value(e.value),
                app.storage.user.update(dark=e.value),
            ),
        ).props("color=white dark")
        auth_chip = ui.chip(
            on_click=lambda: background_tasks.create(run.io_bound(probe)),
        ).props("clickable")
        with auth_chip:
            ui.tooltip("Click to check again")
        with ui.button(icon="settings", on_click=settings_dialog.open).props("flat round color=white"):
            ui.tooltip("Settings")

    def start(job: Job):
        if not job.start():
            ui.notify("Another job is running", type="warning")

    with ui.row().classes("w-full items-center q-pa-md gap-2"):
        set_token_btn = ui.button("Set Token", icon="key", on_click=token_dialog.open).props("outline")
        add_btn = ui.button("Add", icon="add", on_click=add_dialog.open).props("outline")
        scan_btn = ui.button("Scan", icon="folder_open", on_click=scan).props("outline")
        with scan_btn:
            ui.tooltip(
                "Read the downloads folder again and list every file in it, "
                "including the ones removed from the list. Runs at startup too, "
                "but then keeps removed files hidden."
            )
        fetch_btn = ui.button("Fetch", icon="travel_explore", on_click=fetch_dialog.open).props("outline")
        with fetch_btn:
            ui.tooltip(
                "Fetch the metadata of the listed files and check the downloaded "
                "ones for updates, without downloading anything."
            )
        download_btn = ui.button("Download", icon="download", on_click=lambda: start(downloader))
        with download_btn:
            ui.tooltip("Download the pending files (only files that aren't downloaded yet).")
        update_btn = ui.button("Update", icon="system_update_alt", on_click=lambda: start(updater)).props(
            "color=warning"
        )
        with update_btn:
            ui.tooltip("Update the downloaded files that Fetch found updates for.")
        remove_btn = ui.button("Remove", icon="playlist_remove", on_click=ask_remove).props("outline color=negative")
        with remove_btn:
            ui.tooltip("Remove the selected files from the list. Downloaded files stay on disk.")
        cancel_btn = ui.button(
            "Cancel",
            icon="stop",
            on_click=lambda: job.stop() if (job := active_job()) else None,
        ).props("color=negative")
        ui.space()
        summary = ui.label().classes("text-grey-7")

    table = ui.table(
        columns=COLUMNS,
        rows=[],
        row_key="id",
        pagination=0,
        selection="multiple",
    ).classes("w-full q-px-md").props("flat bordered wrap-cells")
    ui.add_css(TABLE_CSS)
    table.add_slot("body-cell-info", INFO_SLOT)
    table.add_slot("body-cell-cover", COVER_SLOT)
    table.add_slot("body-cell-title", TITLE_SLOT)
    table.add_slot("body-cell-status", STATUS_SLOT)
    table.add_slot("body-cell-actions", ACTIONS_SLOT)
    table.on("retry", lambda e: (log.info("Retry %s", e.args["id"]), store.add(e.args["id"])))
    table.on("remove", lambda e: store.remove(e.args["id"]))

    # Refresh ----------------------------------------------------

    def refresh():
        job = active_job()
        running = job is not None
        rows = build_rows(prefix)

        if rows != table.rows:
            table.update_rows(rows, clear_selection=False)
            ids = {row["id"] for row in rows}
            if any(row["id"] not in ids for row in table.selected):
                table.selected = [row for row in table.selected if row["id"] in ids]
                table.update()

        counts = {status: sum(r["status"] == status for r in rows) for status in ("pending", "error", "update", "downloaded")}
        summary.text = (
            f"{counts['downloaded'] + counts['update']} downloaded · {counts['update']} update(s) · "
            f"{counts['pending']} pending · {counts['error']} error"
        )
        if fetcher.running:
            label = "Fetching all" if fetcher.full else "Fetching"
            stage = f" · {fetcher.stage}" if fetcher.stage.startswith("Rate limited") else ""
            summary.text = f"{label} {fetcher.done}/{fetcher.total}{stage} · " + summary.text
        elif updater.running:
            summary.text = f"Updating {updater.done + updater.failed + 1}/{updater.total} · " + summary.text
        hidden = scan_summary()[1]
        if hidden:
            summary.text += f" · {hidden} removed from list"

        # Every button is disabled while a job runs, except Cancel.
        set_token_btn.set_enabled(not running)
        add_btn.set_enabled(not running)
        scan_btn.set_enabled(not running)
        remove_btn.set_enabled(not running and bool(table.selected))
        remove_btn.text = f"Remove ({len(table.selected)})" if table.selected else "Remove"
        fetch_btn.set_enabled(not running and bool(rows))
        download_btn.set_enabled(not running and counts["pending"] > 0)
        update_btn.set_enabled(not running and counts["update"] > 0)
        update_btn.text = f"Update ({counts['update']})" if counts["update"] else "Update"
        cancel_btn.set_visibility(running)
        cancel_btn.set_enabled(running and not job.cancel.is_set())

        settings_note.set_visibility(running)
        for key, switch in switches.items():
            switch.set_enabled(not running)
            # Keep every open tab in sync with the shared setting.
            if switch.value != store.settings[key]:
                switch.value = store.settings[key]

        if auth_chip.text != AUTH_CHIPS[auth.state][0]:
            label, color, icon = AUTH_CHIPS[auth.state]
            auth_chip.text = label
            auth_chip.props(f"color={color} text-color=white icon={icon}")

    refresh()
    ui.timer(0.5, refresh)


if __name__ in {"__main__", "__mp_main__"}:
    setup_logging()
    proxy = {"root_path": ROOT_PATH}

    if FORWARDED_ALLOW_IPS:
        proxy["forwarded_allow_ips"] = FORWARDED_ALLOW_IPS

    if AUTH_PASSWORD:
        log.info("Basic auth enabled for user %s", AUTH_USERNAME)
    else:
        log.warning("No AUTH_PASSWORD set: the web UI has no login")

    ui.run(
        storage_secret=storage_secret(),
        title="ShibbyDex Downloader",
        favicon=ASSETS_DIR / "icon.svg",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=PORT,
        reload=False,
        show=False,
        **proxy,
    )
