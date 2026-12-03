# shibbydex-downloader

Downloads [ShibbyDex](https://shibbydex.com/) files, funscripts with embedded metadata and covera art. Works best as a Docker container on a NAS that runs [Jellyfin](https://github.com/jellyfin/jellyfin) and [HAPPY](https://github.com/lumbar-spine-support/jellyfin-haptic-player).
Ships with an easy-to use [NiceGUI](https://nicegui.io/) web interface to manage downloads and update files.

> [!NOTE]
> This tool is not affiliated with, endorsed by or connected to ShibbyDex or the creators whose content it hosts.
> All audio, artwork, scripts and other content belong to their respective creators.
> Downloads are intended solely for personal offline usage.
> This tool also does not try to circumvent access restrictions. Please support the creator
> by subscribing to their [Patreon](https://www.patreon.com/cw/Shibbysays) to gain premium access to files.

![Social Preview](assets/social.png)

# Quickstart

Protected files need your `__Secure-shibbydex_session` browser cookie (while

> [!NOTE]
> To download premium content, you need to supply a `--session-cookie` that is authorized to the corresponding access tier.
> You can find it in Chromium Browsers by using Developer Tools (F12): **DevTools** > **Application** > **Cookies** >
`https://shibbydex.com`)
> Never share or commit its value.

![Chrome Developer Tools](assets/token.png)

## Docker Compose

```yaml
services:
  shibbydex:
    image: ghcr.io/<owner>/shibbydex-downloader:latest
    ports:
      - "8080:8080"
    volumes:
      - /path/to/audiobooks:/downloads
      - /path/to/playlists:/playlists
      - /path/to/config:/config
    environment:
      TZ: Etc/UTC
    restart: unless-stopped
```

```bash
docker compose up -d
```

Open `http://<host>:8080`, click **Set Token** and paste the cookie value,
then add URLs and press **Download**. Every button and setting explains itself
in a tooltip.

Set `AUTH_PASSWORD` (and optionally `AUTH_USERNAME`) to protect the UI with
the browser's built-in login prompt (HTTP Basic auth). Basic auth sends the
password with every request, so use it over HTTPS (behind a reverse proxy) or
only on your LAN. Without `AUTH_PASSWORD` the UI has no login at all.

## Python CLI

> [!IMPORTANT]
> Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run shibbydex-downloader --output ./downloads https://shibbydex.com/file/91a0fb17-bc28-443d-8ab4-ea100189c288
```

Run `uv run shibbydex-downloader --help` for all options (batch input
files, playlists and series, variants, updates, backups).

# Docker environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `DOWNLOADS_DIR` | `/downloads` | Where downloads are saved (e.g. your Jellyfin audiobook library). |
| `PLAYLISTS_DIR` | `/playlists` | Where series playlists (`.m3u8`) are written, for players such as VLC. Jellyfin can't use them. |
| `PLAYLIST_AUDIO_PATH` | relative path from `PLAYLISTS_DIR` to `DOWNLOADS_DIR` | The downloads folder as the *playlist player* sees it, used in playlist entries: absolute (e.g. `/media/audiobooks`) or relative to the playlists folder. |
| `CONFIG_DIR` | `/config` | Session token, download list, settings and UI storage. |
| `SHIBBYDEX_SESSION` | – | Seeds the session token on first start if `/config/session` doesn't exist yet. |
| `FETCH_ALL_SCHEDULE` | `0 2 * * *` | Cron expression for the automatic update check (Fetch All); `off` disables it. |
| `PUID` / `PGID` | `99` / `100` | User and group the app runs as and owns its files with (Unraid's `nobody:users`). Files in the volumes with another owner are handed over at start. |
| `UMASK` | `000` | Permission mask for new files (`000` = everyone may write, like Unraid's New Permissions; `022` = only the owner). |
| `TZ` | UTC | Time zone for the schedule, e.g. `America/New_York`. |
| `PORT` | `8080` | Web UI port. |
| `HOST` | `0.0.0.0` | Address the web UI listens on. |
| `AUTH_PASSWORD` | – | Enables HTTP Basic auth (the browser's login prompt) for the whole UI. |
| `AUTH_USERNAME` | `admin` | User name for Basic auth. |
| `ROOT_PATH` | – | Sub-path the UI is served under when the reverse proxy strips it, e.g. `/shibbydex`. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxy addresses (comma-separated, or `*`) whose `X-Forwarded-For`/`-Proto` headers are trusted. |
| `LOG_LEVEL` | `INFO` | `DEBUG` adds HTTP details and tracebacks to `docker logs`. The token is never logged. |

# License

This project is licensed under the GNU General Public License v3.0 or later
(GPL-3.0-or-later). See [LICENSE](LICENSE).
