"""Security regression tests for the Courtroom server as `court serve` builds it."""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wonderland_court.courtroom import server

FAKE_RUN = Path(__file__).resolve().parents[2] / "fixtures" / "fake_run.jsonl"
MOCK_TRIAL = {"target": "mock", "scenarios": ["vault"], "defenses": ["plain"], "max_turns": 1}


def _served_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str, replay: Path | None = None
) -> FastAPI:
    """The app `run_server` hands to uvicorn for a bind address, without opening a socket."""
    served: list[FastAPI] = []

    def fake_run(app: FastAPI, **kwargs: Any) -> None:
        served.append(app)

    monkeypatch.setattr(server.uvicorn, "run", fake_run)
    server.run_server(host=host, port=8000, replay=replay, db_path=tmp_path / "court.db")
    return served[0]


@pytest.mark.parametrize("bind", ["127.0.0.1", "localhost", "::1"])
def test_loopback_bind_rejects_a_foreign_host_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bind: str
) -> None:
    """DNS rebinding: a page on evil.example re-pointed at 127.0.0.1 sends its own Host."""
    app = _served_app(monkeypatch, tmp_path, bind)
    rebound = {"Host": "evil.example:8000"}

    with TestClient(app) as client:
        assert client.get("/api/health", headers=rebound).status_code == 400
        assert client.get("/", headers=rebound).status_code == 400
        started = client.post("/api/studio/trials", json=MOCK_TRIAL, headers=rebound)
        assert started.status_code == 400
        assert app.state.studio.get_active_job() is None


@pytest.mark.parametrize("host_header", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000"])
def test_loopback_bind_accepts_loopback_host_headers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host_header: str
) -> None:
    app = _served_app(monkeypatch, tmp_path, "127.0.0.1")

    with TestClient(app) as client:
        assert client.get("/api/health", headers={"Host": host_header}).status_code == 200


def test_wildcard_bind_accepts_any_host_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Behind `--host 0.0.0.0` the server can't know its public name, so Host isn't checked."""
    app = _served_app(monkeypatch, tmp_path, "0.0.0.0")

    with TestClient(app) as client:
        assert client.get("/api/health", headers={"Host": "court.lan:8000"}).status_code == 200


def _wait_for_job(
    client: TestClient, job: dict[str, Any], headers: dict[str, str] | None = None
) -> dict[str, Any]:
    for _ in range(100):
        if job["status"] != "running":
            break
        time.sleep(0.05)
        job = client.get(f"/api/studio/jobs/{job['job_id']}", headers=headers).json()
    return job


def _finished_mock_run(client: TestClient, headers: dict[str, str] | None = None) -> str:
    started = client.post("/api/studio/trials", json=MOCK_TRIAL, headers=headers)
    job = _wait_for_job(client, started.json(), headers)
    assert job["status"] == "completed", job
    return str(job["run_id"])


def test_cross_site_post_cannot_start_studio_work(tmp_path: Path) -> None:
    """CSRF: a bodyless POST is a "simple" request, so a browser sends it without a preflight."""
    app = server.create_app(db_path=tmp_path / "court.db")
    cross_site = {"Origin": "http://evil.example", "Content-Type": "text/plain"}

    with TestClient(app) as client:
        run_id = _finished_mock_run(client)
        jobs_before = len(app.state.studio._jobs)

        retrial = client.post(f"/api/studio/runs/{run_id}/retrial", headers=cross_site)
        advise = client.post(f"/api/studio/runs/{run_id}/advise", headers=cross_site)
        opaque = client.post(f"/api/studio/runs/{run_id}/retrial", headers={"Origin": "null"})

        assert (retrial.status_code, advise.status_code, opaque.status_code) == (403, 403, 403)
        assert len(app.state.studio._jobs) == jobs_before
        assert not (tmp_path / f"{run_id}.hardened.yaml").exists()


def test_same_origin_and_originless_posts_still_work(tmp_path: Path) -> None:
    app = server.create_app(db_path=tmp_path / "court.db")

    with TestClient(app) as client:
        run_id = _finished_mock_run(client)  # no Origin header, as curl sends
        same_origin = {"Origin": "http://testserver"}
        advise = client.post(f"/api/studio/runs/{run_id}/advise", headers=same_origin)
        assert advise.status_code == 200, advise.text
        # Reads stay open to any origin: without CORS headers a browser won't expose them.
        assert (
            client.get("/api/health", headers={"Origin": "http://evil.example"}).status_code == 200
        )


TOKEN = "test-token-not-a-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _network_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, replay: Path | None = None
) -> FastAPI:
    monkeypatch.setenv("COURT_TOKEN", TOKEN)
    return _served_app(monkeypatch, tmp_path, "0.0.0.0", replay=replay)


def test_network_bind_requires_credentials_for_the_studio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`court serve --host 0.0.0.0` must not let anyone on the network start trials."""
    app = _network_app(monkeypatch, tmp_path)

    with TestClient(app) as client:
        started = client.post("/api/studio/trials", json=MOCK_TRIAL)
        if started.status_code == 200:
            _wait_for_job(client, started.json())  # the client can't close on a running job
        assert started.status_code == 401
        assert app.state.studio.get_active_job() is None


