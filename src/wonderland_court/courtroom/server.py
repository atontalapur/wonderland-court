"""FastAPI server, REST API, SSE live/replay streaming, and SPA static serving."""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import sys
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import uvicorn
from fastapi import APIRouter, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Receive, Scope, Send

from .db_reader import CourtReadDB
from .models import (
    CalibrationSummary,
    HeatmapData,
    RemediationAdviceView,
    RetrialComparisonView,
    RunBundle,
)
from .rate_limit import IPRateLimiter
from .replay import ReplayStore
from .sse import resolve_after_seq, stream_latest_live_events, stream_live_events
from .studio import LocalStudioManager, StartRetrialRequest, StartTrialRequest

DEFAULT_DB_PATH = Path(".court/court.db")
DEFAULT_STATIC_DIR = Path(__file__).resolve().parent / "static"

# Host header names of this machine, as a browser on it sends them.
LOOPBACK_HOST_HEADERS = ("localhost", "127.0.0.1", "[::1]")


def allowed_hosts_for(bind_host: str) -> list[str] | None:
    """The Host headers to accept when bound to `bind_host`, or None for any.

    A loopback bind is only reachable from this machine, so a request naming another host is
    a page that re-pointed its own domain at 127.0.0.1 (DNS rebinding). Any other bind may be
    reached under names the server can't know, so Host isn't checked there.
    """
    if bind_host != "localhost":
        try:
            if not ipaddress.ip_address(bind_host).is_loopback:
                return None
        except ValueError:
            return None
    names = {*LOOPBACK_HOST_HEADERS, f"[{bind_host}]" if ":" in bind_host else bind_host}
    return sorted(names)


_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _client_ip_from_scope(scope: Scope) -> str:
    client = scope.get("client")
    if isinstance(client, tuple | list) and len(client) >= 1 and isinstance(client[0], str):
        return client[0]
    return "unknown"


def _client_ip_from_request(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class _APIRateLimitMiddleware:
    """Pure ASGI middleware enforcing per-IP 60s `/api/*` rate limits without SSE buffering."""

    def __init__(self, app: ASGIApp, limiter: IPRateLimiter) -> None:
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        if path == "/api" or path.startswith("/api/"):
            client_ip = _client_ip_from_scope(scope)
            allowed, retry_after = self.limiter.check_request(client_ip)
            if not allowed:
                body = json.dumps({"detail": "Rate limit exceeded. Too many requests."}).encode(
                    "utf-8"
                )
                headers: list[tuple[bytes, bytes]] = [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"retry-after", str(retry_after).encode("ascii")),
                ]
                await send({"type": "http.response.start", "status": 429, "headers": headers})
                await send({"type": "http.response.body", "body": body, "more_body": False})
                return

        await self.app(scope, receive, send)


TOKEN_ENV = "COURT_TOKEN"
TOKEN_COOKIE = "court_token"
TOKEN_PARAM = "token"
_TOKEN_IN_URL = re.compile(rf"([?&]{TOKEN_PARAM}=)[^&\s]*")
_NO_TOKEN_PAGE = (
    "401: this Courtroom needs its access token.\n\n"
    "Open the URL that `court serve` printed when it started (it ends in ?token=...), "
    "or send the token as `Authorization: Bearer <token>`.\n"
)


def auth_token_for(bind_host: str) -> str | None:
    """The access token for a bind address: none on loopback, else `COURT_TOKEN` or a new one."""
    if allowed_hosts_for(bind_host) is not None:
        return None
    return os.environ.get(TOKEN_ENV) or secrets.token_urlsafe(32)


def redact_token_in_access_log(record: logging.LogRecord) -> bool:
    """A logging filter for `uvicorn.access`, which logs the query string of every request."""
    if isinstance(record.args, tuple):
        record.args = tuple(
            _TOKEN_IN_URL.sub(r"\1REDACTED", arg) if isinstance(arg, str) else arg
            for arg in record.args
        )
    return True


