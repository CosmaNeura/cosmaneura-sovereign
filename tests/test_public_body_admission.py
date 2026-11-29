"""Admission must happen before a public request body is retained.

These tests are the specification for the pre-limit body-buffering denial of
service. They fail while the vulnerability is present and pass once it is
fixed. The HTTP middleware currently drains every request stream, up to 256
KiB, into a chunk list and ``request._body`` before the route consults the
public token bucket. In-flight bodies do not occupy a bucket token, and the
shipped server command sets no concurrency limit.

The single public replica is configured with 1 GiB of memory. A retained body
just under the 256 KiB ceiling, held both as chunks and as the joined cache,
cannot be accepted without a bound: at most ``MAX_CONCURRENT_BODY_READS``
requests may be inside the body read at once, and a request that will be
refused may pull at most ``MAX_BYTES_BEFORE_ADMISSION`` before the response.
That bound is large enough for a valid embed chat body (the message field is
at most 10_000 characters) and far too small for a near-ceiling payload.

Local ``make serve`` and ``make demo-dashboard`` are not the public replica
command and are not covered here. The replica command is the Procfile ``web``
process, which Container Apps passes through, and the nixpacks start command.
"""
from __future__ import annotations

import asyncio
import json
import shlex
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app import main as main_module
from app.config import MountProfile, Settings
from app.security.rate_limit import TokenBucketRateLimiter

_ROOT = Path(__file__).resolve().parents[1]
_MAX_BODY_BYTES = 256 * 1024
# Valid embed chat JSON fits under this. A near-ceiling attack body does not.
_MAX_BYTES_BEFORE_ADMISSION = 16 * 1024
# One paused httptools read is 64 KiB (uvicorn HIGH_WATER_LIMIT). Stalling
# after that prefix shows the body is retained while the client is still open.
_STALL_AFTER_BYTES = 64 * 1024
_CHUNK_BYTES = 4 * 1024
# 8 * 256 KiB, counted twice for the chunk list and the joined cache, stays
# far below the public replica's 1 GiB.
_MAX_CONCURRENT_BODY_READS = 8
_NEAR_LIMIT_BODY = b"y" * (_MAX_BODY_BYTES - 1)
_EMBED = b"1.0"

# Every route that shares the middleware's pre-route body drain, plus a path
# the router does not know. GET routes are included because the drain runs
# before routing and will retain a body on them too.
_BODY_PATHS = (
    "/chat",
    "/digest",
    "/session-prep",
    "/session-prep/structured-facts",
    "/embed/history",
    "/embed/history-with-citations",
    "/embed/history-retained",
    "/embed/history-timed",
    "/healthz",
    "/welcome",
    "/embed/v1/panel.js",
    "/no-such-route",
)


@dataclass
class _Probe:
    path: str
    client_host: str
    body: bytes
    release: asyncio.Event
    chunked: bool = False
    stall: bool = False
    consumed: int = 0
    status: int | None = None
    response_body: bytearray = field(default_factory=bytearray)
    blocked: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    _index: int = 0
    _chunks: list[bytes] = field(init=False)

    def __post_init__(self) -> None:
        self._chunks = [
            self.body[index:index + _CHUNK_BYTES]
            for index in range(0, len(self.body), _CHUNK_BYTES)
        ]

    @property
    def retained_past_admission(self) -> bool:
        return self.consumed > _MAX_BYTES_BEFORE_ADMISSION

    async def receive(self) -> dict:
        if self._index >= len(self._chunks):
            return {"type": "http.request", "body": b"", "more_body": False}
        if (
            self.stall
            and self.consumed >= _STALL_AFTER_BYTES
            and not self.release.is_set()
        ):
            self.blocked.set()
            await self.release.wait()
        chunk = self._chunks[self._index]
        self._index += 1
        self.consumed += len(chunk)
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": self._index < len(self._chunks),
        }

    async def send(self, message: dict) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message["type"] == "http.response.body":
            self.response_body.extend(message.get("body", b""))

    async def drive(self) -> None:
        headers = [
            (b"content-type", b"application/json"),
            (b"x-cosmaneura-embed-version", _EMBED),
            # Present so a fixer cannot admit this connection by trusting a
            # caller-supplied left-hand address. Trust of that header is off.
            (b"x-forwarded-for", b"198.51.100.9, 203.0.113.7"),
        ]
        if self.chunked:
            headers.append((b"transfer-encoding", b"chunked"))
        else:
            headers.append((b"content-length", str(len(self.body)).encode()))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": self.path,
            "raw_path": self.path.encode(),
            "query_string": b"",
            "headers": headers,
            "client": (self.client_host, 443),
            "server": ("testserver", 80),
        }
        try:
            await main_module.app(scope, self.receive, self.send)
        finally:
            self.finished.set()

    def problem_code(self) -> str | None:
        if not self.response_body:
            return None
        try:
            return json.loads(self.response_body.decode()).get("code")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None


