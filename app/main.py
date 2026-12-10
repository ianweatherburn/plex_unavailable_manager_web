"""FastAPI application for Plex Unavailable Manager (web edition).

Routes
------
GET  /                      -> main UI (requires auth)
GET  /login, POST /login    -> password gate
POST /logout
POST /api/libraries         -> load+cache movie/show list (with poster paths)
POST /api/check             -> on-request health check of one movie or show
POST /api/remove            -> start a remove job (confirmed selections) -> {job_id}
GET  /api/activity          -> recent audit-log entries
GET  /api/image             -> poster/still proxied from Plex (token stays server-side)
POST /api/health/fix        -> bulk fix of Health titles that keep a good copy (job)
POST /api/cancel            -> stop the active job after the current file
GET  /api/status            -> connection + busy + pending-arr + latest job snapshot
GET  /api/events/{job_id}   -> SSE stream of log/result/done events (?after=<seq>)

Progress streaming is Server-Sent Events. Each job records its events with a
sequence number; the SSE endpoint replays anything after ``after`` (or the
``Last-Event-ID`` header) and then streams live, so clients can drop and
resume freely without affecting the job.
"""

import json
import asyncio
import logging
from pathlib import Path

from fastapi import FastAPI, Request, Form, Body
from fastapi.responses import (
    HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse, Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from core.config import Config
from app.job_manager import JobManager
from app import auth
from app.lan_trust import LanTrust, api_request_allowed
from app.version import __version__
from core.safety.plex_guard import ForbiddenPlexRequest

BASE_DIR = Path(__file__).resolve().parent

config = Config()

# Configure container/stdout logging to the level from LOG_LEVEL (INFO default).
# This governs container diagnostics only; the per-job activity log shown in the
# browser is separate and unaffected.
logging.basicConfig(
    level=getattr(logging, config.log_level, logging.INFO),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("pum")

# Startup banner: version + non-secret settings, at INFO so it shows at INFO and
# above. Secrets are shown as presence only (see Config.startup_summary).
for _line in config.startup_summary(__version__):
    logger.info(_line)

manager = JobManager(config)

# Optional password-free access from the home network (TRUSTED_NETWORKS); see app/lan_trust.py.
lan = LanTrust.from_env()
(logger.warning if lan.errors else logger.info)(lan.describe())

app = FastAPI(title="Plex Unavailable Manager", docs_url=None, redoc_url=None)


@app.on_event("startup")
async def _start_queue():
    manager.start_arr_queue()      # background Radarr/Sonarr worker (resumes tasks left by a restart)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


# ── Auth helpers ──────────────────────────────────────────────────────

def _lan_trusted(request: Request) -> tuple[bool, str]:
    return lan.check(request.client.host if request.client else None, request.headers)


def _authed(request: Request) -> bool:
    return auth.is_authenticated(request, config.session_secret) or _lan_trusted(request)[0]


def _actor(request: Request) -> str:
    """Who started a run, for the audit log: "web" (signed in with the password) or
    "lan 192.168.0.23" (home-network access without a password)."""
    if auth.is_authenticated(request, config.session_secret):
        return "web"
    ok, ip = _lan_trusted(request)
    return f"lan {ip}" if ok else "web"


@app.middleware("http")
async def _api_origin_guard(request: Request, call_next):
    """Refuse state-changing /api calls that didn't come from this app's own pages (always on)."""
    ok, why = api_request_allowed(request.method, request.url.path, request.headers)
    if not ok:
        logger.warning("refused %s %s from %s: %s (headers received: %s)", request.method, request.url.path,
                       request.client.host if request.client else "?", why,
                       ", ".join(sorted(request.headers.keys())))
        return JSONResponse({"ok": False, "error": f"Refused: {why}. Reload the app and try again."},
                            status_code=403)
    return await call_next(request)


def _require_auth_json(request: Request):
    if not _authed(request):
        return JSONResponse({"ok": False, "error": "Not authenticated."}, status_code=401)
    return None


# ── Auth routes ───────────────────────────────────────────────────────

@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    if _authed(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html",
        {"error": None, "version": __version__, "app_name": config.app_name})


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, password: str = Form("")):
    if not config.app_password:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "No APP_PASSWORD is configured on the server. Set it in .env and restart.",
             "version": __version__, "app_name": config.app_name},
            status_code=500,
        )
    if not auth.check_password(password, config.app_password):
        return templates.TemplateResponse(
            request, "login.html",
            {"error": "Incorrect password.", "version": __version__,
             "app_name": config.app_name}, status_code=401
        )
    token = auth.make_session_token(config.session_secret)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(
        auth.COOKIE_NAME, token,
        httponly=True, samesite="lax", max_age=auth.SESSION_TTL_SECONDS,
    )
    return resp


