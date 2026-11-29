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
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from app.config import ComplianceProfile, Settings, get_settings


# The legacy file sink is reachable from anonymous public traffic, so its disk
# use is fixed: the live file and one rotated predecessor together never exceed
# this many bytes. Older records are discarded on rotation.
FILE_SINK_MAX_BYTES = 64 * 1024
_FILE_SEGMENT_MAX_BYTES = FILE_SINK_MAX_BYTES // 2
_ROTATED_SUFFIX = ".1"
_FILE_SINK_FLAGS = os.O_CREAT | os.O_WRONLY | os.O_APPEND


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _open_segment(path: str) -> tuple[int, int]:
    """Open (creating 0600) the live audit file and size that same descriptor."""
    fd = os.open(path, _FILE_SINK_FLAGS, 0o600)
    try:
        return fd, os.fstat(fd).st_size
    except BaseException:
        os.close(fd)
        raise


def _report_dropped(*, trace_id: str, event: str, reason: str) -> None:
    print(
        f"[AUDIT-DROPPED] trace_id={trace_id} event={event} reason={reason}",
        file=sys.stderr,
    )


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
                self._append_bounded(line, trace_id=trace_id, event=event)
            else:
                print(f"[AUDIT] {line}", file=sys.stderr)

            self._prev_chain = chain

    def _append_bounded(self, line: str, *, trace_id: str, event: str) -> None:
        """Append within ``FILE_SINK_MAX_BYTES`` across the file and one rotation.

        Caller holds ``self._lock``. The size decision is taken from the open
        descriptor that receives the write, never from a separate path lookup.
        """
        data = (line + "\n").encode("utf-8")
        if len(data) > _FILE_SEGMENT_MAX_BYTES:
            _report_dropped(trace_id=trace_id, event=event, reason="oversize")
            return
        path = self.s.audit_path
        fd, size = _open_segment(path)
        if size + len(data) > _FILE_SEGMENT_MAX_BYTES:
            os.close(fd)
            os.replace(path, path + _ROTATED_SUFFIX)
            fd, size = _open_segment(path)
        try:
            if size + len(data) > _FILE_SEGMENT_MAX_BYTES:
                # Another writer refilled the path after rotation. Never
                # exceed the ceiling; the response must not fail on audit.
                _report_dropped(trace_id=trace_id, event=event, reason="full")
                return
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
        finally:
            os.close(fd)
