# Plex Unavailable Manager — Web Edition

A web-friendly (desktop and mobile) rewrite of the original Textual TUI tool. It
finds unavailable / missing media in your Plex libraries, removes the broken
files and symlinks from disk, purges the dead entries from Plex, and triggers a
Radarr/Sonarr rescan + search so the media gets re-grabbed.

The core Plex/Radarr/Sonarr logic is carried over from the original TUI
unchanged. Only the interface layer was rebuilt for the browser.

---

## How it works

1. **Connect** to Plex and list your Movie / TV libraries (filtered by the
   allow-lists in your `.env`).
2. **Select** one or more movies, or a show and a season (or all).
3. **Scan** — optionally refresh the Plex library, wait for Plex to go idle, then
   check each part. Anything Plex reports as unavailable, unreadable, missing, or
   inaccessible is listed.
4. **Purge** — delete the offending file/symlink from disk and remove the dead
   entry from the Plex database. A **dry-run** mode reports what would happen
   without changing anything.
5. **Search ARR** — look the title up in the matching Radarr/Sonarr instance,
   rescan it (so *arr sees the file is gone), mark it monitored (the movie, or
   only the purged season(s) of a show), then trigger that item's search so it
   re-downloads.

### Automatic mode

The **Automatic?** toggle in the actions bar chains all three steps. With it on,
the main button becomes "Run automatic" and performs Scan → Purge → Search ARR
in sequence after a single confirmation. It respects the dry-run switch: in
dry-run it scans and reports what would be purged, then stops (no deletion, no
search). With dry-run off it asks once, then runs all three unattended. The
chain stops early and explains why if the scan finds nothing, the purge removes
nothing, or no Radarr/Sonarr match is found.

Long operations stream their progress live to the browser over Server-Sent
Events, so you see the same running log the TUI showed.

---

## Architecture

```
core/        Plex + Radarr/Sonarr logic (carried over from the TUI, unchanged)
models/      Plain dataclasses
app/
  main.py        FastAPI app: routes, auth, SSE event stream
  job_manager.py Orchestration + in-memory state (ports the TUI mixins)
  auth.py        Single-password session-cookie gate
  templates/     Jinja2 HTML (base, login, index)
  static/        app.css, app.js
Dockerfile, docker-compose.yml, .env.example
```

- **Backend:** FastAPI + Uvicorn (Python 3.12). The core methods were already
  `async`, so they dropped in directly.
- **Streaming:** Server-Sent Events. Each scan/purge/search runs as a background
  job with its own event queue; the browser subscribes to `/api/events/{job_id}`.
- **State:** in-memory, single worker, single user — the same scope as the
  original tool. No database.

### A note on the front-end stack

The plan called for HTMX + Alpine + Tailwind. In practice the interactions here
(live SSE log, cancel button, patching the results list as items are purged,
confirm modals) came out cleaner and dependency-free as a single ~400-line
vanilla-JS file (`app/static/app.js`) with hand-written CSS (`app/static/app.css`).
There is **no build step and no Node** — the trade-off for HTMX/Alpine would have
been more moving parts for less control over the streaming UI. If you'd rather
have the HTMX/Alpine version, that swap is contained entirely within
`templates/index.html` and the two static files; nothing in the backend changes.

---

## Post-purge Radarr/Sonarr sequence

When an ARR search runs after a purge (via the **Search ARR** button, or
automatically when `SEARCH_AFTER_PURGE_MODE=all`), each affected item goes
through three steps:

1. **Rescan** (`RefreshMovie` / `RescanSeries`) so *arr notices the file is gone.
   This runs immediately after the purge regardless of search mode. The app
   captures the rescan command id and, before searching, **waits for that
   rescan to actually complete** (polling the *arr command status). The wait is
   bounded by `ARR_RESCAN_TIMEOUT`; for shows that ceiling is scaled by the
   season count (factor `1 + (seasons - 1) * 0.5`, capped by
   `ARR_RESCAN_TIMEOUT_MAX`), because a `RescanSeries` re-reads the whole series
   and more seasons take longer. This avoids searching before *arr has finished
   re-reading the disk and marked the files missing. On timeout it searches
   anyway and logs a warning.