@app.post("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE_NAME)
    return resp


# ── Main page ─────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not _authed(request):
        return RedirectResponse("/login", status_code=303)

    # Attempt a connection so the UI can show status immediately.
    await manager.connect()
    errors = config.validation_errors()
    if manager.safety_error:
        errors = errors + [f"Removal is disabled: {manager.safety_error}"]

    return templates.TemplateResponse(request, "index.html", {
        "connected": manager.connected,
        "connection_error": manager.connection_error,
        "config_errors": errors,
        "default_type": config.default_type,
        "default_dry_run": config.default_dry_run,
        "search_mode": config.search_after_purge_mode,
        "plex_host": config.plex_url.split("//")[-1].rstrip("/"),
        "plex_url": config.plex_url,
        "version": __version__,
        "app_name": config.app_name,
        "tmdb_search_url": config.tmdb_search_url,
        "access": _access_info(request),
    })


def _access_info(request: Request) -> dict:
    signed_in = auth.is_authenticated(request, config.session_secret)
    ok, detail = _lan_trusted(request)
    return {"signed_in": signed_in, "lan": ok and not signed_in, "ip": detail if ok else None,
            "client": request.client.host if request.client else "?", "why": None if ok else detail,
            "networks": [str(n) for n in lan.networks], "errors": lan.errors}


# ── Status ────────────────────────────────────────────────────────────

@app.get("/api/status")
async def status(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    # Verify the Plex server is actually reachable (catches a server that went
    # down since we connected). Skip the live ping while a job is running to
    # avoid extra load; trust the last-known state then.
    if not manager.is_busy():
        await manager.check_connection()
    return {
        "ok": True,
        "connected": manager.connected,
        "connection_error": manager.connection_error,
        "busy": manager.is_busy(),
        "queue": manager.arr_queue.summary(),
        "job": manager.latest_job_info(),
        "safety": manager.safety_status(),
        "plex": manager.plex_info(),
    }


@app.post("/api/reconnect")
async def reconnect(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    ok = await manager.reconnect()
    return {
        "ok": ok,
        "connected": manager.connected,
        "connection_error": manager.connection_error,
    }


# ── Libraries / seasons ───────────────────────────────────────────────

@app.post("/api/libraries")
async def libraries(request: Request, payload: dict = Body(...)):
    guard = _require_auth_json(request)
    if guard:
        return guard
    media_type = payload.get("media_type")
    if media_type not in ("movie", "show"):
        return JSONResponse({"ok": False, "error": "media_type must be 'movie' or 'show'."}, status_code=400)
    result = await manager.load_libraries(media_type, force=bool(payload.get("force")))
    return JSONResponse(result, status_code=200 if result.get("ok") else 502)


@app.get("/api/library-cache")
async def library_cache(request: Request):
    """When each cached Search list was read from Plex, its size, and whether it is still within the
    "library_cache_hours" setting. Cheap: lets a device see whether its copy is out of date."""
    guard = _require_auth_json(request)
    if guard:
        return guard
    return {"ok": True, **manager.library_cache_status()}


@app.post("/api/check")
async def check(request: Request, payload: dict = Body(...)):
    guard = _require_auth_json(request)
    if guard:
        return guard
    keys = payload.get("rating_keys") or ([payload["rating_key"]] if payload.get("rating_key") else [])
    try:
        keys = [int(k) for k in keys]
    except (TypeError, ValueError):
        keys = []
    if not keys:
        return JSONResponse({"ok": False, "error": "rating_keys is required."}, status_code=400)
    result = await manager.check(keys)
    return JSONResponse(result, status_code=200 if result.get("ok") else 502)


# ── Operations ────────────────────────────────────────────────────────

@app.post("/api/remove")
async def remove(request: Request, payload: dict = Body(...)):
    guard = _require_auth_json(request)
    if guard:
        return guard
    result = await manager.start_remove(payload, actor=_actor(request))
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@app.get("/api/stores")
async def stores(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    return {"ok": True, "stores": await asyncio.to_thread(manager.stores_status)}


@app.get("/api/queue")
async def queue(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    return {"ok": True, **manager.queue_list()}


@app.get("/api/queue/{task_id}/log")
async def queue_log(task_id: int, request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    return {"ok": True, "log": manager.arr_queue.log_of(task_id)}


@app.post("/api/queue/{task_id}/{action}")
async def queue_action(task_id: int, action: str, request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    if action == "retry":
        ok = manager.arr_queue.retry(task_id)
        manager._queue_wake()
    elif action == "cancel":
        ok = manager.arr_queue.cancel(task_id)
    else:
        return JSONResponse({"ok": False, "error": "Unknown action."}, status_code=400)
    return JSONResponse({"ok": ok, **({} if ok else {"error": "That task can't be changed now."})},
                        status_code=200 if ok else 409)


@app.post("/api/queue/clear")
async def queue_clear(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    return {"ok": True, "removed": manager.arr_queue.clear_finished()}


@app.get("/api/search-history")
async def search_history(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    return {"ok": True, "items": manager.search_history()}


@app.post("/api/search-history")
async def search_history_change(request: Request, payload: dict = Body(...)):
    guard = _require_auth_json(request)
    if guard:
        return guard
    action = payload.get("action", "add")
    if action == "add":
        items = manager.add_search(payload.get("query", ""))
    elif action == "remove":
        items = manager.remove_search(payload.get("query", ""))
    elif action == "clear":
        items = manager.clear_search_history()
    else:
        return JSONResponse({"ok": False, "error": "Unknown action."}, status_code=400)
    return {"ok": True, "items": items}


@app.get("/api/settings")
async def get_settings(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    return {"ok": True, "settings": manager.get_settings()}


@app.post("/api/settings")
async def set_settings(request: Request, payload: dict = Body(...)):
    guard = _require_auth_json(request)
    if guard:
        return guard
    try:
        return {"ok": True, "settings": manager.update_settings(payload)}
    except (ValueError, OSError) as e:
        return JSONResponse({"ok": False, "error": f"Could not save settings: {e}"}, status_code=400)


@app.get("/api/health")
async def health(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    try:
        libs = await asyncio.to_thread(manager.scan_libraries)
    except Exception as e:
        libs, err = [], str(e)
    else:
        err = None
    return {"ok": True, "libraries": libs, "error": err, "latest": manager.latest_scan()}


@app.post("/api/health/fix")
async def health_fix(request: Request, payload: dict = Body(...)):
    guard = _require_auth_json(request)
    if guard:
        return guard
    result = await manager.start_bulk(payload, actor=_actor(request))
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@app.post("/api/health/scan")
async def health_scan(request: Request, payload: dict = Body(...)):
    guard = _require_auth_json(request)
    if guard:
        return guard
    result = await manager.start_scan(payload)
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@app.get("/api/health/latest.csv")
async def health_csv(request: Request):
    if not _authed(request):
        return Response(status_code=401)
    data = manager.latest_scan()
    stamp = (data or {}).get("finished_at", "")[:10] or "none"
    return Response(manager.latest_scan_csv(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="plex-missing-{stamp}.csv"'})


@app.get("/api/activity")
async def activity(request: Request, limit: int = 200):
    guard = _require_auth_json(request)
    if guard:
        return guard
    return {"ok": True, "entries": manager.activity(max(1, min(limit, 1000)))}


@app.get("/api/image")
async def image(request: Request, src: str, w: int = 300, h: int = 450):
    if not _authed(request):
        return Response(status_code=401)
    w, h = max(40, min(w, 1600)), max(40, min(h, 1600))
    try:
        content, ctype = await manager.image(src, w, h)
    except ForbiddenPlexRequest:
        return Response(status_code=400)
    except Exception:
        return Response(status_code=404)
    return Response(content, media_type=ctype,
                    headers={"Cache-Control": "private, max-age=86400"})


@app.post("/api/cancel")
async def cancel(request: Request):
    guard = _require_auth_json(request)
    if guard:
        return guard
    job = manager._active_job
    if job and not job.done:
        job.cancelled = True  # the executor stops after the file it is working on
        return {"ok": True}
    return {"ok": False, "error": "No active job to cancel."}


# ── SSE event stream ──────────────────────────────────────────────────

@app.get("/api/events/{job_id}")
async def events(request: Request, job_id: str):
    if not _authed(request):
        return JSONResponse({"ok": False, "error": "Not authenticated."}, status_code=401)

    job = manager.get_job(job_id)
    if not job:
        return JSONResponse({"ok": False, "error": "Unknown job id."}, status_code=404)

    # Resume point: explicit ?after=<seq> from our client, else the standard
    # Last-Event-ID header the browser sends on its own auto-reconnect.
    raw_after = request.query_params.get("after") or request.headers.get("last-event-id") or "0"
    try:
        after = max(0, int(raw_after))
    except ValueError:
        after = 0

    async def event_stream():
        # Replay anything after `after`, then stream live. Heartbeats keep
        # proxies from closing an idle connection.
        q = job.subscribe(after)
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue

                event = msg.get("event", "message")
                data = msg.get("data", "")
                payload = data if isinstance(data, str) else json.dumps(data)
                # SSE frames: id lets the client resume; split multi-line data safely.
                yield f"id: {msg['seq']}\n"
                yield f"event: {event}\n"
                for line in str(payload).splitlines() or [""]:
                    yield f"data: {line}\n"
                yield "\n"

                if event == "done":
                    break
        finally:
            job.unsubscribe(q)

    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",  # disable nginx buffering if proxied
    }
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)


# ── Health ────────────────────────────────────────────────────────────

@app.get("/healthz")
async def healthz():
    return Response("ok", media_type="text/plain")
