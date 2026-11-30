"""
Audit logging.

HIPAA/SOC 2 require a defensible record of who did what, when. Anthropic's BAA
explicitly does NOT cover audit logging of prompts/responses — that is the
customer's responsibility, which is why it lives here.

Design rules baked in:
  * The audit record stores metadata and a content HASH, never raw content,
    so the log itself is not a new raw-content store.
  * With the provider platform boundary enabled, this module emits only
    value-free operational breadcrumbs; the platform owns durable ingestion.
  * The legacy local chain is for offline/dev compatibility only. It does not
    establish independent integrity across process restarts or replicas.
  * The legacy file sink never does file I/O on the caller's thread (the
    request event loop) and is size-capped; records it cannot accept go to
    the stderr sink instead of being dropped.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import sys
import threading
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from app.config import ComplianceProfile, Settings, get_settings


_FILE_SINK_MAX_BYTES = 64 * 1024 * 1024
_FILE_SINK_QUEUE_MAX = 4096


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _stderr_sink(line: str) -> None:
    print(f"[AUDIT] {line}", file=sys.stderr)


class ReviewDisposition(Enum):
    """Code-owned review outcomes; never reviewer prose or upstream errors."""

    NOT_ADJUDICATED = "not_adjudicated"
    CONFORMS = "conforms"
    NONCONFORMS = "nonconforms"
    SCOPE_REFUSED = "scope_refused"
    INVALID_VERDICT = "invalid_verdict"
    ASSESSMENT_UNAVAILABLE = "assessment_unavailable"
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"
    UNRECOGNIZED_DISPOSITION = "unrecognized_disposition"

    @classmethod
    def from_adjudication(cls, value: object) -> ReviewDisposition:
        # PrivateAttr's annotation is not runtime validation. Do not stringify
        # or log arbitrary values; the six arbiter-owned outcomes are closed.
        if type(value) is str and value in {
            "not_adjudicated", "conforms", "nonconforms", "scope_refused",
            "invalid_verdict", "assessment_unavailable",
        }:
            return cls(value)
        return cls.UNRECOGNIZED_DISPOSITION


class AuditLogger:
    def __init__(self, settings: Optional[Settings] = None):
        self.s = settings or get_settings()
        if not self.s.platform_agent_api_enabled:
            self._lock = threading.Lock()
            self._prev_chain = "0" * 64  # legacy process-local continuity only
            self._file_queue: Optional[queue.Queue[Optional[str]]] = None
            self._file_writer: Optional[threading.Thread] = None

    def record_review_disposition(
        self, *, trace_id: str, profile: ComplianceProfile,
        disposition: ReviewDisposition,
    ) -> None:
        """Add one existing-shape operational event with no new wire fields.

        The platform observer remains status-only and unchanged. This local
        breadcrumb establishes an outcome only when actually collected for the
        request trace; its absence is not evidence of a reviewer failure type.
        """
        if type(disposition) is not ReviewDisposition:
            raise ValueError("review disposition must be code-controlled")
        self.record(
            trace_id=trace_id, profile=profile,
            event=f"review_disposition.{disposition.value}",
        )

    def record(
        self,
        *,
        trace_id: str,
        profile: ComplianceProfile,
        event: str,
        details: dict[str, Any] | None = None,
        content_for_hash: Optional[str] = None,
    ) -> None:
        if not profile.audit_required:
            return
        if self.s.platform_agent_api_enabled:
            # Platform mode moves durable ownership to the platform. Keep only a
            # value-free operational breadcrumb here; no content, details,
            # local file, chain head, or integrity claim survives the
            # request process. The request-scoped Agent API writer records the
            # durable observation after the turn is resolved.
            line = json.dumps(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "trace_id": trace_id,
                    "persona": profile.persona.value,
                    "event": event,
                    "durable_owner": "platform",
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            print(f"[AUDIT-OP] {line}", file=sys.stderr)
            return
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "trace_id": trace_id,
            "persona": profile.persona.value,
            "hipaa": profile.hipaa,
            "event": event,
            "details": details or {},
        }
        if content_for_hash is not None:
            entry["content_sha256_16"] = _hash(content_for_hash)

        # Legacy offline/dev sink. The lock preserves continuity only within
        # this process; restarts and replicas begin independent chains, so this
        # has no production integrity claim.
        if not hasattr(self, "_lock") or not hasattr(self, "_prev_chain"):
            raise RuntimeError("Audit sink configuration changed after initialization")
        with self._lock:
            entry["prev_chain"] = self._prev_chain
            body = json.dumps(entry, ensure_ascii=False, sort_keys=True)
            chain = hashlib.sha256((self._prev_chain + body).encode("utf-8")).hexdigest()
            entry["chain"] = chain
            line = json.dumps(entry, ensure_ascii=False, sort_keys=True)

            if self.s.audit_sink == "file":
                self._enqueue_file_line(line)
            else:
                _stderr_sink(line)

            self._prev_chain = chain

    def flush(self) -> None:
        """Wait until every enqueued file-sink record has been handled."""
        file_queue = getattr(self, "_file_queue", None)
        if file_queue is not None:
            file_queue.join()

    def _enqueue_file_line(self, line: str) -> None:
        # Called with ``self._lock`` held, so queue order is chain order.
        if self._file_queue is None or self._file_writer is None:
            self._file_queue = queue.Queue(maxsize=_FILE_SINK_QUEUE_MAX)
            self._file_writer = threading.Thread(
                target=self._drain_file_queue, args=(self._file_queue,),
                name="audit-file-sink", daemon=True,
            )
            self._file_writer.start()
            atexit.register(self._close_file_writer)
        try:
            self._file_queue.put_nowait(line)
        except queue.Full:
            _stderr_sink(line)

    def _drain_file_queue(self, file_queue: queue.Queue[Optional[str]]) -> None:
        while True:
            line = file_queue.get()
            try:
                if line is None:
                    return
                self._append_file_line(line)
            finally:
                file_queue.task_done()

    def _append_file_line(self, line: str) -> None:
        data = (line + "\n").encode("utf-8")
        try:
            # Owner-only permissions (0600) apply when the file is created.
            fd = os.open(self.s.audit_path,
                         os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            with os.fdopen(fd, "ab") as fh:
                if os.fstat(fd).st_size + len(data) > _FILE_SINK_MAX_BYTES:
                    _stderr_sink(line)
                    return
                fh.write(data)
        except OSError:
            _stderr_sink(line)

    def _close_file_writer(self) -> None:
        if self._file_queue is None or self._file_writer is None:
            return
        try:
            self._file_queue.put(None, timeout=1)
        except queue.Full:
            return
        self._file_writer.join(timeout=5)
