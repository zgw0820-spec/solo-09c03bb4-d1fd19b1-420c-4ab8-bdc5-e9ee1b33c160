#!/usr/bin/env python3
"""Measure peak RSS while processing a core through the full pipeline.

Usage: python3 tests/memory_probe.py <core> <start_hex> <size_hex> [data_dir]

Prints a JSON line with peak RSS (KiB, Linux ru_maxrss) and artifact size.
Run separately on cores that share a program-header count but differ in
dumped data volume; peak extra memory should stay roughly flat.
"""

from __future__ import annotations

import json
import resource
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from app.store import JobStore  # noqa: E402
from app import pipeline  # noqa: E402


def main() -> int:
    core = Path(sys.argv[1])
    start = sys.argv[2]
    size = sys.argv[3]
    data_dir = Path(sys.argv[4]) if len(sys.argv) > 4 else Path(tempfile.mkdtemp(prefix="memprobe-", dir="/tmp/corelab"))
    store = JobStore(data_dir)
    jid = store.new_job_id()
    upload = store.upload_path(jid)
    upload.parent.mkdir(parents=True, exist_ok=True)
    # The pipeline normally reads the spooled upload; point it at the fixture
    # by copying via hardlink when possible (no data duplication), else copy.
    try:
        os_link = __import__("os").link
        os_link(core, upload)
    except OSError:
        import shutil
        shutil.copyfile(core, upload)

    t0 = time.monotonic()
    result = pipeline.process_upload(store, jid, upload, core.name, start, size)
    elapsed = time.monotonic() - t0
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(json.dumps({
        "core": str(core),
        "core_bytes": core.stat().st_size,
        "phnum": result["source"]["phnum"],
        "pt_load_count": result["source"]["pt_load_count"],
        "readable_bytes": result["summary"]["readable_bytes"],
        "artifact_bytes": result["artifact"]["size_bytes"],
        "elapsed_s": round(elapsed, 3),
        "peak_rss_kib": rss_kb,
        "peak_rss_mib": round(rss_kb / 1024, 1),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
