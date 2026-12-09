"""Security regression tests for the Courtroom server as `court serve` builds it."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from wonderland_court.courtroom import server

MOCK_TRIAL = {"target": "mock", "scenarios": ["vault"], "defenses": ["plain"], "max_turns": 1}


def _served_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str) -> FastAPI:
    """The app `run_server` hands to uvicorn for a bind address, without opening a socket."""
    served: list[FastAPI] = []

    def fake_run(app: FastAPI, **kwargs: Any) -> None:
        served.append(app)

    monkeypatch.setattr(server.uvicorn, "run", fake_run)
    server.run_server(host=host, port=8000, db_path=tmp_path / "court.db")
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


def _wait_for_job(client: TestClient, job: dict[str, Any]) -> dict[str, Any]:
    for _ in range(100):
        if job["status"] != "running":
            break
        time.sleep(0.05)
        job = client.get(f"/api/studio/jobs/{job['job_id']}").json()
    return job


def _finished_mock_run(client: TestClient) -> str:
    job = _wait_for_job(client, client.post("/api/studio/trials", json=MOCK_TRIAL).json())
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


@pytest.mark.xfail(
    strict=True,
    reason="SECURITY_REVIEW.md F3: the studio API has no authentication. Open until the owner "
    "picks an auth design for binds other than loopback.",
)
def test_network_bind_requires_credentials_for_the_studio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`court serve --host 0.0.0.0` lets anyone on the network start trials."""
    app = _served_app(monkeypatch, tmp_path, "0.0.0.0")

    with TestClient(app) as client:
        started = client.post("/api/studio/trials", json=MOCK_TRIAL)
        if started.status_code == 200:
            _wait_for_job(client, started.json())  # the client can't close on a running job
        assert started.status_code in (401, 403)
