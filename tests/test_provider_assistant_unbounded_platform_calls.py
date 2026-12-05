"""Provider routes must budget each client before spending workload identity.

The provider assistant publishes welcome, chat, history, and session prep with
external ingress. With platform authority enabled, a bearer of at least 16
non-space characters is forwarded as a mount token. These tests require the
process rate limiter to refuse the next call from that client before
ManagedIdentityCredential.get_token and before the platform POST. They fail
while those calls still happen for every request.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.config import AuthMode, MountProfile, Settings
from app.security.rate_limit import RateLimitDecision, TokenBucketRateLimiter
from app.sovereign.orchestrator import Sovereign

_EMBED = {"X-Cosmaneura-Embed-Version": "1.0"}
_BEARER = "placeholder-bearer-token"
_SHORT_BEARER = "short-token"
_WORKLOAD = "workload-token-placeholder"
_PLATFORM = "https://platform.example"
_REPO = Path(__file__).resolve().parents[1]


class _Outbound:
    def __init__(self) -> None:
        self.token_calls = 0
        self.scopes: list[tuple[str, ...]] = []
        self.calls: list[dict[str, str]] = []

    def record(self, method: str, url: str, headers) -> None:
        folded = {}
        if headers is not None:
            folded = {str(key).lower(): str(value) for key, value in headers.items()}
        self.calls.append({
            "method": method,
            "url": str(url),
            "authorization": folded.get("authorization", ""),
            "mount_context": folded.get("x-cosmaneura-mount-context", ""),
        })


def _provider_settings(*, session_prep: bool) -> Settings:
    values = dict(
        mount_profile=MountProfile.PROVIDER_ASSISTANT,
        mount_tenant_id="tenant_test",
        auth_mode=AuthMode.DISABLED,
        platform_agent_api_enabled=True,
        platform_agent_api_base_url=_PLATFORM,
        platform_agent_api_scope="api://platform-app/.default",
        platform_workload_client_id="provider-uai-client-id",
        mock_mode=True,
        feature_session_prep=session_prep,
    )
    if session_prep:
        values["session_prep_synthetic_context_ref"] = "context_synthetic_walkthrough"
    return Settings(_env_file=None, **values)


def _turn_headers(turn_id: str, bearer: str) -> dict[str, str]:
    return {
        **_EMBED,
        "Authorization": f"Bearer {bearer}",
        "X-Cosmaneura-Client-Turn-ID": turn_id,
    }


def _chat_body(turn_id: str, message: str = "hello from the waiting room") -> dict:
    return {"client_turn_id": turn_id, "message": message}


def _recent_body(version: str) -> dict:
    return {"schema_version": version, "mode": "recent", "client_turn_id": None}


@pytest.fixture
def outbound(monkeypatch: pytest.MonkeyPatch) -> _Outbound:
    """Stand in for IMDS and the platform at the two network boundaries."""
    from azure.identity import ManagedIdentityCredential

    probe = _Outbound()

    def get_token(self, *scopes, **kwargs):
        probe.token_calls += 1
        probe.scopes.append(tuple(scopes))
        return type("AccessToken", (), {"token": _WORKLOAD})()

    async def post(self, url, *, headers=None, **kwargs):
        probe.record("POST", url, headers)
        return httpx.Response(
            401,
            json={"code": "CONTEXT_INVALID", "retryable": False},
            request=httpx.Request("POST", url, headers=headers),
        )

    async def send(self, request, **kwargs):
        probe.record(request.method, request.url, request.headers)
        return httpx.Response(
            401,
            json={"code": "CONTEXT_INVALID", "retryable": False},
            request=request,
        )

    monkeypatch.setattr(ManagedIdentityCredential, "get_token", get_token)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return probe


@pytest.fixture
def one_per_client(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Honor one allowed call per client key, whichever limiter instance is used."""
    seen: dict[str, int] = {}

    def check(self, client_key: str) -> RateLimitDecision:
        seen[client_key] = seen.get(client_key, 0) + 1
        if seen[client_key] > 1:
            return RateLimitDecision(allowed=False, retry_after_seconds=30)
        return RateLimitDecision(allowed=True)

    monkeypatch.setattr(TokenBucketRateLimiter, "check", check)
    return seen


def _bind(settings: Settings):
    sovereign = Sovereign(settings)
    return (
        patch.object(main_module, "_settings", settings),
        patch.object(main_module, "_sovereign", sovereign),
    )


def _problem(response: httpx.Response) -> str:
    body = response.json()
    return body["code"]


def _assert_workload_post(probe: _Outbound, url_suffix: str, bearer: str) -> None:
    assert probe.token_calls == 1
    assert probe.scopes == [("api://platform-app/.default",)]
    assert len(probe.calls) == 1
    call = probe.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{_PLATFORM}{url_suffix}"
    assert call["authorization"] == f"Bearer {_WORKLOAD}"
    assert call["mount_context"] == bearer


def _assert_limited(response: httpx.Response, probe: _Outbound, *, tokens: int, posts: int) -> None:
    assert probe.token_calls == tokens
    assert len(probe.calls) == posts
    assert response.status_code == 429
    assert _problem(response) == "RATE_LIMITED"
    assert response.headers["retry-after"] == "30"