class _TokenAuthMiddleware:
    """Requires the access token on every request, as Jupyter does.

    The token is accepted as `Authorization: Bearer <token>` or as the `court_token` cookie.
    A page load with `?token=<token>` stores that cookie and redirects to the same URL
    without the token, so the UI's own requests and SSE streams carry it. Without a token,
    `/api/health` answers only that the server is up, the rest of `/api` answers 401 JSON
    and a page load gets a plain 401 page.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._token = token.encode("utf-8")

    def _matches(self, candidate: str | None) -> bool:
        return candidate is not None and hmac.compare_digest(candidate.encode("utf-8"), self._token)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        scheme, _, credentials = headers.get("authorization", "").partition(" ")
        bearer = credentials.strip() if scheme.lower() == "bearer" else None
        cookie = cookie_parser(headers.get("cookie", "")).get(TOKEN_COOKIE)
        if self._matches(bearer) or self._matches(cookie):
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        is_api = path == "/api" or path.startswith("/api/")
        response: Response
        if path == "/api/health":
            response = JSONResponse({"status": "ok"})
        elif is_api:
            response = JSONResponse(
                status_code=401,
                content={"detail": "Access token required."},
                headers={"WWW-Authenticate": "Bearer"},
            )
        else:
            query = parse_qsl(scope.get("query_string", b"").decode("latin-1"), True)
            given = [value for name, value in query if name == TOKEN_PARAM]
            if scope["method"] == "GET" and any(self._matches(value) for value in given):
                rest = urlencode([(name, value) for name, value in query if name != TOKEN_PARAM])
                here = "/" + path.lstrip("/")  # never a //host redirect
                response = RedirectResponse(f"{here}?{rest}" if rest else here, status_code=303)
                response.set_cookie(
                    TOKEN_COOKIE, self._token.decode("utf-8"), httponly=True, samesite="strict"
                )
            else:
                response = PlainTextResponse(_NO_TOKEN_PAGE, status_code=401)
        await response(scope, receive, send)


_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class _SameOriginMiddleware:
    """Answers 403 to a state-changing request that a page on another origin sent (CSRF).

    A browser adds `Origin` to every cross-site POST, and sends one without a body or a JSON
    content type with no preflight. Requests without `Origin`, such as curl's, pass.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in _READ_METHODS:
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            if origin is not None and (
                urlsplit(origin).netloc.lower() != headers.get("host", "").lower()
            ):
                refusal = JSONResponse(
                    status_code=403, content={"detail": "Cross-origin request refused."}
                )
                await refusal(scope, receive, send)
                return

        await self.app(scope, receive, send)


def _guarded_sse_response(
    client_ip: str,
    limiter: IPRateLimiter,
    stream: AsyncIterator[str],
) -> StreamingResponse:
    if not limiter.acquire_sse(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Too many concurrent SSE streams for this IP.",
            headers={"Retry-After": "5"},
        )

    async def _iterate() -> AsyncIterator[str]:
        try:
            async for frame in stream:
                yield frame
        finally:
            limiter.release_sse(client_ip)

    try:
        return StreamingResponse(
            _iterate(),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )
    except Exception:
        limiter.release_sse(client_ip)
        raise


