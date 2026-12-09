"""Security regression tests for the Courtroom server as `court serve` builds it."""

from __future__ import annotations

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