def test_provider_container_publishes_external_ingress_without_replica_ceiling():
    """The provider app must cap replicas at one, as the public app already does."""
    source = (_REPO / "infra" / "main.tf").read_text()
    provider = _hcl_block(source, 'resource "azurerm_container_app" "sovereign"')
    template = _hcl_block(provider, "template")
    assert "external_enabled = true" in provider
    assert re.search(r"(?m)^[ \t]*max_replicas[ \t]*=[ \t]*1[ \t]*$", template)


def test_chat_stops_before_workload_token_once_the_client_budget_is_spent(
    outbound: _Outbound, one_per_client: dict[str, int],
):
    settings = _provider_settings(session_prep=False)
    patches = _bind(settings)
    with patches[0], patches[1]:
        allowed_client = TestClient(main_module.app, client=("192.0.2.10", 50000))
        other_client = TestClient(main_module.app, client=("192.0.2.11", 50000))
        turn = str(uuid.uuid4())
        allowed = allowed_client.post(
            "/chat",
            json=_chat_body(turn),
            headers=_turn_headers(turn, _BEARER),
        )
        assert allowed.status_code == 401
        _assert_workload_post(
            outbound, "/service/v1/agent/mount-context/resolve", _BEARER,
        )
        emergency = allowed_client.post(
            "/chat",
            json=_chat_body(str(uuid.uuid4()), "crushing chest pain right now"),
            headers=_EMBED,
        )
        assert emergency.status_code == 200
        assert emergency.json()["intent"] == "emergency"
        assert outbound.token_calls == 1
        assert len(outbound.calls) == 1
        turn = str(uuid.uuid4())
        repeated = allowed_client.post(
            "/chat",
            json=_chat_body(turn),
            headers=_turn_headers(turn, _BEARER),
        )
        _assert_limited(repeated, outbound, tokens=1, posts=1)
        other_turn = str(uuid.uuid4())
        other = other_client.post(
            "/chat",
            json=_chat_body(other_turn),
            headers={
                **_turn_headers(other_turn, _BEARER),
                "X-Forwarded-For": "198.51.100.50",
            },
        )
        assert other.status_code == 401
        assert outbound.token_calls == 2
        assert len(outbound.calls) == 2
        assert set(one_per_client) == {"192.0.2.10", "192.0.2.11"}
        turn = str(uuid.uuid4())
        spoofed = allowed_client.post(
            "/chat",
            json=_chat_body(turn),
            headers={
                **_turn_headers(turn, _BEARER),
                "X-Forwarded-For": "198.51.100.77",
            },
        )
        _assert_limited(spoofed, outbound, tokens=2, posts=2)


@pytest.mark.parametrize(
    ("method", "path", "body", "suffix"),
    [
        ("GET", "/welcome", None, "/service/v1/agent/mount-context/bootstrap"),
        ("POST", "/embed/history", _recent_body("1.0.0"),
         "/service/v1/agent/conversation-turns/read"),
        ("POST", "/embed/history-with-citations", _recent_body("1.1.0"),
         "/service/v1/agent/conversation-turns/read-with-citations"),
        ("POST", "/embed/history-retained", _recent_body("1.2.0"),
         "/service/v1/agent/conversation-turns/read-retained"),
        ("POST", "/embed/history-timed", _recent_body("1.3.0"),
         "/service/v1/agent/conversation-turns/read-display-timed"),
    ],
)
def test_provider_read_routes_limit_before_platform_post(
    outbound: _Outbound,
    one_per_client: dict[str, int],
    method: str,
    path: str,
    body: dict | None,
    suffix: str,
):
    settings = _provider_settings(session_prep=False)
    patches = _bind(settings)
    headers = {**_EMBED, "Authorization": f"Bearer {_BEARER}"}
    with patches[0], patches[1]:
        client = TestClient(main_module.app, client=("192.0.2.20", 50000))
        first = client.request(method, path, json=body, headers=headers)
        assert first.status_code == 401
        _assert_workload_post(outbound, suffix, _BEARER)
        second = client.request(method, path, json=body, headers=headers)
        _assert_limited(second, outbound, tokens=1, posts=1)
        assert set(one_per_client) == {"192.0.2.20"}


@pytest.mark.parametrize(
    "path",
    ["/session-prep", "/session-prep/structured-facts"],
)
def test_session_prep_limits_before_mount_resolution_when_enabled(
    outbound: _Outbound,
    one_per_client: dict[str, int],
    path: str,
):
    settings = _provider_settings(session_prep=True)
    patches = _bind(settings)
    with patches[0], patches[1]:
        client = TestClient(main_module.app, client=("192.0.2.30", 50000))
        turn = str(uuid.uuid4())
        first = client.post(
            path, json={"client_turn_id": turn}, headers=_turn_headers(turn, _BEARER),
        )
        assert first.status_code == 401
        _assert_workload_post(
            outbound, "/service/v1/agent/mount-context/resolve", _BEARER,
        )
        turn = str(uuid.uuid4())
        second = client.post(
            path, json={"client_turn_id": turn}, headers=_turn_headers(turn, _BEARER),
        )
        _assert_limited(second, outbound, tokens=1, posts=1)


