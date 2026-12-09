#!/usr/bin/env python3
"""End-to-end checks for the upload idle-timeout feature.

Like tests/e2e_check.py this starts ``python3 -m app.server`` on an
ephemeral port with a temp data directory, then drives raw sockets so an
upload can be deliberately stalled *with the TCP connection still open*.

Covered requirements
--------------------
* server-visible per-job request-body bytes / no-progress duration / stage;
* stall past the idle limit -> 408 UPLOAD_IDLE_TIMEOUT while the socket is
  open, spool released, job recorded as ``timeout`` with no artifact
  (multipart AND raw octet-stream);
* a slow upload whose packet gaps stay under the limit still completes;
* the limit can be changed / disabled at runtime without a restart and the
  change applies to an upload already in flight;
* disabling the limit makes a not-yet-timed-out upload keep waiting, then
  complete normally after data resumes;
* processing / cropping after the full body is unaffected by the limit;
* the existing happy-path upload API stays fully compatible.

Usage:  python3 -I tests/timeout_check.py [fixtures_dir]
Exit code 0 only if every check passes.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIX = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/corelab/fixtures")
PORT = int(os.environ.get("TIMEOUT_E2E_PORT", "18091"))

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


# ---------------------------------------------------------------- HTTP utils
class Api:
    """Keep-alive JSON client on a separate connection (for polling)."""

    def __init__(self, port: int):
        self.port = port
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)

    def request(self, method: str, path: str, body: bytes | None = None,
                headers: dict | None = None):
        self.conn.request(method, path, body=body, headers=headers or {})
        resp = self.conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data

    def get_json(self, path: str):
        st, _, body = self.request("GET", path)
        return st, json.loads(body)

    def post_json(self, path: str, obj: dict):
        body = json.dumps(obj).encode()
        st, _, raw = self.request("POST", path, body,
                                  {"Content-Type": "application/json"})
        try:
            return st, json.loads(raw)
        except json.JSONDecodeError:
            return st, {}


def raw_connection(timeout: float = 30.0) -> socket.socket:
    s = socket.create_connection(("127.0.0.1", PORT), timeout=timeout)
    return s


def recv_response(sock: socket.socket) -> tuple[int, bytes]:
    """Read a full HTTP/1.1 response (no chunked encoding is used here)."""
    sock.settimeout(15)
    chunks: list[bytes] = []
    while True:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            break
        if not data:
            break
        chunks.append(data)
        head, _, rest = b"".join(chunks).partition(b"\r\n\r\n")
        if not rest:
            continue
        m_len = None
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                m_len = int(line.split(b":", 1)[1].strip())
        if m_len is not None and len(rest) >= m_len:
            break
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin1")
    status = int(status_split(status_line))
    return status, body


def status_split(status_line: str) -> str:
    parts = status_line.split(" ")
    return parts[1] if len(parts) > 1 else "0"


def multipart_body(fields: dict[str, str], file_field: str, filename: str,
                   data: bytes) -> tuple[str, bytes]:
    boundary = "----to" + uuid.uuid4().hex
    out = bytearray()
    for name, value in fields.items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        out += str(value).encode() + b"\r\n"
    out += f"--{boundary}\r\n".encode()
    out += (f'Content-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\n').encode()
    out += b"Content-Type: application/octet-stream\r\n\r\n"
    out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return boundary, bytes(out)


def build_request(headers: dict[str, str], body: bytes) -> bytes:
    lines = [f"POST /api/process HTTP/1.1",
             "Host: 127.0.0.1", f"Content-Length: {len(body)}",
             "Connection: close"]
    for k, v in headers.items():
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def find_upload(api: Api, jid_hint: str | None = None,
                stage: str | None = None, timeout: float = 8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st, data = api.get_json("/api/uploads")
        if st == 200:
            for u in data.get("uploads", []):
                if stage is not None and u.get("stage") != stage:
                    continue
                if jid_hint is None or u.get("job_id", "").startswith(jid_hint):
                    return u, data.get("settings")
        time.sleep(0.15)
    return None, None


def wait_health(timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=2)
            c.request("GET", "/api/health")
            r = c.getresponse()
            r.read()
            c.close()
            if r.status == 200:
                return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError("server did not become healthy")


# ---------------------------------------------------------------- main
def main() -> int:
    if not FIX.is_dir():
        print(f"fixtures dir missing: {FIX}; run tests/make_fixtures.py first")
        return 2

    data_dir = Path(tempfile.mkdtemp(prefix="cropper-timeout-", dir="/tmp/corelab"))
    # Start with the idle limit DISABLED; individual cases turn it on.
    env = dict(os.environ, CORE_SHRINK_DATA=str(data_dir), PORT=str(PORT),
               HOST="127.0.0.1", CROPPER_UPLOAD_IDLE_TIMEOUT="off")
    # The runner itself is meant to be started with -I; the child keeps a
    # normal sys.path so the app package resolves from its working directory.
    server = subprocess.Popen(
        [sys.executable, "-m", "app.server"], cwd=str(REPO), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def _drain():
        try:
            for line in server.stdout:  # type: ignore[union-attr]
                sys.stdout.write("server| " + line)
        except Exception:
            pass
    threading.Thread(target=_drain, daemon=True).start()

    try:
        wait_health()
        api = Api(PORT)
        good = (FIX / "good.core").read_bytes()
        START = "0x100000000000"
        SEL = "0x500000"

        print("== settings endpoints: default disabled, runtime change ==")
        st, data = api.get_json("/api/upload-settings")
        check("GET settings 200", st == 200)
        check("idle limit starts disabled",
              data["settings"]["idle_timeout_enabled"] is False
              and data["settings"]["idle_timeout_seconds"] is None,
              json.dumps(data["settings"]))
        st, data = api.post_json("/api/upload-settings",
                                 {"idle_timeout_seconds": 2})
        check("POST settings accepts 2s",
              st == 200 and data["settings"]["idle_timeout_seconds"] == 2.0
              and data["settings"]["idle_timeout_enabled"] is True)
        st, data = api.post_json("/api/upload-settings",
                                 {"idle_timeout_seconds": 0})
        check("POST settings 0 disables",
              st == 200 and data["settings"]["idle_timeout_enabled"] is False)
        st, _ = api.post_json("/api/upload-settings",
                                 {"idle_timeout_seconds": -3})
        check("negative limit rejected 400", st == 400)
        st, _ = api.post_json("/api/upload-settings",
                                 {"idle_timeout_seconds": "abc"})
        check("non-numeric limit rejected 400", st == 400)
        st, data = api.post_json("/api/upload-settings",
                                 {"idle_timeout_seconds": None})
        check("null disables", st == 200
              and data["settings"]["idle_timeout_enabled"] is False)

        print("== multipart stall with open socket -> 408 timeout ==")
        api.post_json("/api/upload-settings", {"idle_timeout_seconds": 2})
        boundary, full_body = multipart_body(
            {"start": START, "size": SEL}, "core", "good.core", good)
        # Cut the body mid file-data so the server has spooled some bytes
        # but the closing boundary never arrives.
        cut = min(len(full_body) // 2, 2 << 20)
        req = build_request(
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            full_body)
        head_part, _, _ = req.partition(b"\r\n\r\n")
        header_block = head_part + b"\r\n\r\n"
        partial = full_body[:cut]

        sock = raw_connection()
        sock.sendall(header_block + partial[: 1 << 16])
        time.sleep(0.3)
        sock.sendall(partial[1 << 16:])
        # Find the in-flight job on the monitoring endpoint.
        u, settings = find_upload(api, stage="receiving")
        check("live upload visible while receiving", u is not None,
              "no receiving upload in /api/uploads")
        if u:
            check("received bytes counted by server",
                  u["received_bytes"] > 0 and u["received_bytes"] <= len(header_block) + cut,
                  json.dumps(u))
            check("idle seconds reported", u["idle_seconds"] >= 0)
            check("stage is receiving (waiting for data)", u["stage"] == "receiving")
            check("settings echoed with active limit",
                  settings and settings["idle_timeout_seconds"] == 2.0)
            jid = u["job_id"]
            spool = data_dir / "jobs" / jid / "upload.bin"
            check("spool file exists while stalled", spool.exists())
        else:
            jid = None

        st, body = recv_response(sock)
        sock.close()
        check("stalled multipart -> HTTP 408", st == 408, f"status={st}")
        payload = json.loads(body)
        check("408 error code UPLOAD_IDLE_TIMEOUT",
              payload.get("error") == "UPLOAD_IDLE_TIMEOUT", body[:200].decode("latin1"))
        check("408 carries job id", bool(payload.get("job_id")))
        timeout_jid = payload.get("job_id") or jid

        # Give the live registry a moment to move the job to terminal state.
        u2, _ = find_upload(api, jid_hint=timeout_jid, stage="timeout")
        check("registry marks job timeout", u2 is not None)
        time.sleep(0.2)
        check("spool released after timeout",
              not (data_dir / "jobs" / timeout_jid / "upload.bin").exists())
        check("no artifact for timed-out job",
              not (data_dir / "jobs" / timeout_jid / "cropped.core").exists())
        st, jdata = api.get_json(f"/api/jobs/{timeout_jid}")
        check("timeout job persisted in history",
              st == 200 and jdata["job"]["status"] == "timeout"
              and jdata["job"]["upload"]["reason"] == "idle_timeout",
              json.dumps(jdata)[:300])
        st, jlist = api.get_json("/api/jobs")
        check("timeout job listed in /api/jobs",
              any(j["job_id"] == timeout_jid and j["status"] == "timeout"
                  for j in jlist["jobs"]))
        st, _, _ = api.request("GET", f"/api/jobs/{timeout_jid}/download")
        check("timeout job download 404", st == 404)

        print("== raw octet-stream stall with open socket -> 408 ==")
        raw_cut = min(len(good) // 2, 1 << 20)
        raw_req = build_request(
            {"Content-Type": "application/octet-stream"},
            good)  # placeholder; rebuild with exact body below
        # Easier: handcraft header + partial raw body.
        raw_header = (
            "POST /api/process HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Content-Type: application/octet-stream\r\n"
            f"Content-Length: {len(good)}\r\nConnection: close\r\n\r\n"
        ).encode()
        sock = raw_connection()
        sock.sendall(raw_header + good[:raw_cut])
        u, _ = find_upload(api, stage="receiving")
        check("raw upload visible while receiving", u is not None
              and u["received_bytes"] == raw_cut,
              json.dumps(u))
        st, body = recv_response(sock)
        sock.close()
        check("stalled octet-stream -> HTTP 408", st == 408, f"status={st}")
        rp = json.loads(body)
        check("raw 408 code + received bytes",
              rp.get("error") == "UPLOAD_IDLE_TIMEOUT"
              and rp["detail"]["received_bytes"] == raw_cut,
              body[:200].decode("latin1"))
        check("raw timeout no artifact",
              not (data_dir / "jobs" / rp["job_id"] / "cropped.core").exists())
        time.sleep(0.2)
        check("raw timeout spool removed",
              not (data_dir / "jobs" / rp["job_id"] / "upload.bin").exists())

        print("== slow upload under the limit still completes ==")
        api.post_json("/api/upload-settings", {"idle_timeout_seconds": 2})
        boundary, fbody = multipart_body(
            {"start": START, "size": SEL}, "core", "slow.core", good)
        header = (
            "POST /api/process HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Content-Type: multipart/form-data; boundary={boundary}\r\n"
            f"Content-Length: {len(fbody)}\r\nConnection: close\r\n\r\n"
        ).encode()
        sock = raw_connection()
        sock.sendall(header)
        step = 256 * 1024
        for off in range(0, len(fbody), step):
            sock.sendall(fbody[off:off + step])
            # Gap well under the 2s limit: must never trip the timeout.
            time.sleep(0.25)
        st, body = recv_response(sock)
        sock.close()
        slow = json.loads(body)
        check("slow upload succeeds 200", st == 200 and slow.get("ok") is True,
              f"status={st} body={body[:200]!r}")
        check("slow upload produced artifact",
              (data_dir / "jobs" / slow["job_id"] / "cropped.core").is_file())
        check("slow upload spool cleaned",
              not (data_dir / "jobs" / slow["job_id"] / "upload.bin").exists())

        print("== runtime change applies to an in-flight upload ==")
        # Long limit first; a stalled upload waits. Then shorten it: the
        # already-blocked read must pick up the new limit within ~1s.
        api.post_json("/api/upload-settings", {"idle_timeout_seconds": 30})
        boundary, fbody = multipart_body(
            {"start": START, "size": SEL}, "core", "change.core", good)
        header = (
            "POST /api/process HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Content-Type: multipart/form-data; boundary={boundary}\r\n"
            f"Content-Length: {len(fbody)}\r\nConnection: close\r\n\r\n"
        ).encode()
        sock = raw_connection()
        sock.sendall(header + fbody[: 512 * 1024])
        u, _ = find_upload(api, stage="receiving")
        check("in-flight upload under long limit", u is not None)
        # Shorten while it is stalled.
        st, data = api.post_json("/api/upload-settings",
                                 {"idle_timeout_seconds": 1})
        check("limit shortened at runtime",
              st == 200 and data["settings"]["idle_timeout_seconds"] == 1.0)
        t0 = time.monotonic()
        st, body = recv_response(sock)
        elapsed = time.monotonic() - t0
        sock.close()
        check("in-flight upload times out under new limit",
              st == 408 and json.loads(body).get("error") == "UPLOAD_IDLE_TIMEOUT",
              f"status={st}")
        check("new limit took effect promptly (< 4s)", elapsed < 4.0,
              f"elapsed={elapsed:.1f}s")

        print("== disabling limit: not-yet-timed-out upload resumes ==")
        api.post_json("/api/upload-settings", {"idle_timeout_seconds": 1})
        boundary, fbody = multipart_body(
            {"start": START, "size": SEL}, "core", "resume.core", good)
        header = (
            "POST /api/process HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Content-Type: multipart/form-data; boundary={boundary}\r\n"
            f"Content-Length: {len(fbody)}\r\nConnection: close\r\n\r\n"
        ).encode()
        sock = raw_connection()
        sock.sendall(header + fbody[: 256 * 1024])
        u, _ = find_upload(api, stage="receiving")
        check("upload waiting under 1s limit", u is not None)
        # Disable before the 1s limit trips.
        api.post_json("/api/upload-settings", {"idle_timeout_seconds": None})
        time.sleep(2.5)  # longer than the old limit; must stay alive
        u2, _ = find_upload(api, stage="receiving")
        check("upload still waiting after limit disabled", u2 is not None,
              "receiving upload disappeared after disable")
        # Resume sending; the same request now completes.
        sock.sendall(fbody[256 * 1024:])
        st, body = recv_response(sock)
        sock.close()
        resumed = json.loads(body)
        check("resumed upload succeeds after disable",
              st == 200 and resumed.get("ok") is True,
              f"status={st} body={body[:200]!r}")

        print("== processing stage visible after full body received ==")
        # A small limit must not affect the processing phase: the watcher is
        # detached once the complete body is in.
        api.post_json("/api/upload-settings", {"idle_timeout_seconds": 1})
        boundary, fbody = multipart_body(
            {"start": START, "size": SEL}, "core", "stage.core", good)
        st, hdr, body = api.request(
            "POST", "/api/process", fbody,
            {"Content-Type": f"multipart/form-data; boundary={boundary}",
             "Content-Length": str(len(fbody))})
        processed = json.loads(body)
        check("1s limit does not break normal upload",
              st == 200 and processed.get("ok") is True, body[:200].decode("latin1"))
        u, _ = find_upload(api, jid_hint=processed["job_id"], stage="ok")
        check("job reached ok terminal stage in registry", u is not None
              and u["received_bytes"] == len(fbody), json.dumps(u))

        print("== existing API compatibility: raw octet-stream happy path ==")
        st, _, body = api.request(
            "POST",
            f"/api/process?start={START}&size={SEL}&name=compat.core",
            good, {"Content-Type": "application/octet-stream",
                   "Content-Length": str(len(good))})
        compat = json.loads(body)
        check("raw octet-stream still 200 ok",
              st == 200 and compat.get("ok") is True
              and compat["artifact"]["filename"] == "compat.cropped.core",
              body[:200].decode("latin1"))
        st, hdr, d1 = api.request(
            "GET", f"/api/jobs/{compat['job_id']}/download")
        check("artifact repeat download still works",
              st == 200 and len(d1) == compat["artifact"]["size_bytes"])

        print("== storage unaffected: only artifacts count ==")
        st, sdata = api.get_json("/api/storage")
        artifacts = list((data_dir / "jobs").glob("*/cropped.core"))
        check("storage count matches artifacts on disk",
              st == 200 and sdata["storage"]["artifact_count"] == len(artifacts),
              json.dumps(sdata["storage"]))
        leftover_spools = list((data_dir / "jobs").glob("*/upload.bin"))
        check("no spool files left behind", leftover_spools == [],
              str(leftover_spools))

    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()

    print(f"\n==== TIMEOUT E2E RESULT: {PASS} passed, {FAIL} failed ====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