2. **Monitor** — the movie is set monitored; for a show, only the season(s) you
   actually purged from are set monitored, **and the specific purged episodes are
   set monitored too** (Sonarr's season-level monitoring does not flip existing
   episodes, and `SeasonSearch` only grabs monitored episodes, so the episodes
   must be monitored explicitly). Both changes are read back and verified.
3. **Search** (`MoviesSearch` for movies, per-season `SeasonSearch` for shows)
   to re-grab exactly what was removed.

Note: this is a Radarr/Sonarr re-download flow, not a Plex action. Plex is
already up to date after the purge, which removed the dead entry from Plex's
database directly.

---

## Prerequisites

- A Linux server with Docker and the Docker Compose plugin.
- Network reachability from that server to your Plex and *arr instances.
- The media files must be reachable **at the same paths Plex reports** (see the
  critical warning below).

---

## ⚠️ Critical: media volume paths

Purge deletes files with `os.remove()` using the **exact path Plex reports for
each part**. The container must therefore see your media at the **same absolute
path Plex uses**.

Example: if Plex reports files under `/data/media/Movies/Title (2020)/file.mkv`,
then inside the container that path must resolve to the same file. In
`docker-compose.yml`:

```yaml
volumes:
  - "/mnt/storage/media:/data/media"   # host_path : container_path_matching_plex
```

If the paths don't line up, scan still works but purge will log
"path already gone" and won't remove the broken files or symlinks.

The container also needs permission to **delete** those files. Set `PUID`/`PGID`
in `.env` to the user/group that owns the media on the host (`id -u`, `id -g`).

---

## Security posture

This app holds your Plex token and *arr API keys and can delete files. Treat it
accordingly:

- It is gated by a single password (`APP_PASSWORD`) over a signed session cookie.
  That stops casual access on your LAN. It is **not** a hardened auth system.
- **Do not expose it directly to the internet.** Keep it on your LAN, or put it
  behind a reverse proxy that adds TLS and its own authentication.
- `.env` holds all secrets and is git-ignored. Never commit it.
- Start with `DEFAULT_DRY_RUN=true` until you've confirmed it behaves as expected.

---

## Configuration

All configuration is via environment variables, supplied through `.env`.

```bash
cp .env.example .env
# then edit .env
```

Generate a session secret so logins survive restarts:

```bash
python -c "import os; print(os.urandom(32).hex())"
```

Every variable is documented inline in `.env.example`. The important ones:

| Variable | Purpose |
|---|---|
| `APP_PASSWORD` | Password to access the web UI. Set a strong one. |
| `SESSION_SECRET` | Signs session cookies. Set it so logins persist across restarts. |
| `PLEX_URL`, `PLEX_TOKEN` | Your Plex server and auth token. |
| `RADARR_URL` / `RADARR_API_KEY` (+ `4K`, `SONARR…`) | *arr instances. Leave blank if unused. |
| `MOVIE_LIBRARIES`, `TV_LIBRARIES` | Plex library names to include. |
| `LIBRARY_MAPPINGS` | Maps each library to an *arr instance. |
| `DEFAULT_DRY_RUN` | Start with dry-run on (recommended). |
| `SEARCH_AFTER_PURGE_MODE` | `off` / `manual` / `all`. |
| `ARR_RESCAN_TIMEOUT` | Max seconds to wait for a rescan to finish before searching (default 120; bounded wait). |
| `ARR_RESCAN_TIMEOUT_MAX` | Cap for the per-show scaled rescan wait (default 600; shows scale by season count, 0 disables the cap). |
| `PUSHOVER_USER_KEY`, `PUSHOVER_APP_TOKEN` | Optional. If both set, a Pushover summary is sent after each post-purge rescan. |
| `MEDIA_HOST_PATH`, `MEDIA_CONTAINER_PATH` | The volume mapping (see warning above). |
| `PUID`, `PGID` | Owner of your media, so the container can delete it. |

