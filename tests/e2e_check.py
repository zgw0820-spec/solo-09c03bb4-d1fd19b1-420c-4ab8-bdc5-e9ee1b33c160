#!/usr/bin/env python3
"""End-to-end verification for the Core Framebuffer Cropper.

Starts ``python3 -m app.server`` on an ephemeral port with a temp data
directory, drives the HTTP API exactly like the web UI / a curl grader,
downloads the artifact twice, and cross-checks it with real GDB
(registers byte-identical to the original; selected bytes identical;
non-readable gaps unreadable).

Usage:  python3 tests/e2e_check.py [fixtures_dir]
Exit code 0 only if every check passes.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIX = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/corelab/fixtures")
GDB = os.environ.get("GDB") or shutil.which("gdb") or "/tmp/tooling/bin/gdb"

sys.path.insert(0, str(REPO / "tests"))
try:
    import make_fixtures as mf  # noqa: E402
except Exception:  # pragma: no cover
    mf = None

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


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- HTTP client
def multipart_bytes(fields: dict[str, str], file_field: str,
                    filename: str, data: bytes) -> tuple[str, bytes]:
    boundary = "----e2e" + uuid.uuid4().hex
    b = boundary.encode()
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


class Client:
    def __init__(self, port: int):
        self.port = port
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)

    def request(self, method: str, path: str, body: bytes | None = None,
                headers: dict | None = None, raw_conn: bool = False):
        if raw_conn:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        else:
            conn = self.conn
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        if raw_conn:
            conn.close()
        return resp.status, dict(resp.getheaders()), data

    def post_multipart(self, path: str, fixture: Path, start: str, size: str,
                       file_field: str = "core", extra_fields: dict | None = None):
        data = fixture.read_bytes()
        fields = {"start": start, "size": size}
        if extra_fields:
            fields.update(extra_fields)
        boundary, body = multipart_bytes(fields, file_field, fixture.name, data)
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
                   "Content-Length": str(len(body))}
        return self.request("POST", path, body, headers)

    def post_raw(self, path: str, fixture: Path, query: str):
        data = fixture.read_bytes()
        headers = {"Content-Type": "application/octet-stream",
                   "Content-Length": str(len(data))}
        return self.request("POST", f"{path}?{query}", data, headers)


# ---------------------------------------------------------------- GDB helpers
def gdb_run(core: Path, args: list[str], timeout: int = 180) -> tuple[int, str]:
    cmd = [GDB, "-q", "-nx", "-batch", "-core", str(core)] + args
    env = dict(os.environ)
    env.setdefault("LD_LIBRARY_PATH", "/tmp/tooling/gdbroot/usr/lib/x86_64-linux-gnu")
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def gdb_dump(core: Path, addr: int, length: int, dest: Path) -> bool:
    if dest.exists():
        dest.unlink()
    rc, log = gdb_run(core, ["-ex",
        f"dump binary memory {dest} 0x{addr:x} 0x{addr + length:x}"])
    return dest.exists() and dest.stat().st_size == length


# ---------------------------------------------------------------- main
def wait_health(port: int, timeout: int = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            c.request("GET", "/api/health")
            r = c.getresponse()
            r.read()
            c.close()
            if r.status == 200:
                return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError("server did not become healthy")


def main() -> int:
    if not FIX.is_dir():
        print(f"fixtures dir missing: {FIX}; run tests/make_fixtures.py first")
        return 2

    data_dir = Path(tempfile.mkdtemp(prefix="cropper-e2e-", dir="/tmp/corelab"))
    port = int(os.environ.get("E2E_PORT", "18080"))
    env = dict(os.environ, CORE_SHRINK_DATA=str(data_dir), PORT=str(port),
               HOST="127.0.0.1")
    server = subprocess.Popen(
        [sys.executable, "-m", "app.server"], cwd=str(REPO), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    log_path = data_dir / "server.log"
    log_f = open(log_path, "w")
    # Redirect server output to the log without blocking.
    import threading
    def _pipe():
        try:
            for line in server.stdout:
                log_f.write(line); log_f.flush()
        except Exception:
            pass
    threading.Thread(target=_pipe, daemon=True).start()

    try:
        wait_health(port)
        cli = Client(port)
        BASE = mf.BASE if mf else 0x100000000000
        SEL = "0x500000"
        START = hex(BASE)

        print("== static / health ==")
        st, hdr, body = cli.request("GET", "/")
        check("GET / returns 200 HTML", st == 200 and b"Core" in body and "text/html" in hdr.get("Content-Type", ""), f"status={st}")
        st, _, body = cli.request("GET", "/static/app.js")
        check("GET /static/app.js 200", st == 200 and b"renderResult" in body, f"status={st}")
        st, _, body = cli.request("GET", "/static/styles.css")
        check("GET /static/styles.css 200", st == 200 and b"range-block" in body, f"status={st}")
        st, _, body = cli.request("GET", "/api/health")
        health = json.loads(body)
        check("/api/health ok", st == 200 and health.get("ok") is True)

        print("== happy path: good.core multipart (field 'core') ==")
        st, hdr, body = cli.post_multipart("/api/process", FIX / "good.core", START, SEL)
        check("POST /api/process status 200", st == 200, f"status={st} body={body[:300]!r}")
        data = json.loads(body)
        check("response ok=true", data.get("ok") is True)
        jid = data.get("job_id", "")
        check("job id present (32 hex)", bool(__import__("re").fullmatch(r"[0-9a-f]{32}", jid)), jid)

        s = data["summary"]
        expect_summary = {"selection_bytes": 0x500000, "readable_bytes": 0x280000,
                          "not_dumped_bytes": 0x80000, "truncated_bytes": 0,
                          "unmapped_bytes": 0x200000, "readable_runs": 2}
        check("summary counts exact", all(s.get(k) == v for k, v in expect_summary.items()),
              f"got {s} expected {expect_summary}")
        rr = data["ranges"]
        check("readable ranges",
              [(r["start_hex"], r["end_hex"]) for r in rr["readable"]] ==
              [("0x100000000000", "0x100000180000"), ("0x100000300000", "0x100000400000")],
              json.dumps(rr["readable"]))
        check("not_dumped range",
              [(r["start_hex"], r["end_hex"], r["length"]) for r in rr["not_dumped"]] ==
              [("0x100000180000", "0x100000200000", 0x80000)])
        check("truncated empty", rr["truncated"] == [])
        check("unmapped ranges",
              [(r["start_hex"], r["end_hex"]) for r in rr["unmapped"]] ==
              [("0x100000200000", "0x100000300000"), ("0x100000400000", "0x100000500000")])
        art = data["artifact"]
        check("artifact descriptor", art["pt_load_count"] == 2 and art["note_segment_count"] == 1
              and art["size_bytes"] > 0 and art["disk_bytes"] >= art["size_bytes"],
              json.dumps(art))
        artifact_path = data_dir / "jobs" / jid / "cropped.core"
        check("artifact file exists in data dir", artifact_path.is_file())
        stt = artifact_path.stat()
        check("disk_bytes matches st_blocks*512", art["disk_bytes"] == stt.st_blocks * 512
              and art["size_bytes"] == stt.st_size)
        check("storage totals include artifact",
              data["storage"]["total_bytes"] == stt.st_size
              and data["storage"]["artifact_count"] == 1,
              json.dumps(data["storage"]))

        print("== repeat download (same keep-alive connection) ==")
        url = f"/api/jobs/{jid}/download"
        st, hdr1, d1 = cli.request("GET", url)
        check("download #1 200", st == 200, f"status={st}")
        check("download content-type octet-stream",
              hdr1.get("Content-Type") == "application/octet-stream")
        cd = hdr1.get("Content-Disposition", "")
        check("Content-Disposition attachment with filename",
              "attachment" in cd and "good.cropped.core" in cd, cd)
        check("download length matches artifact", int(hdr1.get("Content-Length", -1)) == stt.st_size)
        st, _, d2 = cli.request("GET", url)
        check("download #2 200", st == 200)
        check("repeat downloads byte-identical", hashlib.sha256(d1).hexdigest() == hashlib.sha256(d2).hexdigest())
        check("download bytes equal server artifact", sha256(artifact_path) == hashlib.sha256(d1).hexdigest())
        crop_dl = Path("/tmp/corelab/e2e-crop.core")
        crop_dl.write_bytes(d1)

        print("== job meta + storage API ==")
        st, _, body = cli.request("GET", f"/api/jobs/{jid}")
        check("GET /api/jobs/<id>", st == 200 and json.loads(body)["job"]["job_id"] == jid)
        st, _, body = cli.request("GET", "/api/storage")
        stor = json.loads(body)["storage"]
        check("GET /api/storage", st == 200 and stor["artifact_count"] == 1 and stor["total_bytes"] == stt.st_size)
        st, _, body = cli.request("GET", "/api/jobs")
        jobs = json.loads(body)["jobs"]
        check("GET /api/jobs lists job", any(j["job_id"] == jid and j["status"] == "ok" for j in jobs))
        st, _, _ = cli.request("GET", "/api/jobs/deadbeef/download")
        check("unknown job download 404", st == 404)

        print("== GDB fidelity on downloaded artifact ==")
        if Path(GDB).exists() or shutil.which("gdb"):
            rc, reg_orig = gdb_run(FIX / "good.core", ["-ex", "thread apply all info registers"])
            rc2, reg_crop = gdb_run(crop_dl, ["-ex", "thread apply all info registers"])
            check("GDB opens original", rc == 0 and "LWP 1001" in reg_orig, reg_orig[-300:])
            check("GDB opens crop", rc2 == 0 and "LWP 1001" in reg_crop and "LWP 1002" in reg_crop, reg_crop[-300:])
            check("register dumps identical", reg_orig == reg_crop)
            probes = [
                ("L1-start", BASE + 0x10, 1, 0x10, 64, True),
                ("L1-end", BASE + 0xFFFE0, 1, 0xFFFE0, 32, True),
                ("L2-start", BASE + 0x100000, 2, 0, 64, True),
                ("L2-end", BASE + 0x17FFE0, 2, 0x7FFE0, 32, True),
                ("L3-start", BASE + 0x300000, 3, 0, 64, True),
                ("L3-end", BASE + 0x3FFFE0, 3, 0xFFFE0, 32, True),
            ]
            pd = Path("/tmp/corelab/e2e-probes"); pd.mkdir(exist_ok=True)
            for label, addr, sid, off, n, should in probes:
                dest = pd / f"{label}.bin"
                ok = gdb_dump(crop_dl, addr, n, dest)
                if ok and mf:
                    check(f"GDB bytes {label}", dest.read_bytes() == mf.pattern_block(sid, off, n))
                else:
                    check(f"GDB bytes {label}", False, f"dump ok={ok}")
            for label, addr in [("notdumped", BASE + 0x190000), ("gap", BASE + 0x200000),
                                ("tail", BASE + 0x450000)]:
                dest = pd / f"gap-{label}.bin"
                ok = gdb_dump(crop_dl, addr, 64, dest)
                check(f"crop denies {label}", not ok)
            # Truncated fixture crop via API as well (see below); its GDB regs too.
        else:
            print("  [skip] GDB not available")

        print("== rejection cases over HTTP (each must explain + no artifact) ==")
        rejection_cases = [
            ("not_elf.bin", "NOT_ELF"),
            ("header_short.core", "HEADER_TRUNCATED"),
            ("truncated_phdrs.core", "PHDR_TABLE_TRUNCATED"),
            ("truncated_notes.core", "THREAD_STATE_INCOMPLETE"),
            ("patch_type.core", "NOT_CORE"),
            ("patch_arch.core", "UNSUPPORTED_ARCH"),
            ("elf32.core", "UNSUPPORTED_CLASS"),
            ("no_prstatus.core", "THREAD_STATE_INCOMPLETE"),
            ("bad_prstatus_desc.core", "THREAD_STATE_INCOMPLETE"),
        ]
        for fname, code in rejection_cases:
            st, _, body = cli.post_multipart("/api/process", FIX / fname, START, SEL)
            try:
                j = json.loads(body)
            except Exception:
                j = {}
            ok_status = st in (400, 422)
            ok_code = j.get("error") == code and bool(j.get("message"))
            rjid = j.get("job_id", "")
            no_artifact = True
            if rjid and __import__("re").fullmatch(r"[0-9a-f]{32}", rjid):
                no_artifact = not (data_dir / "jobs" / rjid / "cropped.core").exists()
                meta = data_dir / "jobs" / rjid / "meta.json"
                no_artifact = no_artifact and meta.is_file()
            check(f"reject {fname} -> {code}", ok_status and ok_code and no_artifact,
                  f"status={st} code={j.get('error')} msg={j.get('message','')[:80]}")

        print("== next file after rejections still works ==")
        st, _, body = cli.post_multipart("/api/process", FIX / "good.core", START, SEL,
                                         file_field="file")
        j = json.loads(body)
        check("good upload under field name 'file' succeeds", st == 200 and j.get("ok") is True,
              body[:200])
        jid2 = j.get("job_id")
        st, _, d3 = cli.request("GET", f"/api/jobs/{jid2}/download")
        check("second good artifact downloadable", st == 200 and len(d3) == j["artifact"]["size_bytes"])

        print("== field order: text fields AFTER file (curl -F style) ==")
        # Build multipart with file first, fields after, using a raw socket-ish
        # request through the same client helper with custom body.
        fdata = (FIX / "good.core").read_bytes()
        boundary, body = multipart_bytes({"start": START, "size": SEL}, "core", "good.core", fdata)
        # Re-encode with file first by hand:
        b = boundary.encode()
        body = (
            f"--{boundary}\r\n".encode() +
            b'Content-Disposition: form-data; name="core"; filename="good.core"\r\n' +
            b"Content-Type: application/octet-stream\r\n\r\n" + fdata + b"\r\n" +
            f"--{boundary}\r\n".encode() +
            b'Content-Disposition: form-data; name="start"\r\n\r\n' + START.encode() + b"\r\n" +
            f"--{boundary}\r\n".encode() +
            b'Content-Disposition: form-data; name="size"\r\n\r\n' + SEL.encode() + b"\r\n" +
            f"--{boundary}--\r\n".encode()
        )
        st, _, body2 = cli.request("POST", "/api/process", body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}",
             "Content-Length": str(len(body))})
        j = json.loads(body2)
        check("file-first multipart parsed", st == 200 and j.get("ok") is True, body2[:200])

        print("== raw octet-stream upload + query params ==")
        st, _, body = cli.post_raw("/api/process", FIX / "good.core",
                                   f"start={START}&size={SEL}&name=rawframe.core")
        j = json.loads(body)
        check("raw upload succeeds", st == 200 and j.get("ok") is True
              and j["request"]["start_hex"] == START, body[:200])
        check("raw upload output filename derived",
              j["artifact"]["filename"] == "rawframe.cropped.core", j["artifact"]["filename"])

        print("== truncated tail over HTTP ==")
        st, _, body = cli.post_multipart("/api/process", FIX / "truncated_tail.core", START, SEL)
        j = json.loads(body)
        check("truncated tail still crops readable prefix",
              st == 200 and j.get("ok") is True and j["summary"]["truncated_bytes"] == 0xC0000
              and j["summary"]["readable_bytes"] == 0x1C0000,
              f"status={st} body={body[:300]!r}")
        tjid = j.get("job_id")
        st, _, td = cli.request("GET", f"/api/jobs/{tjid}/download")
        tcrop = Path("/tmp/corelab/e2e-trunc.crop.core")
        tcrop.write_bytes(td)
        if Path(GDB).exists():
            ok = gdb_dump(tcrop, BASE + 0x33FFE0, 32, Path("/tmp/corelab/e2e-probes/tr-ok.bin"))
            good = ok and Path("/tmp/corelab/e2e-probes/tr-ok.bin").read_bytes() == mf.pattern_block(3, 0x3FFE0, 32)
            check("trunc crop GDB prefix bytes", good)
            ok = gdb_dump(tcrop, BASE + 0x380000, 32, Path("/tmp/corelab/e2e-probes/tr-miss.bin"))
            check("trunc crop GDB missing tail denied", not ok)

        print("== bad params ==")
        st, _, body = cli.post_multipart("/api/process", FIX / "good.core", "not-an-address", SEL)
        check("bad start -> 400", st == 400 and json.loads(body).get("error") == "BAD_PARAMS")
        st, _, body = cli.post_multipart("/api/process", FIX / "good.core", START, "0")
        check("zero size -> 400", st == 400 and json.loads(body).get("error") == "BAD_PARAMS")
        st, _, body = cli.request("POST", "/api/process", b"",
                                 {"Content-Type": "multipart/form-data; boundary=x",
                                  "Content-Length": "0"})
        check("empty multipart -> 4xx", st in (400, 422))

        print("== storage after all jobs ==")
        st, _, body = cli.request("GET", "/api/storage")
        stor = json.loads(body)["storage"]
        check("storage count equals successful artifacts",
              stor["artifact_count"] == len(list((data_dir / "jobs").glob("*/cropped.core"))),
              json.dumps(stor))
        check("storage bytes sum matches files",
              stor["total_bytes"] == sum(p.stat().st_size for p in (data_dir / "jobs").glob("*/cropped.core")))

    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        log_f.close()

    print(f"\n==== E2E RESULT: {PASS} passed, {FAIL} failed ====")
    if FAIL:
        print(f"server log tail:\n{log_path.read_text()[-3000:]}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
