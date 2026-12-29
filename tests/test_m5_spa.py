"""M5 — single-port SPA serving over the built frontend/dist (offline).

Verifies the static serving wired into ``create_app``: built index at /,
client-side route fallback, asset bundles, the JSON-404 API guard, and
path-traversal containment inside frontend/dist.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

DIST_DIR = Path(__file__).resolve().parents[1] / "frontend" / "dist"

pytestmark = pytest.mark.skipif(
    not (DIST_DIR / "index.html").is_file(),
    reason="frontend/dist not built (run pnpm build in frontend/)",
)


@pytest.fixture(scope="module")
def built_index() -> bytes:
    return (DIST_DIR / "index.html").read_bytes()


def test_root_serves_built_spa_with_strict_csp(client, built_index: bytes) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.content == built_index
    csp = resp.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "object-src 'none'" in csp


@pytest.mark.parametrize("route", ["/reports", "/ask", "/print-brief/abc123"])
def test_client_side_routes_fall_back_to_index(client, route: str, built_index: bytes) -> None:
    resp = client.get(route)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.content == built_index


def test_builtin_asset_bundle_served(client, built_index: bytes) -> None:
    match = re.search(rb'src="(/assets/[^\"]+\.js)"', built_index)
    assert match, "built index.html references no JS bundle"
    resp = client.get(match.group(1).decode())
    assert resp.status_code == 200
    assert "javascript" in resp.headers["content-type"]
    assert resp.content
    # Security headers apply to SPA assets too, not just API responses.
    assert "default-src 'self'" in resp.headers["content-security-policy"]


def test_unknown_api_path_returns_json_404_never_html(client) -> None:
    resp = client.get("/api/nonexistent")
    assert resp.status_code == 404
    assert "application/json" in resp.headers["content-type"]
    body = resp.json()
    assert isinstance(body, dict) and body.get("detail")
    assert b"<html" not in resp.content.lower()


@pytest.mark.parametrize(
    "url",
    [
        "/../../etc/passwd",
        "/%2e%2e/%2e%2e/etc/passwd",
        "/..%2f..%2fetc%2fpasswd",
        "/assets/../../../etc/passwd",
    ],
)
def test_path_traversal_never_escapes_dist(client, url: str, built_index: bytes) -> None:
    resp = client.get(url)
    assert resp.status_code in (200, 400, 403, 404), f"{url} -> {resp.status_code}"
    assert b"root:" not in resp.content, f"{url} escaped frontend/dist and leaked /etc/passwd!"
    if resp.status_code == 200:
        # Any 200 must be exactly the SPA fallback index — never a foreign file.
        assert resp.content == built_index


@pytest.mark.parametrize("route", ["/", "/index.html", "/reports", "/?from=basecamp"])
def test_page_is_revalidated_so_upgrades_show_at_once(client, route: str) -> None:
    response = client.get(route)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