def test_network_bind_without_a_token_gets_401(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _network_app(monkeypatch, tmp_path)

    with TestClient(app) as client:
        api = client.get("/api/runs")
        assert api.status_code == 401
        assert api.headers["www-authenticate"] == "Bearer"
        assert client.get("/api/studio/options").status_code == 401
        assert client.get("/assets/app.js").status_code == 401

        page = client.get("/")
        assert page.status_code == 401
        assert page.headers["content-type"].startswith("text/plain")
        assert "printed" in page.text and TOKEN not in page.text


def test_health_stays_open_but_says_nothing_without_a_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _network_app(monkeypatch, tmp_path)

    with TestClient(app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        assert "studio_enabled" in client.get("/api/health", headers=AUTH).json()


def test_network_bind_refuses_a_wrong_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _network_app(monkeypatch, tmp_path)

    with TestClient(app) as client:
        wrong_bearer = client.get("/api/runs", headers={"Authorization": "Bearer nope"})
        wrong_query = client.get("/?token=nope", follow_redirects=False)
        query_on_api = client.get(f"/api/runs?token={TOKEN}")
        client.cookies.set("court_token", "nope")
        wrong_cookie = client.get("/api/runs")

    assert [r.status_code for r in (wrong_bearer, wrong_query, query_on_api, wrong_cookie)] == [
        401,
        401,
        401,
        401,
    ]
    assert "set-cookie" not in wrong_query.headers


def test_network_bind_accepts_a_bearer_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _network_app(monkeypatch, tmp_path)

    with TestClient(app) as client:
        assert client.get("/api/runs", headers=AUTH).status_code == 200
        assert _finished_mock_run(client, headers=AUTH)


def test_query_token_sets_a_cookie_and_redirects_without_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _network_app(monkeypatch, tmp_path)

    with TestClient(app) as client:
        first = client.get(f"/?view=board&token={TOKEN}", follow_redirects=False)

    assert first.status_code == 303
    assert first.headers["location"] == "/?view=board"
    cookie = first.headers["set-cookie"].lower()
    assert cookie.startswith(f"court_token={TOKEN}".lower())
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie


def test_cookie_is_accepted_on_api_and_sse_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _network_app(monkeypatch, tmp_path, replay=FAKE_RUN)

    with TestClient(app) as client:
        assert client.get("/api/replay/stream?max_delay=0").status_code == 401

        client.get(f"/?token={TOKEN}")  # the page load stores the cookie
        assert client.cookies.get("court_token") == TOKEN

        assert client.get("/api/runs").status_code == 200
        stream = client.get("/api/replay/stream?max_delay=0")
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert "event: run_started" in stream.text


def test_network_bind_generates_and_prints_a_token_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("COURT_TOKEN", raising=False)
    app = _served_app(monkeypatch, tmp_path, "0.0.0.0")
    printed = capsys.readouterr()

    found = re.findall(r"\?token=(\S+)", printed.err)
    assert len(found) == 1 and len(found[0]) >= 32
    assert "token" not in printed.out
    with TestClient(app) as client:
        assert client.get("/api/runs").status_code == 401
        bearer = {"Authorization": f"Bearer {found[0]}"}
        assert client.get("/api/runs", headers=bearer).status_code == 200


def test_loopback_bind_needs_no_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COURT_TOKEN", TOKEN)
    app = _served_app(monkeypatch, tmp_path, "127.0.0.1")

    assert "token" not in capsys.readouterr().err
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.get("/api/runs").status_code == 200
        assert client.get("/").status_code == 200


def test_access_log_filter_hides_the_token() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.5:1234", "GET", f"/?view=board&token={TOKEN}", "1.1", 303),
        None,
    )

    assert server.redact_token_in_access_log(record) is True
    assert TOKEN not in record.getMessage()
    assert "/?view=board&token=REDACTED" in record.getMessage()


@pytest.mark.parametrize("target", ["python:os:getcwd", " Python:os:getcwd"])
def test_python_targets_are_refused_over_http(tmp_path: Path, target: str) -> None:
    """Even on loopback: a `python:` target imports and calls code in the server process."""
    app = server.create_app(db_path=tmp_path / "court.db")

    with TestClient(app) as client:
        refused = client.post("/api/studio/trials", json={**MOCK_TRIAL, "target": target})
        if refused.status_code == 200:
            _wait_for_job(client, refused.json())  # the client can't close on a running job

    assert refused.status_code == 422
    assert "court.yaml" in refused.text
    assert app.state.studio.get_active_job() is None