def _public_settings() -> Settings:
    return Settings(
        mount_profile=MountProfile.PUBLIC,
        public_chat_trust_forwarded_for=False,
    )


def _provider_settings() -> Settings:
    return Settings(
        mount_profile=MountProfile.PROVIDER_ASSISTANT,
        mount_tenant_id="tenant_test",
        public_chat_trust_forwarded_for=False,
    )


def _limiter(requests: int) -> TokenBucketRateLimiter:
    return TokenBucketRateLimiter(
        requests=requests,
        window_seconds=60,
        max_clients=100,
        clock=lambda: 100.0,
    )


async def _wait_settled(probes: list[_Probe]) -> None:
    async def _poll() -> None:
        while True:
            if all(_is_settled(probe) for probe in probes):
                return
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_poll(), timeout=3)


def _is_settled(probe: _Probe) -> bool:
    # A stalled read is holding the prefix it already pulled. A finished
    # response has left the read. Anything still pulling is not settled.
    if probe.blocked.is_set() and probe.status is None:
        return True
    return probe.finished.is_set()


class _OpenBodies:
    """Settle every probe, hand them back still paused, then release the rest."""

    def __init__(self, probes: list[_Probe], release: asyncio.Event):
        self.probes = probes
        self.release = release
        self._tasks: list[asyncio.Task] = []

    async def __aenter__(self) -> list[_Probe]:
        self._tasks = [asyncio.create_task(probe.drive()) for probe in self.probes]
        try:
            await _wait_settled(self.probes)
        except BaseException:
            self.release.set()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            raise
        return self.probes

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release.set()
        await asyncio.gather(*self._tasks, return_exceptions=True)


def _assert_rejected_without_retention(probe: _Probe) -> None:
    assert probe.status == 429, (
        f"{probe.path} from {probe.client_host} retained {probe.consumed} "
        f"bytes and finished with {probe.status}"
    )
    assert probe.problem_code() == "RATE_LIMITED"
    assert probe.consumed <= _MAX_BYTES_BEFORE_ADMISSION, (
        f"{probe.path} from {probe.client_host} pulled {probe.consumed} "
        "bytes before the refusal"
    )
    assert not probe.blocked.is_set()


def _assert_holding_slow_body(probe: _Probe) -> None:
    assert probe.status is None, (
        f"{probe.path} from {probe.client_host} responded {probe.status} "
        "while its slow body was still held"
    )
    assert probe.consumed >= _STALL_AFTER_BYTES
    assert probe.blocked.is_set()


@pytest.fixture()
def public_limiter():
    settings = _public_settings()
    limiter = _limiter(1)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(main_module, "_settings", settings)
        patch.setattr(main_module, "_public_chat_limiter", limiter)
        yield limiter


def test_exhausted_address_is_rejected_before_near_limit_body_is_buffered(
    public_limiter,
):
    """A completed near-ceiling body must not be assembled before a 429."""
    assert public_limiter.check("192.0.2.10").allowed
    assert not public_limiter.check("192.0.2.10").allowed

    release = asyncio.Event()
    release.set()
    probe = _Probe(
        path="/chat",
        client_host="192.0.2.10",
        body=_NEAR_LIMIT_BODY,
        release=release,
    )

    async def _once() -> None:
        await probe.drive()

    asyncio.run(_once())
    _assert_rejected_without_retention(probe)


def test_chunked_near_limit_body_is_rejected_before_it_is_buffered(public_limiter):
    """Omitting Content-Length must not move the admission check after the read."""
    public_limiter.check("192.0.2.10")
    assert not public_limiter.check("192.0.2.10").allowed
    release = asyncio.Event()
    probe = _Probe(
        path="/chat",
        client_host="192.0.2.10",
        body=_NEAR_LIMIT_BODY,
        release=release,
        chunked=True,
        stall=True,
    )

    async def _scenario() -> None:
        async with _OpenBodies([probe], release):
            _assert_rejected_without_retention(probe)

    asyncio.run(_scenario())


