"""Runtime state for in-flight uploads and the configurable idle timeout.

Three pieces live here:

* :class:`UploadSettings` — the process-wide, mutable upload idle-timeout
  setting.  Operators change it from the web page / API without restarting
  the service, and every blocked read of an upload already in progress
  picks up the new value on its next socket poll, so changes apply to
  in-flight uploads as well.
* :class:`UploadRegistry` — live per-job state (current stage, request-body
  bytes actually received by the server, last-progress timestamp) plus
  recently finished jobs.  It backs the operator page and
  ``GET /api/uploads``.
* :class:`IdleWatchReader` — wraps the HTTP input stream.  Each read polls
  the socket with a bounded timeout instead of blocking forever; when no
  new request-body byte has arrived for longer than the configured limit
  (even though the TCP connection is still open) it raises
  :class:`UploadIdleTimeout`.  Slow uploads whose inter-packet gaps stay
  below the limit are never disturbed.

Only the Python standard library is used.
"""

from __future__ import annotations

import math
import os
import select
import threading
import time
from typing import Any

# Socket polls last at most this long, so runtime setting changes (and the
# idle check itself) take effect within roughly one second.
MIN_POLL_SECONDS = 0.05
MAX_POLL_SECONDS = 1.0

# Finished jobs stay visible in the live uploads panel for this long; their
# persistent history always remains in meta.json / GET /api/jobs.
FINISHED_RETAIN_SECONDS = 120.0

# Stages of one job, from the server's point of view.
STAGE_RECEIVING = "receiving"      # request body still coming in (waiting on data)
STAGE_PROCESSING = "processing"    # full body received; ELF analysis / cropping
STAGE_OK = "ok"
STAGE_REJECTED = "rejected"
STAGE_TIMEOUT = "timeout"
TERMINAL_STAGES = frozenset({STAGE_OK, STAGE_REJECTED, STAGE_TIMEOUT})

DEFAULT_TIMEOUT_SECONDS = 60.0
_DISABLED_TOKENS = frozenset(
    {"", "0", "off", "none", "disabled", "disable", "false", "no"}
)


class UploadIdleTimeout(Exception):
    """Raised when the request body stalls longer than the idle limit.

    The TCP connection may still be open; the caller is expected to stop
    receiving, release the spool file and record the job as timed out
    (without producing an artifact).
    """

    def __init__(self, idle_seconds: float, limit_seconds: float,
                 received_bytes: int):
        super().__init__(
            f"upload idle timeout: no new request-body byte for "
            f"{idle_seconds:.1f}s (limit {limit_seconds:g}s), "
            f"{received_bytes} bytes received"
        )
        self.idle_seconds = float(idle_seconds)
        self.limit_seconds = float(limit_seconds)
        self.received_bytes = int(received_bytes)


def _parse_default_timeout() -> float | None:
    """Read ``CROPPER_UPLOAD_IDLE_TIMEOUT`` (seconds; 0/off disables)."""
    raw = os.environ.get("CROPPER_UPLOAD_IDLE_TIMEOUT")
    if raw is None:
        return DEFAULT_TIMEOUT_SECONDS
    token = raw.strip().lower()
    if token in _DISABLED_TOKENS:
        return None
    try:
        value = float(token)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        return None
    return value


