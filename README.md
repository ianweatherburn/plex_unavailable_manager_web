# Plex Unavailable Manager — Web Edition (v3)

Finds missing files in Plex, removes the broken symlinks behind them **safely**, clears the dead
versions from Plex, and asks Radarr/Sonarr to re-download them. Built for a Plex library of
symlinks into an InfiniDysk/NZBDav WebDAV mount. Works on desktop and as an iPhone home-screen app.

---

## How it works

1. **Search** your Shows and Movies libraries as posters. In the **All** view, a title held
   in more than one library (e.g. Shows and Shows 4K) is one poster with `HD`/`4K` badges; opening it
   checks every copy together. Pick a single library chip to see only that library.
2. **Open** a show or movie. Its files are checked on the spot (a few seconds): every version of
   every episode is shown as *Plays fine*, *Missing* or *Needs a manual look*. With twins, each file
   is labelled with its library, and removals and re-downloads stay per library (Shows → `sonarr`,
   Shows 4K → `sonarr4k`, via `LIBRARY_MAPPINGS`).
3. **Tick** the missing files you want gone (or **Select all missing**). Good copies beside them are
   never selectable. **Fix automatically** ticks everything that is safely removable for you.
4. **Review** the sheet: what goes, what stays, and anything that would leave Plex entirely (that
   needs a checkbox). Choose whether Radarr/Sonarr should re-download. Tap **Remove**.
5. **Watch** each episode go through *confirm missing → remove broken link → clear from Plex →
   re-download*. The raw log is still there under *Technical log*.
6. **Activity** lists every run from the audit log, Dry Runs included, with CSV export.

**Health** (its own tab) scans whole libraries for titles whose files Plex lists but which are
missing from disk. Pick the libraries, start the scan, and it reports one row per title per
library (missing file count, affected seasons/episodes, whether a good copy remains), with a CSV
export. It is read-only, runs on the server (you can leave the screen), and can be stopped; it
uses the same disk + InfiniDysk check as a single title, so Plex is never asked to check files.
Tap a row to open that title and fix it as usual; after a real (not Dry Run) removal the title is
re-checked and drops off the list once nothing is missing (or its counts update if some files are
left), so you can work down the list. **⚠️ Fix N titles with Good Copy** (above the list, follows the
library filter) asks once, then works through those titles in the background, one at a time, with a
progress bar and a Stop button: each title is re-checked and only missing files whose episode or
movie still has a good copy are removed, so nothing leaves Plex; only-copy episodes are left for you.
**☠️ Fix N titles with Last Copy** is its counterpart: it removes only the missing files that
are a movie's or episode's last copy (so they leave Plex), and needs an extra "I understand" tick.
Dry Run is respected, and Radarr/Sonarr (if switched on in the prompt) is asked once at the
end. If Plex is slow to check a title's files just before removal (it reads every file, good copies
included, through the storage mount), the waiting step shows a running timer; after
`PLEX_CHECK_TIMEOUT` (default 60 s) that title is left alone and a bulk run moves on to the next one.

**👻 Not in Plex.** Plex stops listing a file once it has noticed it is gone and emptied its trash, but
the broken link stays in the library folder. After reading Plex's list, the scan therefore also walks
the library's own folders (the ones configured in Plex, inside `LIBRARY_ROOTS`) and lists every broken
link Plex doesn't know about, grouped by title; tap one to see the files. **Fix N titles Not in Plex**
checks each link again (the store is asked afresh right before each delete), deletes the link only, and
then has Radarr/Sonarr rescan. With re-download on, it searches only for movies and episodes with no
other working copy in the same title folder. Shows are matched to Sonarr by folder name, movies to
Radarr by the `{tmdb-…}` in the folder name. Plex can't act as a second check here, as it does for the
other fixes, so the target store's answer decides: a store that can't be reached never counts as
"missing", and one with an unusually large share of missing links needs an extra tick first.

Only the latest scan is kept
(`/config/scan-latest.json`). Files that can't be verified are counted in the summary, grouped
by folder and reason, but not listed.

**Dry Run** (Settings) runs the whole flow without changing anything; a banner shows while it
is on. It starts on (`DEFAULT_DRY_RUN=true`) and is remembered per device.