def test_parallel_slow_bodies_from_one_address_do_not_all_buffer(public_limiter):
    """In-flight reads must consume the one token, not bypass it until the end."""
    release = asyncio.Event()
    probes = [
        _Probe(
            path="/chat",
            client_host="192.0.2.10",
            body=_NEAR_LIMIT_BODY,
            release=release,
            stall=True,
        )
        for _ in range(12)
    ]
    async def _scenario() -> None:
        async with _OpenBodies(probes, release):
            holding = [probe for probe in probes if probe.retained_past_admission]
            assert len(holding) == 1
            _assert_holding_slow_body(holding[0])
            for probe in probes:
                if probe is holding[0]:
                    continue
                _assert_rejected_without_retention(probe)

    asyncio.run(_scenario())


def test_admission_remains_held_until_the_slow_body_finishes(public_limiter):
    """A token checked before the read must still count while that read is paused.

    Re-checking a snapshot taken before the awaited read, or releasing the
    token before the stream is consumed, lets the second connection buffer
    its body too.
    """
    release = asyncio.Event()
    first = _Probe(
        path="/chat",
        client_host="192.0.2.10",
        body=_NEAR_LIMIT_BODY,
        release=release,
        stall=True,
    )

    async def _scenario() -> None:
        task = asyncio.create_task(first.drive())
        try:
            await _wait_settled([first])
            _assert_holding_slow_body(first)
            second = _Probe(
                path="/chat",
                client_host="192.0.2.10",
                body=_NEAR_LIMIT_BODY,
                release=release,
            )
            await second.drive()
            _assert_rejected_without_retention(second)
            # The paused connection is still the one that was admitted.
            _assert_holding_slow_body(first)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(_scenario())


def test_bucket_decision_is_bound_to_the_connection_being_read(public_limiter):
    """An allowed address must not carry a denied neighbor's body into memory."""
    public_limiter.check("192.0.2.10")
    assert not public_limiter.check("192.0.2.10").allowed
    release = asyncio.Event()
    denied = _Probe(
        path="/chat",
        client_host="192.0.2.10",
        body=_NEAR_LIMIT_BODY,
        release=release,
        stall=True,
    )
    allowed = _Probe(
        path="/chat",
        client_host="192.0.2.11",
        body=_NEAR_LIMIT_BODY,
        release=release,
        stall=True,
    )
    async def _scenario() -> None:
        async with _OpenBodies([denied, allowed], release):
            _assert_rejected_without_retention(denied)
            _assert_holding_slow_body(allowed)

    asyncio.run(_scenario())


def test_limiter_runs_before_the_near_limit_body_and_uses_the_socket_address(
    public_limiter,
):
    """The allowed decision has to consume the socket address before the read."""
    seen: dict[str, object] = {}
    original = public_limiter.check

    def _wrapped(client_key: str):
        # Record the first decision only. A later check on the same request
        # must not hide a decision that already happened after the body was read.
        if "bytes" not in seen:
            seen["key"] = client_key
            seen["bytes"] = probe.consumed
        return original(client_key)

    public_limiter.check = _wrapped  # type: ignore[method-assign]
    release = asyncio.Event()
    release.set()
    probe = _Probe(
        path="/chat",
        client_host="192.0.2.10",
        body=_NEAR_LIMIT_BODY,
        release=release,
    )
    asyncio.run(probe.drive())
    assert seen.get("key") == "192.0.2.10"
    assert int(seen.get("bytes", _MAX_BODY_BYTES)) <= _MAX_BYTES_BEFORE_ADMISSION
    # The decision consumed the only token for this address.
    assert not original("192.0.2.10").allowed


@pytest.mark.parametrize("path", _BODY_PATHS)
def test_exhausted_address_cannot_buffer_a_body_on_any_route(public_limiter, path):
    public_limiter.check("192.0.2.10")
    assert not public_limiter.check("192.0.2.10").allowed
    release = asyncio.Event()
    release.set()
    probe = _Probe(
        path=path,
        client_host="192.0.2.10",
        body=_NEAR_LIMIT_BODY,
        release=release,
    )
    asyncio.run(probe.drive())
    _assert_rejected_without_retention(probe)


def test_concurrent_body_reads_are_capped_across_routes(public_limiter):
    """Distinct allowed addresses still share one small read cap."""
    # Replace the one-token limiter with a wide bucket so each address would
    # otherwise be admitted. The cap has to hold anyway.
    wide = _limiter(30)
    main_module._public_chat_limiter = wide
    release = asyncio.Event()
    probes = [
        _Probe(
            path=_BODY_PATHS[index % len(_BODY_PATHS)],
            client_host=f"192.0.2.{index + 1}",
            body=_NEAR_LIMIT_BODY,
            release=release,
            stall=True,
        )
        for index in range(len(_BODY_PATHS))
    ]
    async def _scenario() -> None:
        async with _OpenBodies(probes, release):
            holding = [probe for probe in probes if probe.retained_past_admission]
            assert len(holding) <= _MAX_CONCURRENT_BODY_READS
            assert holding, "a small number of admitted reads may proceed"
            for probe in holding:
                _assert_holding_slow_body(probe)
            for probe in probes:
                if probe in holding:
                    continue
                _assert_rejected_without_retention(probe)

    asyncio.run(_scenario())