class UploadSettings:
    """Mutable, thread-safe holder for the upload idle-timeout setting."""

    def __init__(self, timeout_seconds: float | None | str = "env"):
        if timeout_seconds == "env":
            timeout_seconds = _parse_default_timeout()
        self._lock = threading.Lock()
        self._timeout: float | None = None
        self._updated_wall: float = time.time()
        self.update(timeout_seconds)

    def get_timeout(self) -> float | None:
        with self._lock:
            return self._timeout

    def update(self, timeout_seconds: float | None) -> float | None:
        """Set the limit in seconds; ``None`` (or ``0``) disables it."""
        if timeout_seconds is None:
            new_value: float | None = None
        elif isinstance(timeout_seconds, bool) or not isinstance(
            timeout_seconds, (int, float)
        ):
            raise ValueError("idle timeout must be a number of seconds or null")
        else:
            value = float(timeout_seconds)
            if not math.isfinite(value) or value <= 0:
                raise ValueError("idle timeout must be a positive number of seconds")
            new_value = value
        with self._lock:
            self._timeout = new_value
            self._updated_wall = time.time()
            return self._timeout

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            timeout = self._timeout
            updated = self._updated_wall
        return {
            "idle_timeout_seconds": timeout,
            "idle_timeout_enabled": timeout is not None,
            "updated_at_epoch": updated,
            # Changes are read on every socket poll, so they reach uploads
            # that are already blocked on data.
            "applies_to_in_flight": True,
        }


class UploadRegistry:
    """Thread-safe live table of upload jobs (and recently finished ones)."""

    def __init__(self, retain_seconds: float = FINISHED_RETAIN_SECONDS):
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._retain_seconds = retain_seconds

    # -- mutations ---------------------------------------------------------
    def begin(self, job_id: str, *, content_length: int | None = None,
              content_type: str = "") -> dict[str, Any]:
        now_m = time.monotonic()
        now_wall = time.time()
        entry = {
            "job_id": job_id,
            "stage": STAGE_RECEIVING,
            "received_bytes": 0,
            "content_length": content_length,
            "content_type": content_type,
            "source_name": None,
            "started_m": now_m,
            "started_wall": now_wall,
            "last_m": now_m,
            "last_wall": now_wall,
            "ended_m": None,
            "ended_wall": None,
            "error_code": None,
            "message": None,
        }
        with self._lock:
            self._prune_locked(now_m)
            self._jobs[job_id] = entry
        return entry

    def note_bytes(self, job_id: str, count: int) -> None:
        if count <= 0:
            return
        now_m = time.monotonic()
        now_wall = time.time()
        with self._lock:
            entry = self._jobs.get(job_id)
            if entry is None or entry["stage"] in TERMINAL_STAGES:
                return
            entry["received_bytes"] += count
            entry["last_m"] = now_m
            entry["last_wall"] = now_wall

    def set_stage(self, job_id: str, stage: str, **fields: Any) -> None:
        with self._lock:
            entry = self._jobs.get(job_id)
            if entry is None:
                return
            entry["stage"] = stage
            for key, value in fields.items():
                if key in entry:
                    entry[key] = value

    def update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            entry = self._jobs.get(job_id)
            if entry is None:
                return
            for key, value in fields.items():
                if key in entry:
                    entry[key] = value

    def finish(self, job_id: str, stage: str, *,
               error_code: str | None = None,
               message: str | None = None) -> None:
        now_m = time.monotonic()
        now_wall = time.time()
        with self._lock:
            entry = self._jobs.get(job_id)
            if entry is None:
                return
            entry["stage"] = stage
            entry["ended_m"] = now_m
            entry["ended_wall"] = now_wall
            if error_code is not None:
                entry["error_code"] = error_code
            if message is not None:
                entry["message"] = message
            self._prune_locked(now_m)

    # -- reads -------------------------------------------------------------
    def idle_seconds(self, job_id: str) -> float | None:
        with self._lock:
            entry = self._jobs.get(job_id)
            if entry is None:
                return None
            return time.monotonic() - entry["last_m"]

    def received_bytes(self, job_id: str) -> int:
        with self._lock:
            entry = self._jobs.get(job_id)
            return 0 if entry is None else entry["received_bytes"]

    def snapshots(self, settings: UploadSettings) -> list[dict[str, Any]]:
        now_m = time.monotonic()
        now_wall = time.time()
        limit = settings.get_timeout()
        with self._lock:
            self._prune_locked(now_m)
            return [
                self._snapshot_locked(entry, now_m, now_wall, limit)
                for entry in self._jobs.values()
            ]

    # -- internals ---------------------------------------------------------
    def _prune_locked(self, now_m: float) -> None:
        dead = [
            job_id
            for job_id, entry in self._jobs.items()
            if entry["stage"] in TERMINAL_STAGES
            and entry["ended_m"] is not None
            and now_m - entry["ended_m"] > self._retain_seconds
        ]
        for job_id in dead:
            self._jobs.pop(job_id, None)

    @staticmethod
    def _snapshot_locked(entry: dict[str, Any], now_m: float,
                         now_wall: float,
                         idle_limit: float | None) -> dict[str, Any]:
        ended_m = entry["ended_m"] if entry["ended_m"] is not None else now_m
        elapsed = max(0.0, ended_m - entry["started_m"])
        idle = max(0.0, now_m - entry["last_m"])
        content_length = entry["content_length"]
        fraction = None
        if content_length:
            fraction = min(1.0, entry["received_bytes"] / content_length)
        return {
            "job_id": entry["job_id"],
            "stage": entry["stage"],
            "received_bytes": entry["received_bytes"],
            "content_length": content_length,
            "content_type": entry["content_type"],
            "source_name": entry["source_name"],
            "started_at_epoch": entry["started_wall"],
            "ended_at_epoch": entry["ended_wall"],
            "elapsed_seconds": round(elapsed, 3),
            "idle_seconds": round(idle, 3),
            "progress_fraction": round(fraction, 4) if fraction is not None else None,
            "error_code": entry["error_code"],
            "message": entry["message"],
            "idle_timeout_seconds": idle_limit,
            "snapshot_at_epoch": now_wall,
        }


