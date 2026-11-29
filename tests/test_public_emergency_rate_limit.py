"""Public emergency chat must spend a rate-limit token before audit I/O.

These tests are the spec for the unmetered emergency-chat denial of service.
They fail while POST /chat still handles an emergency keyword before the
public per-address limiter and still appends a file-audit line for that
request.

Contract once the vulnerability is fixed:

* On the anonymous public mount, each emergency POST /chat consumes one token
  from the same per-address limiter ordinary public chat uses, before any
  audit file is created or appended.
* A denied emergency request must not open the audit path for writing and
  must leave the audit directory byte-for-byte unchanged. The HTTP response
  may be 429, or 200 with the static emergency guidance.
* An allowed emergency request still returns that static guidance and appends
  exactly one ``emergency_shortcircuit`` audit line.
* Refilling the limiter across later windows must not let files in the audit
  directory grow past 64 KiB. Rotation that keeps extra files in that
  directory counts toward the same ceiling.

Untested on purpose: the other emergency spellings share
``safety.detect_emergency`` and this same ``/chat`` branch. ``/digest`` and
the embed read routes do not take this branch. In-process ``Sovereign.handle``
callers are not an anonymous internet client. The direct provider host
authenticates before its emergency shortcut and is outside this public path.
"""
from __future__ import annotations

import builtins
import hashlib
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.compliance import safety
from app.compliance.audit import AuditLogger
from app.config import AuthMode, ComplianceProfile, MountProfile, Persona
from app.security.rate_limit import TokenBucketRateLimiter

_EMBED = {"X-Cosmaneura-Embed-Version": "1.0"}
_FORWARDED = {"X-Forwarded-For": "198.51.100.9, 203.0.113.7"}
_CLIENT = "203.0.113.7"
_AUDIT_DIRECTORY_CEILING = 64 * 1024
_EMERGENCY_EVENT = '"event": "emergency_shortcircuit"'


def _chat(client: TestClient, message: str, *, embed: bool) -> object:
    headers = dict(_FORWARDED)
    if embed:
        headers.update(_EMBED)
    return client.post(
        "/chat",
        json={"client_turn_id": str(uuid.uuid4()), "message": message},
        headers=headers,
    )


def _emergency_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [
        line for line in path.read_text(encoding="utf-8").splitlines()
        if _EMERGENCY_EVENT in line
    ]


def _directory_bytes(directory: Path) -> int:
    return sum(
        child.stat().st_size
        for child in directory.rglob("*")
        if child.is_file()
    )


def _digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for child in sorted(path for path in directory.rglob("*") if path.is_file()):
        digest.update(child.relative_to(directory).as_posix().encode())
        digest.update(b"\0")
        digest.update(child.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _under_directory(file, directory: Path) -> bool:
    if not isinstance(file, (str, bytes, os.PathLike)):
        return False
    try:
        Path(os.fsdecode(file)).resolve().relative_to(directory.resolve())
    except ValueError:
        return False
    return True


@pytest.fixture
def public_file_audit(tmp_path: Path):
    """Point the live public app at a file audit sink and one tight limiter."""
    settings = main_module._settings
    assert main_module._sovereign.s is settings
    assert main_module._sovereign.audit.s is settings
    directory = tmp_path / "audit"
    directory.mkdir()
    audit_path = directory / "public_audit_log.jsonl"
    saved = {
        "audit_sink": settings.audit_sink,
        "audit_path": settings.audit_path,
        "mount_profile": settings.mount_profile,
        "auth_mode": settings.auth_mode,
        "platform_agent_api_enabled": settings.platform_agent_api_enabled,
        "public_chat_trust_forwarded_for": settings.public_chat_trust_forwarded_for,
        "mock_mode": settings.mock_mode,
    }
    now = [1_000.0]
    limiter = TokenBucketRateLimiter(
        requests=2,
        window_seconds=60,
        max_clients=100,
        clock=lambda: now[0],
    )
    previous_limiter = main_module._public_chat_limiter
    settings.audit_sink = "file"
    settings.audit_path = str(audit_path)
    settings.mount_profile = MountProfile.PUBLIC
    settings.auth_mode = AuthMode.DISABLED
    settings.platform_agent_api_enabled = False
    settings.public_chat_trust_forwarded_for = True
    settings.mock_mode = True
    main_module._public_chat_limiter = limiter
    client = TestClient(main_module.app)
    try:
        yield {
            "client": client,
            "directory": directory,
            "path": audit_path,
            "limiter": limiter,
            "now": now,
        }
    finally:
        main_module._public_chat_limiter = previous_limiter
        for name, value in saved.items():
            setattr(settings, name, value)


def _assert_static_emergency(response) -> None:
    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == safety.EMERGENCY_MESSAGE
    assert body["intent"] == "emergency"
    assert body["safety_notice"] == "emergency"


def _deny_without_audit_io(bundle, response_call) -> None:
    """The denied request must not create, append, or rewrite the audit sink."""
    directory = bundle["directory"]
    before = _digest(directory)
    opened: list[str] = []
    real_open = os.open
    real_builtin_open = builtins.open

    def tracking_os_open(path, flags, *args, **kwargs):
        writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT))
        if writing and _under_directory(path, directory):
            opened.append(os.fsdecode(path))
        return real_open(path, flags, *args, **kwargs)

    def tracking_builtin_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in ("w", "a", "x", "+")) and _under_directory(file, directory):
            opened.append(os.fsdecode(file))
        return real_builtin_open(file, mode, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "open", tracking_os_open)
        patch.setattr(builtins, "open", tracking_builtin_open)
        response = response_call()
    assert opened == []
    assert _digest(directory) == before
    if response.status_code == 200:
        _assert_static_emergency(response)
    else:
        assert response.status_code == 429
    return response


