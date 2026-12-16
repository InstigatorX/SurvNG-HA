"""Per-entry outage history shared by polling and the native event stream."""

from __future__ import annotations

import logging
import socket
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic

from .api import (
    SurvNGConnectionError,
    SurvNGHTTPError,
    SurvNGStreamEnded,
    SurvNGTLSError,
    SurvNGUnavailableError,
)
from .models import SurvNGPayloadError

LOGGER = logging.getLogger(__name__)


def failure_reason(error: Exception) -> str:
    """Never include URLs, response bodies or exception text in outage data."""
    if isinstance(error, SurvNGTLSError):
        return "tls"
    if isinstance(error, SurvNGPayloadError):
        return "invalid_payload"
    if isinstance(error, SurvNGStreamEnded):
        return "stream_ended"
    if isinstance(error, SurvNGUnavailableError):
        return "http_503"
    if isinstance(error, SurvNGHTTPError):
        return f"http_{error.status}"
    cause = error.__cause__ or error
    if isinstance(cause, TimeoutError):
        return "timeout"
    if isinstance(cause, socket.gaierror) or isinstance(cause.__cause__, socket.gaierror):
        return "dns"
    if isinstance(cause, ConnectionRefusedError) or isinstance(cause.__cause__, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(cause, ConnectionResetError):
        return "connection_reset"
    if isinstance(error, (SurvNGConnectionError, OSError)):
        return "connection_error"
    return "api_error"


@dataclass
class _Outage:
    number: int
    started: float
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    failures: Counter[str] = field(default_factory=Counter)
    first_reason: dict[str, str] = field(default_factory=dict)
    last_reason: dict[str, str] = field(default_factory=dict)
    pending: set[str] = field(default_factory=set)
    reported: set[tuple[str, str]] = field(default_factory=set)

    def snapshot(self) -> dict:
        return {
            "number": self.number,
            "started_at": self.started_at,
            "duration_seconds": round(monotonic() - self.started, 2),
            "failures": dict(self.failures),
            "first_reason": dict(self.first_reason),
            "last_reason": dict(self.last_reason),
            "pending": sorted(self.pending),
        }


# A stream can end cleanly just before the fallback poll encounters a refused connection.
_TRANSPORT = {"connection_error", "connection_refused", "connection_reset", "timeout", "dns",
              "stream_ended", "http_502", "http_503", "http_504"}


class ConnectionHealth:
    """Event-loop owned. Only overlapping transport failures share an outage."""

    def __init__(self, entry_id: str) -> None:
        self.entry_id = entry_id
        self._active: list[_Outage] = []
        self._recent: deque[dict] = deque(maxlen=32)
        self._total = 0
        self.poll_in_progress = False

    def failed(self, source: str, error: Exception) -> str:
        reason = failure_reason(error)
        now = monotonic()
        outage = next((item for item in self._active if source in item.pending), None)
        if outage is None and reason in _TRANSPORT:
            outage = next((item for item in self._active if now - item.started <= 30
                           and all(item.last_reason.get(key, "connection_error") in _TRANSPORT for key in item.pending)), None)
        if outage is None:
            self._total += 1
            outage = _Outage(self._total, now)
            self._active.append(outage)
            LOGGER.warning("SurvNG %s outage #%d started on %s (%s), retrying",
                           self.entry_id, outage.number, source, reason)
        elif reason not in _TRANSPORT and (source, reason) not in outage.reported:
            LOGGER.warning("SurvNG %s outage #%d encountered %s on %s", self.entry_id, outage.number, reason, source)
        elif source not in outage.pending:
            LOGGER.debug("SurvNG %s outage #%d also affects %s (%s)", self.entry_id, outage.number, source, reason)
        outage.reported.add((source, reason))
        outage.pending.add(source)
        outage.failures[source] += 1
        outage.first_reason.setdefault(source, reason)
        outage.last_reason[source] = reason
        return reason

    def recovered(self, source: str) -> bool:
        """Return whether this source was previously unavailable."""
        outage = next((item for item in self._active if source in item.pending), None)
        if outage is None:
            return False
        outage.pending.remove(source)
        # A fallback request may still fail after the stream handshake. Keep
        # the outage open until that request has actually confirmed recovery.
        if (source == "stream" and self.poll_in_progress and outage.last_reason[source] in _TRANSPORT
                and not any("poll" in item.pending for item in self._active)):
            outage.pending.add("poll")
        if outage.pending:
            LOGGER.info("SurvNG %s %s reconnected during outage #%d, waiting for %s",
                        self.entry_id, source, outage.number, ", ".join(sorted(outage.pending)))
            return True
        self._active.remove(outage)
        record = outage.snapshot()
        record["recovered_at"] = datetime.now(UTC).isoformat()
        self._recent.append(record)
        LOGGER.info("SurvNG %s reconnected after %.2fs (outage #%d, failures %s, last reasons %s)",
                    self.entry_id, record["duration_seconds"], outage.number, record["failures"], record["last_reason"])
        return True

    def diagnostics(self) -> dict:
        return {"outages": self._total, "active": [item.snapshot() for item in self._active],
                "recent": list(self._recent)}
