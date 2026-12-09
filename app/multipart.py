"""A small streaming multipart/form-data parser.

The file part is handed to a sink and written to disk in 1 MiB chunks; no
part body is ever accumulated in memory (text fields are tiny and capped).
Works directly on the HTTP connection's buffered reader.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Callable

_DEBUG = os.environ.get("CROPPER_DEBUG") == "1"


def _mp_dbg(msg: str) -> None:
    if _DEBUG:
        sys.stderr.write(f"[mp {time.monotonic():.3f}] {msg}\n")
        sys.stderr.flush()


class MultipartError(ValueError):
    pass


class LimitedReader:
    """Cap reads at ``limit`` bytes (the HTTP request Content-Length).

    Returns ``b""`` once the budget is exhausted, so a missing / truncated
    multipart body makes the parser fail instead of blocking on a keep-alive
    socket that has no more data.  Exposes both ``read`` and ``read1`` so
    :class:`PushbackReader` keeps its short-read behaviour.
    """

    def __init__(self, raw, limit: int):
        self.raw = raw
        self.remaining = max(0, int(limit))

    def _cap(self, n: int) -> int:
        if n is None or n < 0 or n > self.remaining:
            return self.remaining
        return n

    def read(self, n: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        n = self._cap(n)
        data = self.raw.read(n)
        self.remaining -= len(data)
        return data

    def read1(self, n: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        n = self._cap(n)
        read1 = getattr(self.raw, "read1", None)
        if callable(read1):
            data = read1(n)
        else:
            data = self.raw.read(n)
        self.remaining -= len(data)
        return data


class PushbackReader:
    """Wrap a buffered binary reader with a small pushback buffer.

    Reads use ``read1`` when available (BufferedReader): unlike ``read(n)``
    on a blocking socket, ``read1`` returns as soon as one underlying read
    yields data instead of trying to fill ``n`` bytes.  That matters for
    boundary-delimited multipart bodies whose final chunk is shorter than the
    requested buffer and whose sender keeps the connection open waiting for
    the HTTP response — a filling ``read(n)`` would block past the boundary.
    """

    def __init__(self, raw):
        self.raw = raw
        self._pb = bytearray()
        self._read1 = callable(getattr(raw, "read1", None))

    def _raw_read(self, n: int) -> bytes:
        if self._read1:
            return self.raw.read1(n)
        return self.raw.read(n)

    def read(self, n: int = -1) -> bytes:
        """Return up to ``n`` bytes with short-read semantics.

        If the pushback buffer already holds bytes, return those (up to
        ``n``) immediately — never block trying to fill ``n``.  Only touch
        the underlying stream when the pushback buffer is empty, and use
        ``read1`` there so a single available chunk is returned instead of
        filling the requested size (which would block on a boundary-delimited
        tail that is shorter than ``n`` while the sender keeps the connection
        open).
        """
        if n is None or n < 0:
            if self._pb:
                data = bytes(self._pb)
                self._pb.clear()
                return data
            return self._raw_read(1 << 20)
        if self._pb:
            data = bytes(self._pb[:n])
            del self._pb[:n]
            return data
        data = self._raw_read(n)
        _mp_dbg(f"PushbackReader.read raw n={n} -> {len(data)}")
        return data

    def pushback(self, data: bytes) -> None:
        if data:
            self._pb = bytearray(data) + self._pb

    def readline(self) -> bytes:
        idx = self._pb.find(b"\n")
        if idx >= 0:
            line = bytes(self._pb[: idx + 1])
            del self._pb[: idx + 1]
            return line
        data = bytearray(self._pb)
        self._pb.clear()
        while True:
            chunk = self._raw_read(1 << 16)
            if not chunk:
                return bytes(data)
            data += chunk
            idx = data.find(b"\n")
            if idx >= 0:
                line = bytes(data[: idx + 1])
                self._pb = bytearray(data[idx + 1 :])
                return line


class _ByteSink:
    def __init__(self, limit: int):
        self.buf = bytearray()
        self.limit = limit

    def write(self, data: bytes) -> int:
        if len(self.buf) + len(data) > self.limit:
            raise MultipartError(f"文本字段超过 {self.limit} 字节上限")
        self.buf.extend(data)
        return len(data)

    def close(self) -> None:
        pass


def _content_disposition_param(header: str, param: str) -> str | None:
    # Find param="value" or param=value in a Content-Disposition header.
    needle = param.lower() + "="
    parts = header.split(";")
    for part in parts:
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key.strip().lower() == needle.rstrip("="):
            value = value.strip().strip('"')
            return value
    return None


def _stream_until_marker(pr: PushbackReader, marker: bytes, sink) -> int:
    """Stream bytes until ``marker``; write preceding bytes to sink.

    The marker (leading CRLF + boundary delimiter) is consumed and any bytes
    after it are pushed back for header/line parsing.
    """
    carry = b""
    written = 0
    keep = len(marker) - 1
    iterations = 0
    while True:
        iterations += 1
        chunk = pr.read(1 << 20)
        _mp_dbg(f"scanner iter={iterations} read={len(chunk)} carry={len(carry)} written={written}")
        if not chunk:
            if carry:
                sink.write(carry)
                written += len(carry)
            raise MultipartError("multipart 请求体不完整：未找到结束边界")
        buf = carry + chunk
        idx = buf.find(marker)
        if idx >= 0:
            if idx:
                sink.write(buf[:idx])
                written += idx
            rest = buf[idx + len(marker) :]
            if rest:
                pr.pushback(rest)
            _mp_dbg(f"marker found at idx={idx} written={written} rest={len(rest)}")
            return written
        if len(buf) > keep:
            out = buf[: len(buf) - keep]
            sink.write(out)
            written += len(out)
            carry = buf[len(buf) - keep :]
        else:
            carry = bytes(buf)


def _read_headers(pr: PushbackReader) -> dict[str, str]:
    headers: dict[str, str] = {}
    while True:
        line = pr.readline()
        if not line:
            raise MultipartError("multipart 部分头不完整（连接提前结束）")
        if line in (b"\r\n", b"\n"):
            return headers
        text = line.decode("utf-8", "replace").rstrip("\r\n")
        if ":" in text:
            key, value = text.split(":", 1)
            headers[key.strip().lower()] = value.strip()


def parse_multipart(
    rfile,
    boundary: bytes,
    file_sink_factory: Callable[[str, str], object],
    field_limit: int = 1 << 20,
) -> tuple[dict[str, str], list[dict]]:
    """Parse a multipart body from ``rfile``.

    ``file_sink_factory(field_name, filename)`` returns a sink with
    ``write(bytes)``/``close()`` for each file part.  Returns
    ``(text_fields, file_parts)`` where file_parts records
    ``{"name", "filename", "bytes"}``.
    """
    pr = PushbackReader(rfile)
    boundary_token = b"--" + boundary
    marker = b"\r\n--" + boundary

    # Locate the first boundary line (there may be a preamble).
    located = False
    for _ in range(10000):
        line = pr.readline()
        if not line:
            raise MultipartError("multipart 请求体为空或连接提前结束")
        if line.rstrip(b"\r\n").startswith(boundary_token):
            located = True
            break
    if not located:
        raise MultipartError("未在请求体中找到 multipart 起始边界")

    fields: dict[str, str] = {}
    files: list[dict] = []

    while True:
        headers = _read_headers(pr)
        cd = headers.get("content-disposition", "")
        name = _content_disposition_param(cd, "name") or ""
        filename = _content_disposition_param(cd, "filename")

        if filename is not None:
            sink = file_sink_factory(name, filename)
            try:
                nbytes = _stream_until_marker(pr, marker, sink)
            finally:
                close = getattr(sink, "close", None)
                if callable(close):
                    close()
            files.append({"name": name, "filename": filename, "bytes": nbytes})
        else:
            sink = _ByteSink(field_limit)
            _stream_until_marker(pr, marker, sink)
            fields[name] = sink.buf.decode("utf-8", "replace")

        suffix = pr.readline()
        if not suffix:
            raise MultipartError("multipart 结束边界缺失（上传可能断尾）")
        # After "--boundary" the wire has either CRLF (next part) or
        # "--CRLF" (final closing delimiter).
        if suffix.strip() == b"--":
            break

    return fields, files
