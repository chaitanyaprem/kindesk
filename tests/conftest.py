"""Shared fixtures: isolated tmp vault + TestClient running the real lifespan."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.main import create_app

TEST_PASSPHRASE = "synthetic-test-passphrase"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "kindesk-vault"


@pytest.fixture
def settings(data_dir: Path) -> Settings:
    # Explicit init kwargs win over env vars / .env, keeping tests hermetic.
    return Settings(
        data_dir=str(data_dir),
        auth_passphrase=TEST_PASSPHRASE,
        auth_disabled=False,
        cookie_secure=False,
        session_secret="synthetic-session-secret",
        chat_fallback_llm_url="",
    )


@pytest.fixture
def passphrase() -> str:
    return TEST_PASSPHRASE


@pytest.fixture
def app(settings: Settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


@pytest.fixture
def auth_client(client: TestClient, passphrase: str) -> TestClient:
    """TestClient that has completed a household passphrase login."""
    resp = client.post("/api/auth/login", json={"passphrase": passphrase})
    assert resp.status_code == 200
    assert "kindesk_session" in resp.cookies
    return client
