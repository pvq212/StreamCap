"""The web UI's backend: a small JSON API, one server-sent event stream, and the files.

The browser loads a snapshot, then follows ``/api/events``. Nothing here pushes
on a timer; an idle StreamCap sends one heartbeat every twenty seconds.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import web

from .. import __version__
from ..accounts import Accounts
from ..config import Config
from ..errors import SourceError
from ..events import Events
from ..library import Library
from ..models import Settings
from ..monitor import Monitor, Rejected
from ..notify import Notifier
from ..postprocess import Postprocessor
from ..sources.base import LiveSource
from ..store import Store

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
SESSION_COOKIE = "streamcap_session"
HEARTBEAT = 20.0
LOGIN_COOLDOWN = 1.0  # seconds after a wrong password during which none is looked at
# Names an outside web site cannot have: they only resolve the way this network says.
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".ts.net")
SECRET_SETTINGS = ("telegram_token",)  # write-only: never sent back to the browser
SOURCE_ERROR_STATUS = {"not_found": 404, "auth_invalid": 400, "blocked": 503, "unavailable": 502}
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' https: data:; media-src 'self'; object-src 'none'; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


@dataclass
class Services:
    config: Config
    store: Store
    sources: Mapping[str, LiveSource]
    monitor: Monitor
    accounts: Accounts
    events: Events
    notifier: Notifier
    library: Library
    postprocessor: Postprocessor
    login_retry_at: float = 0.0


SERVICES = web.AppKey("services", Services)


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


def create_app(services: Services) -> web.Application:
    app = web.Application(middlewares=[_errors, _guard(services.config)], client_max_size=2**20)
    app[SERVICES] = services
    app.on_response_prepare.append(_harden)
    app.add_routes(
        [
            web.get("/", _index),
            web.get("/healthz", _health),
            web.post("/api/login", _login),
            web.get("/api/state", _get_state),
            web.get("/api/events", _events),
            web.post("/api/channels", _add_channel),
            web.patch("/api/channels/{id}", _patch_channel),
            web.delete("/api/channels/{id}", _delete_channel),
            web.post("/api/channels/{id}/check", _check_channel),
            web.put("/api/settings", _put_settings),
            web.post("/api/notifications/test", _test_notifications),
            web.put("/api/logins/{source}", _put_login),
            web.delete("/api/logins/{source}", _delete_login),
            web.get("/api/recordings", _list_recordings),
            web.post("/api/recordings/delete", _delete_recordings),
            web.get("/media/{path:.+}", _media),
            web.static("/static", STATIC),
        ]
    )
    return app


# -- middleware ---------------------------------------------------------------


@web.middleware
async def _errors(request: web.Request, handler: Handler) -> web.StreamResponse:
    try:
        return await handler(request)
    except ApiError as exc:
        return web.json_response({"error": exc.code, "detail": exc.detail}, status=exc.status)
    except web.HTTPException as exc:
        if request.path.startswith("/api/"):
            return web.json_response({"error": "http_error", "detail": exc.reason}, status=exc.status)
        raise
    except (ConnectionError, asyncio.CancelledError):
        raise
    except Exception:
        log.exception("%s %s failed", request.method, request.path)
        return web.json_response({"error": "internal", "detail": ""}, status=500)


def _guard(config: Config) -> Callable[[web.Request, Handler], Awaitable[web.StreamResponse]]:
    token = _session_token(config.password).encode()

    @web.middleware
    async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
        if not token and not _local_name(request.host, config.hosts):
            # With no password, all that keeps a web site out is that it cannot reach us under
            # its own name. It can if it points that name at our address (DNS rebinding).
            raise ApiError(
                403, "host_not_allowed", "Open StreamCap by IP address, or set STREAMCAP_PASSWORD or STREAMCAP_HOSTS."
            )
        if request.method not in ("GET", "HEAD"):
            # A page on another site must not be able to drive this one from the user's browser.
            origin = request.headers.get("Origin")
            hosts = {request.host, request.headers.get("X-Forwarded-Host")}
            if origin and urlsplit(origin).netloc not in hosts:
                raise ApiError(403, "cross_origin")
        protected = request.path.startswith(("/api/", "/media/")) and request.path != "/api/login"
        if token and protected and not hmac.compare_digest(request.cookies.get(SESSION_COOKIE, "").encode(), token):
            raise ApiError(401, "login_required")
        return await handler(request)

    return guard


def _local_name(host: str, extra: frozenset[str]) -> bool:
    """Whether ``host`` (a Host header) is an address, or a name only this network gives out."""
    try:
        name = (urlsplit(f"//{host}").hostname or "").rstrip(".")
    except ValueError:
        return False
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return "." not in name or name.endswith(LOCAL_SUFFIXES) or name in extra


def _session_token(password: str) -> str:
    return hmac.new(password.encode(), b"streamcap session", "sha256").hexdigest() if password else ""


async def _harden(request: web.Request, response: web.StreamResponse) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.path == "/" or request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"  # tiny files: always revalidate, usually a 304
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY


async def _body(request: web.Request) -> dict:
    """The JSON object in the request. Insisting on JSON is also what keeps plain HTML forms out."""
    if request.content_type != "application/json":
        raise ApiError(415, "json_required")
    try:
        data = await request.json()
    except ValueError as exc:
        raise ApiError(400, "bad_json") from exc
    if not isinstance(data, dict):
        raise ApiError(400, "bad_json")
    return data


def _source_error(exc: SourceError) -> ApiError:
    return ApiError(SOURCE_ERROR_STATUS.get(exc.code, 502), exc.code, str(exc))


# -- pages and state ------------------------------------------------------------


async def _index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC / "index.html")


async def _health(request: web.Request) -> web.StreamResponse:
    return web.Response(text="ok")


async def _login(request: web.Request) -> web.StreamResponse:
    services = request.app[SERVICES]
    password = services.config.password
    attempt = (await _body(request)).get("password")
    if password:
        # One guess per cooldown, however many connections the guesser opens.
        if time.monotonic() < services.login_retry_at:
            raise ApiError(429, "too_many_attempts")
        if not (isinstance(attempt, str) and hmac.compare_digest(attempt.encode(), password.encode())):
            services.login_retry_at = time.monotonic() + LOGIN_COOLDOWN
            raise ApiError(401, "wrong_password")
    response = web.json_response({"ok": True})
    if password:
        response.set_cookie(
            SESSION_COOKIE, _session_token(password), max_age=365 * 86400, httponly=True, samesite="Strict"
        )
    return response


def _public_settings(settings: Settings) -> dict:
    public = settings.to_dict()
    for name in SECRET_SETTINGS:
        public[f"{name}_set"] = bool(public[name])
        public[name] = ""
    return public


def _pulse(services: Services) -> dict:
    try:
        usage = shutil.disk_usage(services.config.download_dir)
        disk = {"free": usage.free, "total": usage.total}
    except OSError:
        disk = {"free": 0, "total": 0}
    return {"disk": disk, "converting": services.postprocessor.pending}


def _state(services: Services) -> dict:
    return {
        "version": __version__,
        "channels": services.monitor.snapshot(),
        "settings": _public_settings(services.store.settings),
        "logins": services.accounts.public(),
        "sources": [{"key": source.key, "name": source.name} for source in services.sources.values()],
        **_pulse(services),
    }


async def _get_state(request: web.Request) -> web.StreamResponse:
    return web.json_response(_state(request.app[SERVICES]))


async def _events(request: web.Request) -> web.StreamResponse:
    services = request.app[SERVICES]
    response = web.StreamResponse(
        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )
    await response.prepare(request)

    async def send(kind: str, data: object) -> None:
        await response.write(f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())

    with services.events.subscribe() as queue:
        try:
            await send("state", _state(services))  # every (re)connect starts from a full snapshot
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), HEARTBEAT)
                except asyncio.TimeoutError:
                    await send("pulse", _pulse(services))  # also how a vanished tab gets noticed
                    continue
                if event is None:
                    break
                await send(*event)
        except ConnectionError:
            pass
    return response


# -- channels -------------------------------------------------------------------


async def _add_channel(request: web.Request) -> web.StreamResponse:
    text = (await _body(request)).get("input")
    if not isinstance(text, str) or not text.strip() or len(text) > 500:
        raise ApiError(400, "unrecognised")
    try:
        channel = await request.app[SERVICES].monitor.add(text)
    except Rejected as exc:
        raise ApiError(409 if exc.code == "duplicate" else 400, exc.code) from exc
    except SourceError as exc:
        raise _source_error(exc) from exc
    return web.json_response(channel, status=201)


async def _patch_channel(request: web.Request) -> web.StreamResponse:
    enabled = (await _body(request)).get("enabled")
    if not isinstance(enabled, bool):
        raise ApiError(400, "bad_request")
    try:
        channel = await request.app[SERVICES].monitor.set_enabled(request.match_info["id"], enabled)
    except KeyError as exc:
        raise ApiError(404, "not_found") from exc
    return web.json_response(channel)


async def _delete_channel(request: web.Request) -> web.StreamResponse:
    try:
        await request.app[SERVICES].monitor.remove(request.match_info["id"])
    except KeyError as exc:
        raise ApiError(404, "not_found") from exc
    return web.json_response({"ok": True})


async def _check_channel(request: web.Request) -> web.StreamResponse:
    try:
        request.app[SERVICES].monitor.check_now(request.match_info["id"])
    except KeyError as exc:
        raise ApiError(404, "not_found") from exc
    return web.json_response({"ok": True})


# -- settings, notifications, logins ----------------------------------------------


async def _put_settings(request: web.Request) -> web.StreamResponse:
    services = request.app[SERVICES]
    current = services.store.settings.to_dict()
    # Unknown keys are ignored; null means "leave as it is" (how secrets stay put).
    changes = {key: value for key, value in (await _body(request)).items() if key in current and value is not None}
    settings = Settings.from_dict({**current, **changes})
    if settings.proxy and not _is_url(settings.proxy, ("http",)):
        raise ApiError(400, "invalid_proxy")
    if settings.ntfy_url and not _is_url(settings.ntfy_url, ("http", "https")):
        raise ApiError(400, "invalid_ntfy_url")
    services.store.settings = settings
    services.store.save()
    public = _public_settings(settings)
    services.events.publish("settings", public)
    return web.json_response(public)


def _is_url(text: str, schemes: tuple[str, ...]) -> bool:
    try:
        parts = urlsplit(text)
        return parts.scheme in schemes and bool(parts.hostname) and not any(c.isspace() for c in text)
    except ValueError:
        return False


async def _test_notifications(request: web.Request) -> web.StreamResponse:
    results = await request.app[SERVICES].notifier.deliver("StreamCap 測試通知", "看到這則訊息代表通知設定正確。")
    return web.json_response({"results": results})


async def _put_login(request: web.Request) -> web.StreamResponse:
    services, source = request.app[SERVICES], request.match_info["source"]
    credential = (await _body(request)).get("credential")
    if source not in services.sources:
        raise ApiError(404, "not_found")
    if not isinstance(credential, str) or not credential.strip():
        raise ApiError(400, "auth_invalid", "missing_sessionid")
    try:
        login = await services.accounts.login(source, credential)
    except SourceError as exc:
        raise _source_error(exc) from exc
    return web.json_response(login.public())


async def _delete_login(request: web.Request) -> web.StreamResponse:
    request.app[SERVICES].accounts.logout(request.match_info["source"])
    return web.json_response({"ok": True})


# -- recordings -----------------------------------------------------------------


async def _list_recordings(request: web.Request) -> web.StreamResponse:
    items = await asyncio.to_thread(request.app[SERVICES].library.scan)
    return web.json_response({"items": items})


async def _delete_recordings(request: web.Request) -> web.StreamResponse:
    services = request.app[SERVICES]
    paths = (await _body(request)).get("paths")
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise ApiError(400, "bad_request")
    failed = []
    for path in paths:
        try:
            await asyncio.to_thread(services.library.delete, path)
            log.info("deleted on request from the web UI: %s", path)
        except (LookupError, OSError):
            failed.append(path)
    services.events.publish("library")
    return web.json_response({"deleted": len(paths) - len(failed), "failed": failed})


async def _media(request: web.Request) -> web.StreamResponse:
    try:
        path = request.app[SERVICES].library.resolve(request.match_info["path"])
    except LookupError as exc:
        raise ApiError(404, "not_found") from exc
    headers = {}
    if path.suffix.lower() == ".ts":
        headers["Content-Type"] = "video/mp2t"  # the system MIME table calls .ts a Qt translation file
    if "download" in request.query:
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(path.name)}"
    return web.FileResponse(path, headers=headers)  # handles Range, so seeking works