@pytest.mark.parametrize(
    ("method", "path", "body", "session_prep"),
    [
        ("GET", "/welcome", None, False),
        ("POST", "/chat", "chat", False),
        ("POST", "/embed/history", _recent_body("1.0.0"), False),
        ("POST", "/embed/history-with-citations", _recent_body("1.1.0"), False),
        ("POST", "/embed/history-retained", _recent_body("1.2.0"), False),
        ("POST", "/embed/history-timed", _recent_body("1.3.0"), False),
        ("POST", "/session-prep", "turn", True),
        ("POST", "/session-prep/structured-facts", "turn", True),
    ],
)
def test_short_bearer_never_reaches_workload_identity(
    outbound: _Outbound,
    method: str,
    path: str,
    body: dict | str | None,
    session_prep: bool,
):
    settings = _provider_settings(session_prep=session_prep)
    patches = _bind(settings)
    turn = str(uuid.uuid4())
    payload = None
    headers = {**_EMBED, "Authorization": f"Bearer {_SHORT_BEARER}"}
    if body == "chat":
        payload = _chat_body(turn)
        headers = _turn_headers(turn, _SHORT_BEARER)
    elif body == "turn":
        payload = {"client_turn_id": turn}
        headers = _turn_headers(turn, _SHORT_BEARER)
    elif isinstance(body, dict):
        payload = body
    with patches[0], patches[1]:
        response = TestClient(main_module.app).request(
            method, path, json=payload, headers=headers,
        )
    assert response.status_code == 401
    assert _problem(response) == "CONTEXT_INVALID"
    assert outbound.token_calls == 0
    assert outbound.calls == []


def test_missing_bearer_does_not_call_the_platform(outbound: _Outbound):
    settings = _provider_settings(session_prep=True)
    patches = _bind(settings)
    turn = str(uuid.uuid4())
    with patches[0], patches[1]:
        client = TestClient(main_module.app)
        responses = [
            client.get("/welcome", headers=_EMBED),
            client.post("/chat", json=_chat_body(turn), headers={
                **_EMBED, "X-Cosmaneura-Client-Turn-ID": turn,
            }),
            client.post("/embed/history", json=_recent_body("1.0.0"), headers=_EMBED),
            client.post("/embed/history-with-citations", json=_recent_body("1.1.0"), headers=_EMBED),
            client.post("/embed/history-retained", json=_recent_body("1.2.0"), headers=_EMBED),
            client.post("/embed/history-timed", json=_recent_body("1.3.0"), headers=_EMBED),
            client.post("/session-prep", json={"client_turn_id": turn}, headers={
                **_EMBED, "X-Cosmaneura-Client-Turn-ID": turn,
            }),
        ]
    assert [response.status_code for response in responses] == [401, 401, 401, 401, 401, 401, 401]
    assert outbound.token_calls == 0
    assert outbound.calls == []


def test_digest_refuses_before_credentials_when_platform_authority_is_on(
    outbound: _Outbound,
):
    settings = _provider_settings(session_prep=False)
    patches = _bind(settings)
    with patches[0], patches[1]:
        response = TestClient(main_module.app).post(
            "/digest",
            json={"persona": "provider", "sessions": ["synthetic session note"]},
            headers={**_EMBED, "Authorization": f"Bearer {_BEARER}"},
        )
    assert response.status_code == 503
    assert outbound.token_calls == 0
    assert outbound.calls == []


def test_session_prep_stays_closed_without_the_feature_flag(outbound: _Outbound):
    settings = _provider_settings(session_prep=False)
    patches = _bind(settings)
    turn = str(uuid.uuid4())
    with patches[0], patches[1]:
        client = TestClient(main_module.app)
        for path in ("/session-prep", "/session-prep/structured-facts"):
            response = client.post(
                path,
                json={"client_turn_id": turn},
                headers=_turn_headers(turn, _BEARER),
            )
            assert response.status_code == 403
    assert outbound.token_calls == 0
    assert outbound.calls == []


def _hcl_block(source: str, marker: str) -> str:
    start = source.index(marker)
    opener = source.index("{", start)
    depth = 1
    index = opener + 1
    while index < len(source) and depth:
        character = source[index]
        if character == "#":
            newline = source.find("\n", index)
            index = len(source) if newline < 0 else newline + 1
            continue
        if source.startswith("//", index):
            newline = source.find("\n", index)
            index = len(source) if newline < 0 else newline + 1
            continue
        if source.startswith("/*", index):
            end = source.find("*/", index + 2)
            index = len(source) if end < 0 else end + 2
            continue
        if character in {'"', "'"}:
            quote = character
            index += 1
            while index < len(source):
                if source[index] == "\\":
                    index += 2
                    continue
                if source[index] == quote:
                    index += 1
                    break
                index += 1
            continue
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
        index += 1
    if depth:
        raise AssertionError(f"unclosed block for {marker}")
    return source[opener + 1:index - 1]