**Re-download after removal** (Settings) sets whether the review sheet's "Re-download with
Sonarr/Radarr" switch starts ticked. It is saved on the server (`/config/settings.json`), so it
applies to every device; you can still flip the switch for a single run.

---

## Artwork (Arya)

Set `ARYA_URL` in `.env` (e.g. `http://192.168.1.10:9292`) and each title's page gets an
**Artwork** button that opens the same title in [Arya](https://github.com/ianweatherburn/arya), the artwork app, which looks it up by
its Plex ratingKey (`/?plex=<ratingKey>`). Arya links back the other way: set *Settings →
Connections → Plex Unavailable Manager* there to this app's address and its movie and show results
get a **Check files** button that opens `#item/<ratingKeys>` here. Both open in the same window; on
an iPhone home-screen app the other app opens in a Safari sheet, and **Done** returns.
(`TMDB_SEARCH_URL`, the old name of this setting, still works.)

## Safety rules

- The only file the app ever deletes is a **symlink inside `LIBRARY_ROOTS`** whose target InfiniDysk
  confirms is gone. Regular files, folders and live links are refused, and every check is repeated
  at the moment of removal.
- **Nothing on InfiniDysk is ever written.** Its database is opened read-only, the rclone mount is
  not mounted into the container, library roots that overlap it are refused at startup, and the
  optional WebDAV source can only list folders.
- Plex is called through an allow-list: `GET`, plus `DELETE` of a single media version. Deleting a
  whole movie, show, season or episode is impossible from any code path.
- Before removal each selected version is re-read from Plex with `checkFiles=1` and re-checked on
  disk. If Plex and the disk disagree (Plex says missing, disk has a real file), it is left alone.
- A removal batch must be confirmed, and if any item would lose its last file the "leaves Plex"
  acknowledgement must be ticked. The server enforces both.
- Every step is written to an append-only audit log (`/config/audit.db`).

---

## Architecture

```
core/safety/   fs_guard (disk checks + the only unlink), target_index (InfiniDysk DB / WebDAV /
               scandir), classification, inspector (on-request check), plex_guard (allow-listed
               Plex client), executor (ordered removal), audit (append-only log)
core/          Radarr/Sonarr handler and Pushover (carried over from v2), plexapi wrapper
app/
  main.py        FastAPI routes, auth, SSE event stream, image proxy
  job_manager.py Check, remove jobs, Radarr/Sonarr follow-up
  templates/     Jinja2 HTML (base, login, index)
  static/        app.css, app.js (vanilla JS, no build step)
tests/         pytest suite for the safety core
```

Posters and stills are fetched through `/api/image`, so the Plex token never reaches the browser.

---

## Post-removal Radarr/Sonarr sequence

Unchanged from v2. For each affected movie or show:

1. **Rescan** (`RefreshMovie` / `RescanSeries`) and wait for it to complete (bounded by
   `ARR_RESCAN_TIMEOUT`, scaled by season count for shows, capped by `ARR_RESCAN_TIMEOUT_MAX`).
   For shows, verify Sonarr now reports the removed episodes as missing; re-rescan if not.
2. **Monitor** the movie, or only the affected seasons and the specific removed episodes.
3. **Search** (`MoviesSearch`, or `SeasonSearch` per affected season).

A failure here is logged and audited; it never undoes a removal.

---

## Volumes and permissions

| Container path | Mode | What |
|---|---|---|
| `/mnt/plex` | read-write | Plex library folders with the symlinks. Same path Plex reports (or set `PATH_MAP`). |
| `/infinidysk` | read-only | InfiniDysk appdata (`db.sqlite` and its WAL). |
| `/config` | read-write | Audit log. |

Set `PUID`/`PGID` to the owner of the symlinks under `/mnt/plex`
(`stat -c '%u %g' /mnt/plex/shows`).

Library parts outside `LIBRARY_ROOTS` (for example `/media/videos`) are shown as *Needs a manual
look* and never touched. Add the folder to `LIBRARY_ROOTS` and the compose volumes if you want them
handled.

---

## Security posture

This app holds your Plex token and *arr API keys and can remove symlinks. Treat it accordingly:

- It is gated by a single password (`APP_PASSWORD`) over a signed session cookie. That stops casual
  access on your LAN. It is **not** a hardened auth system.
- **Do not expose it directly to the internet.** Keep it on your LAN, or put it behind a reverse
  proxy that adds TLS and its own authentication (TLS also enables offline caching on iPhone).
- `.env` holds all secrets and is git-ignored. Never commit it.

---

## Configuration

All configuration is via environment variables in `.env` (`cp .env.example .env`). Every variable is
documented inline in `.env.example`. The important ones:

| Variable | Purpose |
|---|---|
| `APP_PASSWORD`, `SESSION_SECRET` | Web UI password and cookie signing secret. |
| `PLEX_URL`, `PLEX_TOKEN` | Your Plex server and auth token. |
| `LIBRARY_ROOTS` | Folders holding the Plex symlinks (default `/mnt/plex`). |
| `TARGET_MOUNT_PREFIX` | Where the symlinks point (`/mnt/remote/nzbdav`); protected. |
| `TARGET_SOURCE` | `infinidysk_db` (default; becomes `infinidysk_api` when the API is set), `infinidysk_api`, `webdav` or `scandir`. |
| `INFINIDYSK_URL`, `INFINIDYSK_MOUNT`, `INFINIDYSK_API_KEY` | InfiniDysk 2.x admin API (e.g. `http://192.168.0.151:3000`), the mount the links point into, and the admin API key. With URL and key set, InfiniDysk links are checked over the API (GET only). |
| `INFINIDYSK_APPDATA`, `INFINIDYSK_DB` | InfiniDysk 1.x only: appdata on the host / inside the container. |
| `RADARR_URL` / `RADARR_API_KEY` (+ `4K`, `SONARR…`) | *arr instances. Leave blank if unused. |
| `MOVIE_LIBRARIES`, `TV_LIBRARIES`, `LIBRARY_MAPPINGS` | Which Plex libraries, and their *arr instance. |
| `DEFAULT_DRY_RUN` | Dry Run on by default (recommended). |
| `SEARCH_AFTER_PURGE_MODE` | `off` hides the re-download switch. |
| `PUSHOVER_USER_KEY`, `PUSHOVER_APP_TOKEN` | Optional rescan summaries. |
| `PORT`, `PUID`, `PGID` | Host port (default 33400) and the symlinks' owner. |

---

## Running with Docker (production, on the Linux server)

```bash
# from the project directory, with .env filled in
docker compose up -d --build

# watch the logs
docker compose logs -f

# the UI is now at http://<server-ip>:33400  (or your PORT)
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

Then open http://localhost:8080. Removal only works where the library symlinks and InfiniDysk's
database are reachable, so on the Mac you will normally stay in Dry Run.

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

- **"Plex offline"** — check `PLEX_URL` (use the LAN IP, not `localhost`, since `localhost` is the
  container itself) and `PLEX_TOKEN`. Tap the pill to reconnect.
- **"Removal is disabled: library root … overlaps protected tree …"** — `LIBRARY_ROOTS` includes the
  rclone mount or InfiniDysk's appdata. Point it at the Plex library folders only (`/mnt/plex`).
- **"Can't read InfiniDysk"** — InfiniDysk 2.x: `INFINIDYSK_URL` is wrong or unreachable from the
  container, `INFINIDYSK_API_KEY` was rejected, or InfiniDysk lists fewer than `INFINIDYSK_MIN_ITEMS`
  files. InfiniDysk 1.x: the appdata folder is not mounted at `/infinidysk`. The app refuses to guess.
  `docker exec plex-unavailable-manager python -m core.safety.diag_infinidysk [link …]` shows which,
  and what InfiniDysk knows about any link you pass it.
- **"InfiniDysk schema check failed: unable to open database file"** after upgrading to InfiniDysk
  2.x — 2.x no longer has `db.sqlite`. Set `INFINIDYSK_URL`, `INFINIDYSK_MOUNT` and `INFINIDYSK_API_KEY`.
- **Every file shows "Can't verify · outside_roots"** — Plex reports paths the container doesn't
  see. Mount the library at the same path, or set `PATH_MAP`.
- **"refusing: not a symlink" / "permission denied" on removal** — `PUID`/`PGID` don't own the
  symlinks under `/mnt/plex`, or the path is a real file (which is never removed).
- **Logged out after every restart** — set a fixed `SESSION_SECRET` in `.env`.
- **Radarr/Sonarr didn't search** — confirm the instance URL/key and that `LIBRARY_MAPPINGS` points
  each library at the right instance; the activity entry says what happened.

---

## What changed in v3

- **Fast, on-request check.** Opening a movie or show checks its files: one Plex request for the
  item, one for all its episodes, local `readlink` on the symlinks and one read-only query against
  InfiniDysk's database. v2 called `stat()` on every file through the WebDAV/FUSE mount (5 s
  timeout each, then a Plex `checkFiles` fallback), which is what made it slow.
- **Safer removal.** v2 called `os.remove()` on whatever path Plex flagged, including files that
  were merely slow or unreadable, and mounted all of `/mnt` writable. v3 only unlinks a symlink
  inside `LIBRARY_ROOTS` whose target InfiniDysk confirms is gone, re-checked at the moment of
  removal; never a real file; never anything on the InfiniDysk mount (which is no longer mounted).
  Plex is called through an allow-list that permits only `GET` and the single-version
  `DELETE /library/metadata/{id}/media/{mediaId}`.
- **New interface.** Posters and episode stills, plain-language file status, a review sheet with
  one confirmation (plus a checkbox when an episode or movie would leave Plex), live per-episode
  progress, an Activity page backed by an append-only audit log, and a Dry Run banner.
- **Automatic mode** is now "Fix automatically" on each movie or show: check, select every missing
  file, review once, remove, then Radarr/Sonarr rescan, monitor and search.
- **Port** defaults to 33400.
- **Removed settings:** `SCAN_USE_LOCAL_FILECHECK`, `SCAN_FILECHECK_TIMEOUT`, `SCAN_CHECK_ZERO_BYTE`,
  `UPDATE_LIBRARY_BEFORE_SCANNING`, `PLEX_SCAN_TIMEOUT`, `MEDIA_HOST_PATH`, `MEDIA_CONTAINER_PATH`.
- **Radarr/Sonarr refresh:** after every real removal (Plex record and broken link both gone), the
  title is refreshed in Radarr (movies) or Sonarr (shows), as the TUI did. The review sheet's
  "Re-download" switch adds monitor + search on top. Settings → "Refresh Radarr/Sonarr after
  removal" turns the refresh off when re-download is off (its starting value comes from
  `REFRESH_ARR_AFTER_PURGE`, default true). The refresh is per movie / per show, never per episode.

## Tests

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

The suite covers the classification truth table, every refusal of the disk guard (real files, live
links, paths outside the library roots, symlinked folders escaping into the InfiniDysk mount), the
Plex allow-list, InfiniDysk lookups, last-version acknowledgement and Dry Run having no side
effects.

### Link-target stores (InfiniDysk, Torbox, Real-Debrid, local)

Library symlinks can point into several stores. `TARGET_STORES` names them, and each gets a PREFIX and
a SOURCE (`infinidysk_api` for InfiniDysk 2.x, `infinidysk_db` for 1.x, `webdav`, `scandir` for local disk, or `retired` for a service that's gone);
see `.env.example`. A link goes to the store with the longest matching prefix; a link under no store,
or under a store that fails its health check, is "Can't verify" and never removed. Plex's own fresh
file check must also report the file missing. A Health scan shows links per store and warns when an
unusually large share of one store's links look missing (an outage or a wrong URL); bulk fixes then
need an extra confirmation. Check a new store with real links from your library:

    docker exec plex-unavailable-manager python -m core.safety.diag_stores

### Background Radarr/Sonarr queue

Removals (link + Plex record) always happen straight away in the run you confirm. The Radarr/Sonarr
step (refresh, and with re-download: monitor + search) is the slow part; with **Run in the
background** on (review and bulk sheets; default from Settings → "Run Radarr/Sonarr in the
background", on out of the box) the run finishes immediately and that step is queued instead.

- One task per title (movie, or show in one library); a title already waiting is merged, so several
  runs on one show become one Sonarr refresh.
- A worker inside the app works through the queue (refresh-only titles first, then re-downloads);
  the queue is stored in `/config/arr-queue.db` and survives restarts (an interrupted task is queued
  again).
- Activity shows the queue (waiting / running / done / failed) with Cancel, Retry, the log of each
  task, and "Clear finished"; the Activity tab shows a badge while work is waiting or running.
- With the switch off, the run waits for Radarr/Sonarr as before.

### Making sure Radarr/Sonarr registered the removals

After the rescan, the app waits for Radarr/Sonarr to report it finished and then checks their file
list: none of the removed files may still be there (a copy that stayed is fine). If some are, it
rescans again after 30 s, then 60 s (`ARR_RESCAN_VERIFY_RETRIES`, `ARR_RESCAN_RETRY_DELAY`), and then
carries on; the title is marked "Needs attention" with the files still listed and the reason.
A common reason is Sonarr's own scan stopping at *another* broken link in the same show folder
(`FileNotFoundException … FileInfo.get_Length`): fix the show's remaining missing files, then Retry.


### Library list cache (Search grid)

Reading every show and movie from Plex takes a while on large libraries, so the list behind the Search
grid is cached in `/config/library-cache-show.json` and `/config/library-cache-movie.json` (shared by
every device, kept across restarts). It is read from Plex again when:

* it is older than **Settings → Library list** (default 24 hours; 0 = every time Search opens);
* you tap the refresh button on Search (the posters stay on screen while it re-reads);
* the configured library names (`TV_LIBRARIES` / `MOVIE_LIBRARIES`) change.

A title that leaves Plex through this app (its last copy removed) is dropped from the list straight
away. The count under the search bar says when the list was last read ("162 shows · updated 3 h ago").
The cache only feeds the grid: every check and removal still reads Plex fresh.

### Password-free access on the home network (optional)

Set `TRUSTED_NETWORKS=192.168.0.0/24` (your LAN subnet) and devices on it open the app without the
password. Off by default. A request is let in without the password only if:

* it comes from an address in that subnet, other than the excluded ones (`TRUSTED_EXCLUDE`, default the
  first address of each subnet, normally the router: with a port-forward, routers often relay internet
  traffic so it appears to come from the router);
* it has no proxy headers (`X-Forwarded-For`, `Forwarded`, `X-Real-IP`, …);
* the address in the browser is an IP address or a name in `TRUSTED_HOSTNAMES`
  (default `weathertop, weathertop.local, weathertop.lan`), which blocks DNS-rebinding attacks.

`auto` isn't supported: on Docker's bridge network the container only sees Docker's own subnet. A
subnet that overlaps the container's network is refused, as are public ranges; any mistake turns the
feature off (logged at startup and shown under Settings → Access). WEATHERTOP itself, other containers
and VPN clients reach the app from other addresses, so they still need the password.

Always on, with or without this: state-changing API calls must come from the app's own pages, so a
website open in the same browser can't trigger a removal. A call is refused when the browser marks it
`Sec-Fetch-Site: cross-site` or `same-site` (the latter covers other apps on WEATHERTOP's other ports), or
its `Origin` names another address; otherwise it needs one of: the app's `X-PUM-Request` header, a JSON
`Content-Type`, or `Sec-Fetch-Site: same-origin`. A refusal is logged with the header names received. Runs started without the password are recorded in the audit log as
`lan <ip>` instead of `web`. Removals still go through the review sheet and confirmation, and Dry Run
rules are unchanged.

Limitations: anyone on the subnet can remove media (guest Wi-Fi too, if it shares the subnet). Don't
put the app behind a reverse proxy while this is on unless the proxy has its own login.

## Licence

Copyright (C) 2026 Ian Weatherburn.

Plex Unavailable Manager is free software under the [GNU Affero General Public License v3.0](LICENSE). You can use,
change and share it. If you share a changed version, or let others use one over a network, you must offer them its
source code under the same licence. By contributing, you agree that your contribution is licensed under the same terms.

Plex Unavailable Manager is not affiliated with Plex, Radarr or Sonarr. Their names and logos belong to their owners.
