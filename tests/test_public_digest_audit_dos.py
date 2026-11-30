"""Public journey-digest denial must not spend the local audit sink.

These tests describe the anonymous public mount at the production settings
shape: authentication disabled, platform mode off, audit sink a file, and the
process-local chat limiter. They fail while POST /digest still appends that
file and still does the append on the request event loop.

Other anonymous POSTs were checked and do not share this write:
`/embed/history`, `/embed/history-with-citations`, `/embed/history-retained`,
`/embed/history-timed`, `/session-prep`, and `/session-prep/structured-facts`
refuse before `AuditLogger`. `/chat` already consults the public limiter.
"""
from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.config import (
    AuthMode,
    MountProfile,
    Settings,
    validate_deployment_configuration,
)
from app.security.rate_limit import TokenBucketRateLimiter
from app.sovereign.orchestrator import Sovereign

EMBED = {"X-Cosmaneura-Embed-Version": "1.0"}
DIGEST_BODY = {"persona": "patient", "sessions": ["synthetic session"]}


def _public_settings(audit_path: Path) -> Settings:
    settings = Settings(
        mock_mode=False,
        mount_profile=MountProfile.PUBLIC,
        auth_mode=AuthMode.DISABLED,
        platform_agent_api_enabled=False,
        audit_sink="file",
        audit_path=str(audit_path),
        llm_provider="azure_openai",
        public_chat_trust_forwarded_for=False,
    )
    validate_deployment_configuration(settings)
    return settings


def _audit_bytes(path: Path) -> bytes | None:
    if not path.exists():
        return None
    return path.read_bytes()


def _limiter(*, requests: int) -> TokenBucketRateLimiter:
    return TokenBucketRateLimiter(
        requests=requests,
        window_seconds=3600,
        max_clients=100,
    )


@pytest.fixture
def public_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    audit_path = tmp_path / "public_audit_log.jsonl"
    settings = _public_settings(audit_path)
    sovereign = Sovereign(settings)
    limiter = _limiter(requests=30)
    monkeypatch.setattr(main_module, "_settings", settings)
    monkeypatch.setattr(main_module, "_sovereign", sovereign)
    monkeypatch.setattr(main_module, "_public_chat_limiter", limiter)
    return audit_path, limiter


def _post_digest(client: TestClient, body: dict | None = None) -> httpx.Response:
    return client.post("/digest", json=body or DIGEST_BODY, headers=EMBED)


def _assert_refusal_without_audit(
    response,
    audit_path: Path,
    *,
    before: bytes | None,
    status: int,
    code: str,
) -> None:
    """Report the audit side effect and the status together."""
    after = _audit_bytes(audit_path)
    assert after == before, after
    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    if status == 503:
        assert response.json()["retryable"] is False


def test_anonymous_public_digest_does_not_create_or_append_audit_file(public_app):
    """A digest the public mount can never perform must not touch the audit file."""
    audit_path = public_app[0]
    with TestClient(main_module.app) as client:
        missing = _post_digest(client)
        _assert_refusal_without_audit(
            missing, audit_path, before=None, status=503, code="SERVICE_UNAVAILABLE",
        )

        before = b"existing\n"
        audit_path.write_bytes(before)
        again = _post_digest(
            client,
            {"persona": "provider", "sessions": ["synthetic session"]},
        )
        _assert_refusal_without_audit(
            again, audit_path, before=before, status=503, code="SERVICE_UNAVAILABLE",
        )


def test_repeated_public_digest_posts_do_not_grow_the_audit_file(public_app):
    audit_path = public_app[0]
    before = b""
    audit_path.write_bytes(before)
    with TestClient(main_module.app) as client:
        responses = [_post_digest(client) for _ in range(5)]
    assert _audit_bytes(audit_path) == before, _audit_bytes(audit_path)
    assert [response.status_code for response in responses] == [503] * 5


def test_public_digest_over_the_anonymous_limiter_does_not_audit(tmp_path, monkeypatch):
    """The public limiter applies to this anonymous POST, before any audit append."""
    audit_path = tmp_path / "public_audit_log.jsonl"
    settings = _public_settings(audit_path)
    monkeypatch.setattr(main_module, "_settings", settings)
    monkeypatch.setattr(main_module, "_sovereign", Sovereign(settings))
    monkeypatch.setattr(main_module, "_public_chat_limiter", _limiter(requests=1))
    with TestClient(main_module.app) as client:
        first = _post_digest(client)
        second = _post_digest(client)
    observed = (first.status_code, second.status_code, _audit_bytes(audit_path))
    assert observed == (503, 429, None), observed
    _assert_refusal_without_audit(
        first, audit_path, before=None, status=503, code="SERVICE_UNAVAILABLE",
    )
    assert second.status_code == 429, second.text
    body = second.json()
    assert body["code"] == "RATE_LIMITED"
    assert body["retryable"] is True
    assert body["retry_after_seconds"] >= 1


def test_public_digest_refusal_does_not_block_healthz_on_the_audit_append(
    tmp_path, monkeypatch,
):
    """The digest response and /healthz must finish while the audit sink cannot accept a write."""
    audit_path = tmp_path / "audit.fifo"
    os.mkfifo(audit_path)
    settings = _public_settings(audit_path)
    monkeypatch.setattr(main_module, "_settings", settings)
    monkeypatch.setattr(main_module, "_sovereign", Sovereign(settings))
    monkeypatch.setattr(main_module, "_public_chat_limiter", _limiter(requests=30))

    outcome: dict = {}

    async def race() -> dict:
        transport = httpx.ASGITransport(app=main_module.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://public.test",
        ) as client:
            digest_task = asyncio.create_task(
                client.post("/digest", json=DIGEST_BODY, headers=EMBED)
            )
            health_task = asyncio.create_task(client.get("/healthz"))
            done, pending = await asyncio.wait(
                {digest_task, health_task},
                timeout=1.0,
            )
            for task in pending:
                task.cancel()
            return {
                "pending": len(pending),
                "digest": digest_task.result().status_code if digest_task in done else None,
                "health": health_task.result().status_code if health_task in done else None,
            }

    def run() -> None:
        try:
            outcome["value"] = asyncio.run(race())
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            outcome["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(2.0)
    stalled = worker.is_alive()
    try:
        reader = os.open(audit_path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        reader = -1
    if reader >= 0:
        try:
            while True:
                chunk = os.read(reader, 65536)
                if not chunk:
                    break
        except BlockingIOError:
            pass
        os.close(reader)
    worker.join(2.0)
    assert not stalled
    if "error" in outcome:
        raise outcome["error"]
    assert outcome["value"]["pending"] == 0
    assert outcome["value"]["health"] == 200
    assert outcome["value"]["digest"] == 503
