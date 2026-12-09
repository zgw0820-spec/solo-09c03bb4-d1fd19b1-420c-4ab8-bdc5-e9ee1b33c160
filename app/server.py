"""Stdlib-only HTTP server for the Core Framebuffer Cropper.

Run directly::

    python3 -m app.server            # binds 0.0.0.0:${PORT:-8080}

Or via Docker Compose (see ../docker-compose.yml).

API summary
-----------
``POST /api/process``
    Multipart/form-data with file field ``core`` (also accepts ``file`` /
    ``upload`` / ``core_file``) and text fields ``start`` and ``size``
    (aliases: start_addr/address/addr/begin; length/bytes/len/count).
    Alternatively ``application/octet-stream`` with the raw core body and
    ``start``/``size`` in the query string or ``X-Start``/``X-Size``
    headers.  Returns the classification, ranges and artifact descriptor.

``GET /api/jobs``                         recent jobs
``GET /api/jobs/<id>``                    full result / rejection record
``GET /api/jobs/<id>/download``           repeatable cropped-core download
``GET /api/storage``                      product-library disk accounting
``GET /api/health``                       liveness
``GET /``                                 the web UI
"""

from __future__ import annotations

import faulthandler
import json
import math
import os
import re
import shutil
import signal
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import core, multipart, pipeline
from .store import JobStore
from .uploads import (
    STAGE_OK,
    STAGE_PROCESSING,
    STAGE_REJECTED,
    STAGE_TIMEOUT,
    IdleWatchReader,
    UploadIdleTimeout,
    UploadRegistry,
    UploadSettings,
)

_DEBUG = os.environ.get("CROPPER_DEBUG") == "1"


def _dbg(msg: str) -> None:
    if _DEBUG:
        sys.stderr.write(f"[debug {time.monotonic():.3f}] {msg}\n")
        sys.stderr.flush()

WEB_DIR = Path(__file__).resolve().parent / "web"

DATA_DIR = Path(
    os.environ.get("CORE_SHRINK_DATA")
    or str(Path.cwd() / "data")
)
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))

START_KEYS = (
    "start", "start_addr", "start_address", "buffer_start", "buf_start",
    "address", "addr", "begin", "base",
)
SIZE_KEYS = (
    "size", "byte_count", "bytes", "buffer_size", "buf_size",
    "length", "len", "count", "n",
)
FILE_FIELD_NAMES = ("core", "core_file", "file", "upload", "corefile")

STATIC_FILES = {
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}

JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _pick_field(fields: dict[str, str], keys: tuple[str, ...],
                query: dict[str, list[str]], headers) -> str | None:
    for key in keys:
        if key in fields and str(fields[key]).strip() != "":
            return str(fields[key])
    for key in keys:
        if key in query and query[key]:
            return query[key][0]
    for key in keys:
        hv = headers.get("X-" + key.replace("_", "-"))
        if hv:
            return hv
    return None