def test_emergency_requests_consume_the_public_limiter_before_audit(public_file_audit):
    client = public_file_audit["client"]
    path = public_file_audit["path"]
    limiter = public_file_audit["limiter"]

    first = _chat(client, "chest pain", embed=False)
    second = _chat(client, "stroke", embed=False)
    _assert_static_emergency(first)
    _assert_static_emergency(second)
    assert len(_emergency_lines(path)) == 2
    bucket = limiter._buckets.get(_CLIENT)
    assert bucket is not None and bucket.tokens < 1

    _deny_without_audit_io(
        public_file_audit, lambda: _chat(client, "suicid", embed=False),
    )
    assert len(_emergency_lines(path)) == 2

    ordinary = _chat(client, "hello", embed=True)
    assert ordinary.status_code == 429
    assert len(_emergency_lines(path)) == 2


def test_exhausted_public_limiter_blocks_emergency_audit_before_io(public_file_audit):
    client = public_file_audit["client"]
    path = public_file_audit["path"]

    first = _chat(client, "hello", embed=True)
    second = _chat(client, "hello again", embed=True)
    denied = _chat(client, "hello once more", embed=True)
    assert first.status_code == 200
    assert second.status_code == 200
    assert denied.status_code == 429
    assert _emergency_lines(path) == []

    _deny_without_audit_io(
        public_file_audit, lambda: _chat(client, "chest pain", embed=False),
    )
    assert _emergency_lines(path) == []


def test_refilled_emergency_audit_directory_stays_within_ceiling(public_file_audit):
    client = public_file_audit["client"]
    directory = public_file_audit["directory"]
    path = public_file_audit["path"]
    now = public_file_audit["now"]

    first = _chat(client, "chest pain", embed=False)
    _assert_static_emergency(first)
    line_size = path.stat().st_size
    assert line_size >= 128
    # One more than a 64 KiB file can hold, even if a later line were only as
    # large as the first admitted record. The limiter is refilled so the
    # ceiling, not the per-window budget, is what stops disk growth.
    attempts = (_AUDIT_DIRECTORY_CEILING // line_size) + 2
    for index in range(1, attempts):
        if index % 2 == 0:
            now[0] += 60
        _chat(client, "stroke", embed=False)
        size = _directory_bytes(directory)
        assert size <= _AUDIT_DIRECTORY_CEILING, (
            f"public audit directory grew to {size} bytes"
        )
    assert _directory_bytes(directory) <= _AUDIT_DIRECTORY_CEILING


def test_audit_logger_file_sink_has_no_size_guard_before_append(tmp_path: Path):
    """Direct sink used by the emergency record: append is not capped today.

    The HTTP tests above are the product path. This locks the same missing
    ceiling on ``AuditLogger.record`` itself, which is the write ``/chat``
    reaches after the emergency short-circuit.
    """
    path = tmp_path / "audit_log.jsonl"
    settings = main_module._settings.model_copy(update={
        "audit_sink": "file",
        "audit_path": str(path),
        "platform_agent_api_enabled": False,
    })
    logger = AuditLogger(settings)
    profile = ComplianceProfile(Persona.PATIENT)
    logger.record(trace_id="0" * 32, profile=profile, event="emergency_shortcircuit")
    line_size = path.stat().st_size
    assert line_size >= 128
    attempts = (_AUDIT_DIRECTORY_CEILING // line_size) + 2
    for index in range(1, attempts):
        try:
            logger.record(
                trace_id=f"{index:032x}",
                profile=profile,
                event="emergency_shortcircuit",
            )
        except Exception:
            break
        assert path.stat().st_size <= _AUDIT_DIRECTORY_CEILING
    assert path.stat().st_size <= _AUDIT_DIRECTORY_CEILING
