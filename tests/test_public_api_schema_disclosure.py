"""The served assistant must not publish its API contract without authentication.

FastAPI's default schema and documentation routes are part of the same process
uvicorn loads for both container apps. These tests call that ASGI app. They
fail while those routes still return the contract, and they pass once the
routes are unpublished. The health probe stays available.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import main as main_module

# Registered by FastAPI.setup when openapi_url, docs_url, redoc_url, and
# swagger_ui_oauth2_redirect_url keep their defaults.
_DOCUMENTATION_PATHS = (
    "/openapi.json",
    "/docs",
    "/redoc",
    "/docs/oauth2-redirect",
)

_CONTRACT_PATHS = (
    "/chat",
    "/digest",
    "/session-prep",
    "/session-prep/structured-facts",
    "/embed/history",
    "/embed/history-with-citations",
    "/embed/history-retained",
    "/embed/history-timed",
)


def _publishes_contract(response) -> bool:
    """True when a response is the machine-readable schema or a docs page for it."""
    content_type = response.headers.get("content-type", "")
    if "json" in content_type:
        try:
            document = response.json()
        except json.JSONDecodeError:
            document = None
        paths = document.get("paths") if isinstance(document, dict) else None
        if isinstance(paths, dict) and any(path in paths for path in _CONTRACT_PATHS):
            return True
    text = response.text
    lowered = text.lower()
    if "openapi.json" in text and ("swagger" in lowered or "<redoc" in lowered):
        return True
    return any(path in text for path in _CONTRACT_PATHS)


@pytest.fixture(scope="module")
def client():
    with TestClient(main_module.app) as test_client:
        yield test_client


@pytest.mark.parametrize("path", _DOCUMENTATION_PATHS + tuple(
    f"{path}?unused=1" for path in _DOCUMENTATION_PATHS
))
@pytest.mark.parametrize("method", ("GET", "HEAD"))
def test_unauthenticated_documentation_routes_are_unpublished(client, path, method):
    response = client.request(
        method,
        path,
        headers={},
        follow_redirects=False,
    )
    assert response.status_code == 404
    assert response.headers.get("location") is None
    assert not _publishes_contract(response)


@pytest.mark.parametrize("path", tuple(f"{path}/" for path in _DOCUMENTATION_PATHS))
def test_trailing_slash_does_not_reach_a_published_contract(client, path):
    response = client.get(path, headers={}, follow_redirects=True)
    assert response.status_code == 404
    assert not _publishes_contract(response)


def test_placeholder_bearer_does_not_unlock_the_schema(client):
    response = client.get(
        "/openapi.json",
        headers={"Authorization": "Bearer placeholder-token"},
        follow_redirects=False,
    )
    assert response.status_code == 404
    assert not _publishes_contract(response)


def test_health_probe_stays_available(client):
    response = client.get("/healthz", headers={})
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