class CropperHandler(BaseHTTPRequestHandler):
    server_version = "CoreCropper/1.0"
    protocol_version = "HTTP/1.1"

    # Quieter, single-line logs to stderr.
    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(
            f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}\n"
        )

    # ------------------------------------------------------------------ helpers
    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Start, X-Size")

    def send_json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error_json(self, status: int, code: str, message: str,
                         detail: dict | None = None,
                         extra: dict | None = None) -> None:
        body = {"ok": False, "status": "rejected", "error": code,
                "message": message, "detail": detail or {}}
        if extra:
            body.update(extra)
        self.send_json(body, status=status)

    def send_static(self, rel_name: str, content_type: str) -> None:
        path = (WEB_DIR / rel_name).resolve()
        try:
            path.relative_to(WEB_DIR.resolve())
        except ValueError:
            self.send_error_json(403, "FORBIDDEN", "非法静态资源路径。")
            return
        try:
            data = path.read_bytes()
        except OSError:
            self.send_error_json(404, "NOT_FOUND", f"静态资源不存在：{rel_name}")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_html_index(self) -> None:
        self.send_static("index.html", "text/html; charset=utf-8")

    def serve_artifact(self, job_id: str) -> None:
        store: JobStore = self.server.store  # type: ignore[attr-defined]
        if not JOB_ID_RE.match(job_id):
            self.send_error_json(404, "NOT_FOUND", "任务编号无效。")
            return
        meta = store.load_meta(job_id)
        artifact = store.artifact_path(job_id)
        if meta is None or meta.get("status") != "ok" or not artifact.is_file():
            self.send_error_json(404, "ARTIFACT_NOT_FOUND",
                                 "该任务没有可下载的成品（可能已被清理或此前被拒绝）。")
            return
        filename = (meta.get("artifact") or {}).get("filename") or "cropped.core"
        # Sanitize for the Content-Disposition header.
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "cropped.core"
        try:
            st = artifact.stat()
        except OSError:
            self.send_error_json(404, "ARTIFACT_NOT_FOUND", "成品文件在服务端丢失。")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(st.st_size))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{safe_name}"; filename*=UTF-8\'\'{safe_name}',
        )
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Artifact-Size", str(st.st_size))
        self._cors()
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(artifact, "rb") as f:
                shutil.copyfileobj(f, self.wfile, length=1 << 20)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ------------------------------------------------------------------ GET
    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self.send_html_index()
        elif path in STATIC_FILES:
            rel, ctype = STATIC_FILES[path]
            self.send_static(rel, ctype)
        elif re.fullmatch(r"/api/jobs/[0-9a-f]{32}/download", path):
            self.serve_artifact(path.rsplit("/", 2)[-2])
        else:
            self.send_error_json(404, "NOT_FOUND", f"路径不存在：{path}")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        store: JobStore = self.server.store  # type: ignore[attr-defined]

        if path in ("/", "/index.html"):
            self.send_html_index()
            return
        if path in STATIC_FILES:
            rel, ctype = STATIC_FILES[path]
            self.send_static(rel, ctype)
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/health":
            self.send_json({
                "ok": True,
                "service": "core-framebuffer-cropper",
                "version": "1.0.0",
                "supported": "Linux x86-64 ELF core (ET_CORE, EM_X86_64)",
                "data_dir": str(store.root),
            })
            return
        if path == "/api/storage":
            self.send_json({"ok": True, "storage": store.storage_stats()})
            return
        if path == "/api/jobs":
            jobs = store.list_jobs()
            self.send_json({"ok": True, "jobs": jobs, "storage": store.storage_stats()})
            return
        if path == "/api/uploads":
            registry: UploadRegistry = self.server.upload_registry  # type: ignore[attr-defined]
            settings: UploadSettings = self.server.upload_settings  # type: ignore[attr-defined]
            self.send_json({
                "ok": True,
                "uploads": registry.snapshots(settings),
                "settings": settings.snapshot(),
            })
            return
        if path == "/api/upload-settings":
            settings = self.server.upload_settings  # type: ignore[attr-defined]
            self.send_json({"ok": True, "settings": settings.snapshot()})
            return

        m = re.fullmatch(r"/api/jobs/([0-9a-f]{32})", path)
        if m:
            meta = store.load_meta(m.group(1))
            if meta is None:
                self.send_error_json(404, "JOB_NOT_FOUND", "任务不存在或元数据已丢失。")
            else:
                self.send_json({"ok": True, "job": meta})
            return

        m = re.fullmatch(r"/api/jobs/([0-9a-f]{32})/download", path)
        if m:
            self.serve_artifact(m.group(1))
            return

        self.send_error_json(404, "NOT_FOUND", f"未知路径：{path}")

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/upload-settings":
            self._handle_upload_settings()
            return

        if path not in ("/api/process", "/api/analyze"):
            self.send_error_json(404, "NOT_FOUND", f"未知路径：{path}")
            return

        store: JobStore = self.server.store  # type: ignore[attr-defined]
        settings: UploadSettings = self.server.upload_settings  # type: ignore[attr-defined]
        registry: UploadRegistry = self.server.upload_registry  # type: ignore[attr-defined]
        job_id = store.new_job_id()
        job_dir = store.job_dir(job_id)
        upload_path = store.upload_path(job_id)
        query = parse_qs(parsed.query)
        ctype = self.headers.get("Content-Type", "") or ""
        cl_header = self.headers.get("Content-Length")
        try:
            content_length = int(cl_header) if cl_header is not None else None
        except ValueError:
            content_length = None

        registry.begin(
            job_id, content_length=content_length, content_type=ctype
        )
        # Socket-backed idle watcher: bounded polls let a stalled request
        # body time out even while the TCP connection stays open.
        watcher = IdleWatchReader(
            self.rfile, self.connection, settings, registry, job_id
        )

        start_raw = None
        size_raw = None
        source_name = "upload.core"
        final_stage = STAGE_REJECTED
        timed_out = False
        idle_exc: UploadIdleTimeout | None = None

        try:
            if ctype.lower().startswith("multipart/form-data"):
                boundary_match = re.search(
                    r'boundary=(?:"([^"]+)"|([^;]+))', ctype, re.IGNORECASE
                )
                if not boundary_match:
                    raise core.CoreError(
                        "BAD_REQUEST",
                        "multipart/form-data 请求缺少 boundary 参数。",
                        status=400,
                    )
                boundary = (boundary_match.group(1)
                           or boundary_match.group(2)).strip().encode("ascii")
                file_state = {"taken": False}

                def sink_factory(field_name: str, filename: str):
                    # The first file part is the core upload.
                    if not file_state["taken"]:
                        file_state["taken"] = True
                        if filename:
                            source_name = Path(filename).name
                            registry.update(job_id, source_name=source_name)
                        return open(upload_path, "wb")
                    return open(os.devnull, "wb")

                t_parse0 = time.monotonic()
                body_stream: object = watcher
                if cl_header is not None:
                    # Bound parsing to the declared body so an empty or
                    # truncated multipart fails fast instead of blocking.
                    body_stream = multipart.LimitedReader(
                        watcher, int(cl_header or 0))
                fields, files = multipart.parse_multipart(
                    body_stream, boundary, sink_factory
                )
                _dbg(f"multipart parsed in {time.monotonic()-t_parse0:.3f}s "
                     f"fields={list(fields)} files={[(f['name'], f['bytes']) for f in files]} "
                     f"upload_size={upload_path.stat().st_size if upload_path.exists() else -1}")
                if not file_state["taken"] or not upload_path.is_file() \
                        or upload_path.stat().st_size == 0:
                    raise core.CoreError(
                        "NO_FILE",
                        "上传表单中没有收到 core 文件（请使用文件字段 core/file/upload）。",
                        status=400,
                    )
                start_raw = _pick_field(fields, START_KEYS, query, self.headers)
                size_raw = _pick_field(fields, SIZE_KEYS, query, self.headers)
                # Prefer the explicitly recognized file field's filename.
                for fpart in files:
                    if fpart["name"] in FILE_FIELD_NAMES and fpart["filename"]:
                        source_name = Path(fpart["filename"]).name
                        break
                registry.update(job_id, source_name=source_name)

            elif ctype.lower().startswith("application/octet-stream") or \
                    ctype.lower().startswith("application/x-elf") or \
                    (ctype == "" and self.headers.get("Content-Length")):
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    raise core.CoreError(
                        "BAD_REQUEST", "原始二进制上传缺少 Content-Length 或为空。",
                        status=400,
                    )
                name_q = query.get("name") or query.get("filename")
                if name_q:
                    source_name = Path(name_q[0]).name
                    registry.update(job_id, source_name=source_name)
                with open(upload_path, "wb") as out:
                    remaining = length
                    while remaining > 0:
                        chunk = watcher.read(min(1 << 20, remaining))
                        if not chunk:
                            raise core.CoreError(
                                "UPLOAD_TRUNCATED",
                                "上传数据流提前结束，文件不完整。", status=400,
                            )
                        out.write(chunk)
                        remaining -= len(chunk)
                start_raw = _pick_field({}, START_KEYS, query, self.headers)
                size_raw = _pick_field({}, SIZE_KEYS, query, self.headers)

            elif ctype.lower().startswith("application/x-www-form-urlencoded"):
                raise core.CoreError(
                    "BAD_CONTENT_TYPE",
                    "表单编码不能携带文件；请使用 multipart/form-data 上传 core，"
                    "或使用 application/octet-stream 发送原始字节并通过查询参数传 start/size。",
                    status=400,
                )
            else:
                raise core.CoreError(
                    "BAD_CONTENT_TYPE",
                    f"不支持的 Content-Type：{ctype or '(空)'}。请使用 "
                    "multipart/form-data（文件字段）或 application/octet-stream（原始 core）。",
                    status=400,
                )

            # The complete request body is in: from now on we are no longer
            # waiting for data — analysis / cropping has started.  Restore
            # the socket so response writing keeps the server's usual mode.
            watcher.restore_socket()
            registry.set_stage(job_id, STAGE_PROCESSING)

            if start_raw is None:
                raise core.CoreError(
                    "BAD_PARAMS",
                    "缺少缓冲区起始地址 start（支持十进制或 0x 十六进制）。",
                    status=400,
                )
            if size_raw is None:
                raise core.CoreError(
                    "BAD_PARAMS",
                    "缺少选区字节数 size（正整数）。",
                    status=400,
                )

            t_proc0 = time.monotonic()
            result = pipeline.process_upload(
                store, job_id, upload_path, source_name, start_raw, size_raw
            )
            _dbg(f"pipeline done in {time.monotonic()-t_proc0:.3f}s job={job_id}")
            final_stage = STAGE_OK
            registry.set_stage(job_id, STAGE_OK)
            try:
                self.send_json(result, 200)
            except (BrokenPipeError, ConnectionResetError):
                # The artifact + meta are already persisted; the client simply
                # went away (e.g. its own timeout).  Do not turn this into a
                # rejected job.
                self.log_message(
                    "client disconnected before receiving job %s result", job_id
                )

        except UploadIdleTimeout as exc:
            # No new request-body byte within the idle limit while the
            # connection stayed open: stop receiving, release the spool,
            # record a timeout job (no artifact) and close this connection
            # so no body bytes can be mistaken for a next keep-alive request.
            timed_out = True
            idle_exc = exc
            final_stage = STAGE_TIMEOUT
            watcher.restore_socket()
            pipeline.record_upload_timeout(
                store, job_id, exc,
                source_name=source_name, content_type=ctype,
                content_length=content_length,
            )
            registry.finish(
                job_id, STAGE_TIMEOUT, error_code="UPLOAD_IDLE_TIMEOUT",
                message="上传空闲超时，已结束接收并释放暂存空间",
            )
            self.close_connection = True
            try:
                self.send_error_json(
                    408, "UPLOAD_IDLE_TIMEOUT",
                    (
                        f"上传空闲超时：接收期间连续 {exc.idle_seconds:.1f} 秒没有新的请求体字节"
                        f"（空闲时限 {exc.limit_seconds:g} 秒，已接收 {exc.received_bytes} 字节），"
                        "连接虽未断开，服务端仍结束接收、释放暂存空间并将任务记为超时；"
                        "本任务不出片。收包间隔未超限时的慢传不受影响，可重新上传。"
                    ),
                    detail={
                        "received_bytes": exc.received_bytes,
                        "idle_seconds": round(exc.idle_seconds, 3),
                        "idle_timeout_seconds": exc.limit_seconds,
                    },
                    extra={"job_id": job_id},
                )
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.log_message(
                "upload job %s timed out after %.1fs idle (%d bytes received)",
                job_id, exc.idle_seconds, exc.received_bytes,
            )

        except core.CoreError as exc:
            watcher.restore_socket()
            pipeline.record_rejection(
                store, job_id, exc, source_name=source_name,
                start_raw=start_raw, size_raw=size_raw,
            )
            registry.finish(job_id, STAGE_REJECTED, error_code=exc.code,
                            message=exc.message)
            try:
                self.send_error_json(exc.status, exc.code, exc.message, exc.detail,
                                     extra={"job_id": job_id})
            except (BrokenPipeError, ConnectionResetError):
                pass
        except (multipart.MultipartError, ValueError) as exc:
            watcher.restore_socket()
            err = core.CoreError(
                "UPLOAD_PARSE_ERROR",
                f"上传内容解析失败：{exc}。请确认通过表单字段上传完整的 core 文件。",
                status=400,
            )
            pipeline.record_rejection(
                store, job_id, err, source_name=source_name,
                start_raw=start_raw, size_raw=size_raw,
            )
            registry.finish(job_id, STAGE_REJECTED, error_code=err.code,
                            message=err.message)
            try:
                self.send_error_json(400, err.code, err.message,
                                     extra={"job_id": job_id})
            except (BrokenPipeError, ConnectionResetError):
                pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            watcher.restore_socket()
            err = core.CoreError(
                "INTERNAL_ERROR",
                f"服务器处理时发生未预期错误：{type(exc).__name__}: {exc}",
                status=500,
            )
            pipeline.record_rejection(
                store, job_id, err, source_name=source_name,
                start_raw=start_raw, size_raw=size_raw,
            )
            registry.finish(job_id, STAGE_REJECTED, error_code=err.code,
                            message=err.message)
            try:
                self.send_error_json(500, err.code, err.message,
                                     extra={"job_id": job_id})
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            # Idempotent: the timeout path already finished the tracker.
            if not timed_out:
                registry.finish(job_id, final_stage)
            # Make sure the socket never keeps the poll timeout into the
            # next keep-alive request on this connection.
            watcher.restore_socket()
            if idle_exc is None and job_dir.exists():
                # Defensive: any leftover spool file is released.
                store.cleanup_upload(job_id)

    def _handle_upload_settings(self) -> None:
        """GET/POST the process-wide upload idle-timeout setting.

        Body (JSON): ``{"idle_timeout_seconds": 30}``; ``0`` / ``null`` /
        negative-meaning tokens disable the limit.  Changes take effect
        immediately, including for uploads already in progress.
        """
        settings: UploadSettings = self.server.upload_settings  # type: ignore[attr-defined]
        if self.command != "POST":
            self.send_json({"ok": True, "settings": settings.snapshot()})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 65536:
            self.send_error_json(
                400, "BAD_PARAMS",
                "设置请求需要 JSON 请求体（不超过 64 KiB）。",
            )
            return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_error_json(
                400, "BAD_PARAMS", "请求体不是合法 JSON。",
            )
            return
        if not isinstance(payload, dict):
            self.send_error_json(400, "BAD_PARAMS", "请求体必须是 JSON 对象。")
            return

        key = next(
            (k for k in ("idle_timeout_seconds", "idle_timeout", "timeout_seconds")
             if k in payload),
            None,
        )
        if key is None:
            self.send_error_json(
                400, "BAD_PARAMS",
                "缺少字段 idle_timeout_seconds（秒；用 0 或 null 关闭时限）。",
            )
            return
        value = payload[key]
        try:
            if value is None:
                settings.update(None)
            elif isinstance(value, bool):
                raise ValueError
            else:
                seconds = float(value)
                if not math.isfinite(seconds) or seconds < 0:
                    raise ValueError
                if seconds == 0:
                    settings.update(None)
                else:
                    settings.update(seconds)
        except (TypeError, ValueError):
            self.send_error_json(
                400, "BAD_PARAMS",
                "idle_timeout_seconds 必须是正数秒，或用 0 / null 关闭时限。",
            )
            return
        self.send_json({"ok": True, "settings": settings.snapshot()})


def build_server(data_dir: str | Path | None = None,
                 host: str | None = None, port: int | None = None
                 ) -> ThreadingHTTPServer:
    store = JobStore(data_dir or DATA_DIR)
    httpd = ThreadingHTTPServer(
        (host or HOST, int(port if port is not None else PORT)),
        CropperHandler,
    )
    httpd.store = store  # type: ignore[attr-defined]
    # Process-wide mutable upload idle-timeout setting + live upload table.
    httpd.upload_settings = UploadSettings()  # type: ignore[attr-defined]
    httpd.upload_registry = UploadRegistry()  # type: ignore[attr-defined]
    httpd.daemon_threads = True
    return httpd


def main() -> None:
    if os.environ.get("CROPPER_FAULTHANDLER") == "1":
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    httpd = build_server()
    store: JobStore = httpd.store  # type: ignore[attr-defined]
    sys.stderr.write(
        f"Core Framebuffer Cropper listening on http://{HOST}:{PORT} "
        f"(data dir: {store.root})\n"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\nShutting down.\n")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