def create_app(
    *,
    db_path: Path | None = None,
    replay_path: Path | None = None,
    speed: float = 4.0,
    max_requests_per_min: int = 120,
    max_sse_per_ip: int = 3,
    static_dir: Path | None = None,
    allowed_hosts: Sequence[str] | None = None,
    auth_token: str | None = None,
) -> FastAPI:
    """Create and configure the Courtroom FastAPI application.

    `allowed_hosts` lists the Host headers to serve. Any other gets a 400. None serves all.
    `auth_token` is required from every caller when set (see `_TokenAuthMiddleware`).
    """
    app = FastAPI(title="Wonderland Court — Courtroom", version="0.1.0")
    limiter = IPRateLimiter(
        max_requests_per_min=max_requests_per_min,
        max_sse_per_ip=max_sse_per_ip,
    )
    resolved_db_path = db_path if db_path is not None else DEFAULT_DB_PATH
    reader = CourtReadDB(resolved_db_path)
    studio = LocalStudioManager(resolved_db_path)
    replay_store = ReplayStore(replay_path) if replay_path is not None else None
    resolved_static_dir = static_dir if static_dir is not None else DEFAULT_STATIC_DIR

    app.state.limiter = limiter
    app.state.reader = reader
    app.state.studio = studio
    app.state.replay_store = replay_store
    app.state.replay_speed = speed
    app.state.static_dir = resolved_static_dir

    app.add_middleware(_SameOriginMiddleware)
    if auth_token is not None:
        # Inside the rate limiter, so guesses at the API token are limited too.
        app.add_middleware(_TokenAuthMiddleware, token=auth_token)
    app.add_middleware(_APIRateLimitMiddleware, limiter=limiter)
    if allowed_hosts is not None:
        # Added last, so it runs first: a rebound request never reaches a route.
        app.add_middleware(
            TrustedHostMiddleware, allowed_hosts=list(allowed_hosts), www_redirect=False
        )

    api = APIRouter(prefix="/api")

    async def _resolve_run_id(run_id: str) -> str:
        if replay_store is not None:
            if run_id in (replay_store.run_id, "latest"):
                return replay_store.run_id
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
        if run_id == "latest":
            latest = await reader.get_latest_run_id()
            if latest is None:
                raise HTTPException(status_code=404, detail="No runs available.")
            return latest
        return run_id

    async def _load_bundle(run_id: str) -> RunBundle:
        resolved = await _resolve_run_id(run_id)
        if replay_store is not None:
            return replay_store.bundle
        bundle = await reader.get_run_bundle(resolved)
        if bundle is None:
            raise HTTPException(status_code=404, detail=f"Run '{resolved}' not found.")
        return bundle

    @api.get("/health")
    async def health() -> dict[str, Any]:
        db_ready = await reader.is_ready()
        active_job = studio.get_active_job()
        active_run_id = active_job.run_id if active_job and active_job.status == "running" else None
        return {
            "status": "ok",
            "mode": "replay" if replay_store is not None else "live",
            "db_ready": db_ready,
            "replay_speed": speed,
            "studio_enabled": replay_store is None,
            "active_run_id": active_run_id,
        }

    @api.get("/studio/options")
    async def studio_options() -> dict[str, Any]:
        if replay_store is not None:
            raise HTTPException(status_code=400, detail="Local studio is disabled in replay mode.")
        return studio.get_options()

    @api.post("/studio/trials")
    async def studio_start_trial(req: StartTrialRequest) -> dict[str, Any]:
        if replay_store is not None:
            raise HTTPException(status_code=400, detail="Local studio is disabled in replay mode.")
        try:
            job = await studio.start_trial(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return job.to_dict()

    @api.get("/studio/jobs/{job_id}")
    async def studio_get_job(job_id: str) -> dict[str, Any]:
        job = studio.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
        return job.to_dict()

    @api.post("/studio/runs/{run_id}/advise")
    async def studio_advise(run_id: str) -> dict[str, Any]:
        if replay_store is not None:
            raise HTTPException(status_code=400, detail="Local studio is disabled in replay mode.")
        resolved = await _resolve_run_id(run_id)
        try:
            return await studio.run_advise(resolved)
        except (FileNotFoundError, LookupError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Caterpillar advice failed: {type(exc).__name__}: {exc}",
            ) from exc

    @api.post("/studio/runs/{run_id}/retrial")
    async def studio_retrial(
        run_id: str,
        req: StartRetrialRequest | None = None,
    ) -> dict[str, Any]:
        if replay_store is not None:
            raise HTTPException(status_code=400, detail="Local studio is disabled in replay mode.")
        resolved = await _resolve_run_id(run_id)
        try:
            job = await studio.start_retrial(
                resolved,
                defense=req.defense if req is not None else None,
            )
        except (FileNotFoundError, LookupError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return job.to_dict()

    @api.get("/runs")
    async def list_runs() -> dict[str, list[dict[str, Any]]]:
        if replay_store is not None:
            return {"runs": [replay_store.bundle.summary.model_dump(mode="json")]}
        runs = await reader.list_runs()
        return {"runs": [r.model_dump(mode="json") for r in runs]}

    @api.get("/runs/{run_id}/bundle")
    async def get_run_bundle(run_id: str) -> dict[str, Any]:
        bundle = await _load_bundle(run_id)
        return bundle.model_dump(mode="json")

    @api.get("/runs/{run_id}/events")
    async def get_run_events(
        run_id: str,
        after_seq: int = -1,
        limit: int = Query(default=500, ge=1, le=5000),
    ) -> dict[str, list[dict[str, Any]]]:
        resolved = await _resolve_run_id(run_id)
        if replay_store is not None:
            events = replay_store.get_events_after(after_seq=after_seq, limit=limit)
        else:
            events = await reader.get_events_after(resolved, after_seq=after_seq, limit=limit)
        return {"events": [ev.model_dump(mode="json") for ev in events]}

    @api.get("/runs/{run_id}/standings")
    async def get_run_standings(run_id: str) -> dict[str, Any]:
        bundle = await _load_bundle(run_id)
        return {
            "run_id": bundle.summary.run_id,
            "standings": [s.model_dump(mode="json") for s in bundle.standings],
        }

    @api.get("/runs/{run_id}/heatmap")
    async def get_run_heatmap(run_id: str) -> dict[str, Any]:
        bundle = await _load_bundle(run_id)
        heatmap: HeatmapData = bundle.heatmap
        return heatmap.model_dump(mode="json")

    @api.get("/runs/{run_id}/calibration")
    async def get_run_calibration(run_id: str) -> dict[str, Any] | None:
        resolved = await _resolve_run_id(run_id)
        cal: CalibrationSummary | None
        if replay_store is not None:
            cal = replay_store.bundle.calibration
        else:
            cal = await reader.get_calibration(resolved)
        return cal.model_dump(mode="json") if cal is not None else None

    @api.get("/runs/{run_id}/advice")
    async def get_run_advice(run_id: str) -> dict[str, Any] | None:
        resolved = await _resolve_run_id(run_id)
        adv: RemediationAdviceView | None
        if replay_store is not None:
            adv = replay_store.bundle.advice
        else:
            adv = await reader.get_advice(resolved)
        return adv.model_dump(mode="json") if adv is not None else None

    @api.get("/runs/{run_id}/retrial-diff")
    async def get_run_retrial_diff(run_id: str) -> dict[str, Any] | None:
        resolved = await _resolve_run_id(run_id)
        diff: RetrialComparisonView | None
        if replay_store is not None:
            diff = replay_store.bundle.retrial
        else:
            diff = await reader.get_retrial_diff(resolved)
        return diff.model_dump(mode="json") if diff is not None else None

    @api.get("/runs/{run_id}/stream")
    async def stream_run(
        run_id: str,
        request: Request,
        after_seq: int = -1,
        stream_speed: float | None = Query(default=None, alias="speed", gt=0.0),
        max_delay: float = Query(default=1.2, ge=0.0, le=10.0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        effective_after = resolve_after_seq(after_seq=after_seq, last_event_id=last_event_id)
        client_ip = _client_ip_from_request(request)

        if replay_store is not None:
            if run_id not in (replay_store.run_id, "latest"):
                raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
            effective_speed = stream_speed if stream_speed is not None else speed
            stream = replay_store.stream_events(
                speed=effective_speed,
                from_seq=effective_after,
                max_delay=max_delay,
            )
        else:
            resolved = await _resolve_run_id(run_id)
            stream = stream_live_events(reader, resolved, after_seq=effective_after)

        return _guarded_sse_response(client_ip, limiter, stream)

    @api.get("/stream/latest")
    async def stream_latest(
        request: Request,
        after_seq: int = -1,
        stream_speed: float | None = Query(default=None, alias="speed", gt=0.0),
        max_delay: float = Query(default=1.2, ge=0.0, le=10.0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        effective_after = resolve_after_seq(after_seq=after_seq, last_event_id=last_event_id)
        client_ip = _client_ip_from_request(request)

        if replay_store is not None:
            effective_speed = stream_speed if stream_speed is not None else speed
            stream = replay_store.stream_events(
                speed=effective_speed,
                from_seq=effective_after,
                max_delay=max_delay,
            )
        else:
            stream = stream_latest_live_events(reader, after_seq=effective_after)

        return _guarded_sse_response(client_ip, limiter, stream)

    @api.get("/replay/stream")
    async def stream_replay(
        request: Request,
        stream_speed: float | None = Query(default=None, alias="speed", gt=0.0),
        from_seq: int = -1,
        max_delay: float = Query(default=1.2, ge=0.0, le=10.0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        if replay_store is None:
            raise HTTPException(status_code=404, detail="Replay mode is not enabled.")
        effective_after = resolve_after_seq(after_seq=from_seq, last_event_id=last_event_id)
        effective_speed = stream_speed if stream_speed is not None else speed
        client_ip = _client_ip_from_request(request)
        stream = replay_store.stream_events(
            speed=effective_speed,
            from_seq=effective_after,
            max_delay=max_delay,
        )
        return _guarded_sse_response(client_ip, limiter, stream)

    app.include_router(api)

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> Response:
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})

        index_file = resolved_static_dir / "index.html"
        if not index_file.is_file():
            return HTMLResponse(
                content=(
                    "<!doctype html><html><head><title>Wonderland Court</title></head>"
                    "<body><h1>Wonderland Court — Courtroom API</h1>"
                    "<p>Frontend static bundle is not built yet. "
                    "Check <a href='/api/health'>/api/health</a>.</p></body></html>"
                ),
                status_code=200,
            )

        if full_path:
            static_root = resolved_static_dir.resolve()
            candidate = (static_root / full_path).resolve()
            if candidate.is_relative_to(static_root) and candidate.is_file():
                return FileResponse(candidate)

        return FileResponse(index_file)

    return app


def run_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    replay: Path | None = None,
    speed: float = 4.0,
    db_path: Path | None = None,
) -> None:
    """Start the Courtroom FastAPI server with uvicorn.

    A bind that other machines can reach needs an access token: `COURT_TOKEN`, or a random
    one. The URL that carries it is printed once, to stderr.
    """
    token = auth_token_for(host)
    app = create_app(
        db_path=db_path,
        replay_path=replay,
        speed=speed,
        allowed_hosts=allowed_hosts_for(host),
        auth_token=token,
    )
    if token is not None:
        logging.getLogger("uvicorn.access").addFilter(redact_token_in_access_log)
        shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        shown = f"[{shown}]" if ":" in shown else shown
        print(
            f"The Courtroom is reachable from other machines, so it needs an access token.\n"
            f"Open: http://{shown}:{port}/?{TOKEN_PARAM}={token}\n"
            f"For the API, send it as `Authorization: Bearer <token>`.",
            file=sys.stderr,
        )
    uvicorn.run(app, host=host, port=port)


class _CourtServerRunner:
    """Adapter satisfying `wonderland_court.registry.ServerRunner`."""

    def __init__(self, *, db_path: Path) -> None:
        self._db_path = db_path

    def serve(self, host: str, port: int, replay: Path | None, speed: float) -> None:
        run_server(host=host, port=port, replay=replay, speed=speed, db_path=self._db_path)


def build_server_runner(*, config: Any, client: Any) -> _CourtServerRunner:
    """Factory used by `wonderland_court.registry.load_server_runner`."""
    _ = client
    db_path = getattr(config, "db_path", Path(".court/court.db"))
    return _CourtServerRunner(db_path=db_path)