---

## Running with Docker (production, on the Linux server)

```bash
# from the project directory, with .env filled in
docker compose up -d --build

# watch the logs
docker compose logs -f

# the UI is now at http://<server-ip>:8080  (or your PORT)
```

To update after pulling new code:

```bash
git pull
docker compose up -d --build
```

To stop:

```bash
docker compose down
```

---

## Running locally for development (on the Mac, no Docker)

```bash
cp .env.example .env     # fill it in
./run-dev.sh             # creates a venv, installs deps, starts with autoreload
```

Then open http://localhost:8080. Note: purge only works locally if your Mac can
see the media at the same paths Plex reports — usually you'll just use dry-run
when developing.

---

## Getting the code onto GitHub and onto the server

You asked for the full path: Mac → GitHub → Linux server. Here it is.

### One-time: push the local project to the new GitHub repo

The empty repo already exists at
`https://github.com/ianweatherburn/plex_unavailable_manager_web`.

From the project folder on your Mac:

```bash
cd /Users/ian/Developer/Plex_Update_Manager_Web

# Make sure .env is NOT present (only .env.example should be committed).
# .gitignore already excludes .env, but double-check:
ls -a | grep -E '^\.env$' && echo "WARNING: .env present — it will be ignored, but verify."

git init
git branch -M main
git add .
git commit -m "Initial commit: web edition of Plex Unavailable Manager"

git remote add origin https://github.com/ianweatherburn/plex_unavailable_manager_web.git
git push -u origin main
```

If you use SSH instead of HTTPS for GitHub:

```bash
git remote add origin git@github.com:ianweatherburn/plex_unavailable_manager_web.git
```

### On the Linux server: clone and run

```bash
# WEATHERTOP keeps it under ~/developer
mkdir -p ~/developer && cd ~/developer
git clone https://github.com/ianweatherburn/plex_unavailable_manager_web.git
cd plex_unavailable_manager_web

# create the real .env from the example and edit it for THIS server
cp .env.example .env
nano .env        # set PLEX_URL/token, *arr keys, media paths, PUID/PGID, password

# IMPORTANT: edit docker-compose.yml volumes so the media path matches Plex
nano docker-compose.yml

docker compose up -d --build
docker compose logs -f
```

### Ongoing: push from the Mac, pull on the server

On the Mac after making changes:

```bash
git add .
git commit -m "Describe your change"
git push
```

On the server to deploy them:

```bash
cd ~/developer/plex_unavailable_manager_web
git pull
docker compose up -d --build
```

Your `.env` on the server is local to the server and is never overwritten by
`git pull` (it's git-ignored), so your secrets and paths persist across updates.

---

## Troubleshooting

- **"Disconnected" in the header / can't load libraries** — check `PLEX_URL`
  (use the LAN IP, not `localhost`, since `localhost` is the container itself)
  and `PLEX_TOKEN`. The startup log and the on-page banner will say what's wrong.
- **Purge says "path already gone" for everything** — your media volume mapping
  doesn't match the paths Plex reports. Fix the `volumes` line in
  `docker-compose.yml`.
- **Files won't delete (permission denied)** — `PUID`/`PGID` don't match the
  owner of the media on the host.
- **Logged out after every restart** — set a fixed `SESSION_SECRET` in `.env`.
- **ARR search does nothing** — confirm the instance URL/key and that
  `LIBRARY_MAPPINGS` points each library at the right instance.

---

## Differences from the original TUI

- Interface rebuilt for the browser; everything else carried over.
- Configuration moved from `config.json` to environment variables, so secrets
  live only in `.env` (git-ignored) rather than in a committed file.
- Added a single-password gate, a persistent dry-run toggle, and a confirmation
  step before multi-item scans and before any purge.
- Post-purge ARR flow now sets the item monitored (movie, or only the purged
  seasons of a show) before searching, so the re-download targets exactly what
  was removed.
- Fixed a latent import-ordering issue in the Radarr/Sonarr handler.