def test_ninth_body_is_rejected_while_admitted_reads_are_paused(public_limiter):
    """The cap is held across the await that reads the body, not sampled once."""
    wide = _limiter(30)
    main_module._public_chat_limiter = wide
    release = asyncio.Event()
    admitted = [
        _Probe(
            path="/chat" if index == 0 else _BODY_PATHS[index],
            client_host=f"192.0.2.{index + 1}",
            body=_NEAR_LIMIT_BODY,
            release=release,
            stall=True,
        )
        for index in range(_MAX_CONCURRENT_BODY_READS)
    ]

    async def _scenario() -> None:
        tasks = [asyncio.create_task(probe.drive()) for probe in admitted]
        extra: _Probe | None = None
        try:
            await _wait_settled(admitted)
            for probe in admitted:
                _assert_holding_slow_body(probe)
            extra = _Probe(
                path="/digest",
                client_host="192.0.2.30",
                body=_NEAR_LIMIT_BODY,
                release=release,
            )
            await extra.drive()
            _assert_rejected_without_retention(extra)
            for probe in admitted:
                _assert_holding_slow_body(probe)
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(_scenario())


def test_provider_mount_shares_the_concurrent_body_cap(public_limiter):
    """The provider process uses the same drain and the same 1 GiB shape."""
    main_module._settings = _provider_settings()
    wide = _limiter(30)
    main_module._public_chat_limiter = wide
    release = asyncio.Event()
    probes = [
        _Probe(
            path=_BODY_PATHS[index],
            client_host=f"192.0.2.{index + 1}",
            body=_NEAR_LIMIT_BODY,
            release=release,
            stall=True,
        )
        for index in range(len(_BODY_PATHS))
    ]
    async def _scenario() -> None:
        async with _OpenBodies(probes, release):
            holding = [probe for probe in probes if probe.retained_past_admission]
            assert len(holding) <= _MAX_CONCURRENT_BODY_READS
            for probe in probes:
                if probe in holding:
                    _assert_holding_slow_body(probe)
                else:
                    _assert_rejected_without_retention(probe)

    asyncio.run(_scenario())


def test_small_emergency_still_bypasses_an_exhausted_address_bucket(public_limiter):
    """A valid short emergency is read and answered; it is not a near-limit body."""
    assert public_limiter.check("192.0.2.10").allowed
    assert not public_limiter.check("192.0.2.10").allowed
    message = "chest pain " + ("detail " * 800)
    assert len(message) <= 10_000
    encoded = json.dumps({
        "client_turn_id": str(uuid.uuid4()),
        "persona": "patient",
        "message": message,
    }).encode()
    assert len(encoded) <= _MAX_BYTES_BEFORE_ADMISSION
    release = asyncio.Event()
    release.set()
    probe = _Probe(
        path="/chat",
        client_host="192.0.2.10",
        body=encoded,
        release=release,
    )
    asyncio.run(probe.drive())
    assert probe.status == 200, probe.response_body
    assert b"911" in probe.response_body


def test_public_server_commands_set_a_concurrency_limit():
    """uvicorn 0.52.3 leaves limit_concurrency unset unless the flag is passed.

    The flag is ``--limit-concurrency`` (uvicorn/main.py). When it is omitted,
    HttpToolsProtocol accepts every connection. The value has to stay within
    the same cap as in-process body reads.
    """
    procfile_web = ""
    for line in (_ROOT / "Procfile").read_text().splitlines():
        if line.startswith("web:"):
            procfile_web = line.split(":", 1)[1].strip()
    assert procfile_web
    nixpacks = (_ROOT / "nixpacks.toml").read_text()
    marker = 'cmd = "'
    start = nixpacks.index(marker) + len(marker)
    nixpacks_cmd = nixpacks[start:nixpacks.index('"', start)]
    for name, command in (("Procfile", procfile_web), ("nixpacks", nixpacks_cmd)):
        args = shlex.split(command)
        assert args[0] == "uvicorn"
        assert "app.main:app" in args
        limit = None
        for index, arg in enumerate(args):
            if arg == "--limit-concurrency":
                limit = int(args[index + 1])
            elif arg.startswith("--limit-concurrency="):
                limit = int(arg.split("=", 1)[1])
        assert limit is not None, f"{name} does not set --limit-concurrency"
        assert 1 <= limit <= _MAX_CONCURRENT_BODY_READS