class IdleWatchReader:
    """Wrap an HTTP input stream with request-body progress tracking.

    ``read`` / ``read1`` behave like the underlying stream's, but the socket
    is watched with :func:`select.select` using bounded poll windows: each
    window either yields data (counted in the :class:`UploadRegistry`) or,
    when the configured idle limit has elapsed without a single new byte,
    raises :class:`UploadIdleTimeout`.

    ``select`` is used instead of socket timeouts on purpose: once a
    blocking socket read times out, CPython marks its SocketIO as timed out
    and every later read raises ``OSError: cannot read from timed out
    object`` — which would make the runtime "disable the limit" case
    unusable.  Polling leaves the socket and its buffered reader untouched,
    so with the limit disabled (or disabled mid-upload) the read blocks
    exactly like an ordinary request-body read.
    """

    def __init__(self, raw, sock, settings: UploadSettings,
                 registry: UploadRegistry, job_id: str):
        self.raw = raw
        self.sock = sock
        self.settings = settings
        self.registry = registry
        self.job_id = job_id
        try:
            self._fileno = sock.fileno()
        except OSError:
            self._fileno = -1
        self._blocking = self._socket_is_blocking()
        # Bytes drained non-blockingly from the C-level BufferedReader and
        # waiting to be handed back by read()/read1().
        self._drained = bytearray()

    def _socket_is_blocking(self) -> bool:
        try:
            return bool(self.sock.getblocking())
        except OSError:
            return True

    def _buffered_bytes_available(self) -> bool:
        """Return True when the buffered reader already holds body bytes.

        Header parsing on a keep-alive connection can over-read the first
        request-body bytes into the BufferedReader's *C-level* internal
        buffer (invisible to Python attributes, and no longer present in the
        kernel socket buffer, so ``select`` reports the fd as not readable).
        A non-blocking ``peek(1)`` reveals those bytes without consuming
        them and without blocking.
        """
        if self._drained:
            return True
        peek = getattr(self.raw, "peek", None)
        if not callable(peek):
            return False
        if self._blocking:
            try:
                self.sock.setblocking(False)
            except OSError:
                return False
            try:
                try:
                    return bool(peek(1))
                except (BlockingIOError, OSError):
                    # No buffered bytes and nothing on the wire right now.
                    return False
            finally:
                try:
                    self.sock.setblocking(True)
                except OSError:
                    pass
        try:
            return bool(peek(1))
        except (BlockingIOError, OSError):
            return False

    def _drain_nonblocking(self, n: int) -> bytes:
        """Pull currently-buffered bytes without blocking.

        Uses a non-blocking ``read1`` (its default Python-level buffer is
        8 KiB) so the data comes from the BufferedReader's C buffer first;
        any bytes beyond what the caller asked for are parked in
        ``self._drained`` for the next call.
        """
        if self._drained:
            if n is None or n < 0:
                data = bytes(self._drained)
                self._drained.clear()
                return data
            data = bytes(self._drained[:n])
            del self._drained[:n]
            return data
        if self._blocking:
            self.sock.setblocking(False)
            try:
                return self._read_nonblocking(n)
            finally:
                self.sock.setblocking(True)
        return self._read_nonblocking(n)

    def _read_nonblocking(self, n: int) -> bytes:
        read1 = getattr(self.raw, "read1", None)
        read_fn = read1 if callable(read1) else self.raw.read
        want = -1 if n is None or n < 0 else n
        try:
            return read_fn(want)
        except BlockingIOError:
            # Nothing buffered and nothing on the wire right now.
            return b""
        except OSError:
            return b""

    def read(self, n: int = -1) -> bytes:
        return self._watch(n, self.raw.read)

    def read1(self, n: int = -1) -> bytes:
        read1 = getattr(self.raw, "read1", None)
        read_fn = read1 if callable(read1) else self.raw.read
        return self._watch(n, read_fn)

    def _watch(self, n: int, read_fn) -> bytes:
        # Serve bytes previously drained from the C buffer first.
        if self._drained:
            if n is None or n < 0:
                data = bytes(self._drained)
                self._drained.clear()
            else:
                data = bytes(self._drained[:n])
                del self._drained[:n]
            if data:
                self.registry.note_bytes(self.job_id, len(data))
            return data

        while True:
            # Bytes already pulled into the buffered reader (common on
            # keep-alive connections): serve them without waiting on the
            # socket and count them as fresh progress.
            if self._buffered_bytes_available():
                data = self._drain_nonblocking(n)
                if data:
                    self.registry.note_bytes(self.job_id, len(data))
                return data

            limit = self.settings.get_timeout()
            idle = self.registry.idle_seconds(self.job_id)
            if limit is None or idle is None:
                # Idle limit disabled (or turned off while we were waiting):
                # block for data like an ordinary request-body read.
                data = read_fn(n)
                if data:
                    self.registry.note_bytes(self.job_id, len(data))
                return data
            if idle >= limit:
                raise UploadIdleTimeout(
                    idle, limit, self.registry.received_bytes(self.job_id)
                )

            wait = min(MAX_POLL_SECONDS,
                       max(MIN_POLL_SECONDS, limit - idle))
            try:
                readable, _, _ = select.select([self._fileno], [], [], wait)
            except (OSError, ValueError):
                # fd closed / invalid: let the actual read surface the error.
                data = read_fn(n)
                if data:
                    self.registry.note_bytes(self.job_id, len(data))
                return data
            if not readable:
                # Nothing on the wire in this poll window; before counting
                # it as idle, re-check the C buffer (data may have landed
                # there between the select entry and now).
                if self._buffered_bytes_available():
                    data = self._drain_nonblocking(n)
                    if data:
                        self.registry.note_bytes(self.job_id, len(data))
                    return data
                # Genuinely idle: loop to re-check the limit and pick up
                # runtime setting changes.
                continue
            data = read_fn(n)
            if data:
                self.registry.note_bytes(self.job_id, len(data))
            return data

    def restore_socket(self) -> None:
        """Compatibility no-op: polling never leaves the socket non-blocking."""
        try:
            if not self.sock.getblocking():
                self.sock.setblocking(True)
        except OSError:
            pass
        return None
