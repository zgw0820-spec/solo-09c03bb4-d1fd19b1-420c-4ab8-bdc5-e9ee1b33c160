"""End-to-end processing used by the HTTP server and the CLI."""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import core
from .store import JobStore


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def safe_output_name(source_name: str) -> str:
    """Derive a download filename like ``frame.cropped.core``."""
    name = Path(source_name or "upload.core").name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-") or "upload.core"
    stem = re.sub(r"(?i)\.core$", "", name)
    stem = stem or "core"
    return f"{stem}.cropped.core"


def process_upload(
    store: JobStore,
    job_id: str,
    upload_path: str | Path,
    source_name: str,
    start_raw: object,
    size_raw: object,
) -> dict[str, Any]:
    """Run validation, classification and cropping; persist meta and artifact.

    On any :class:`core.CoreError` no artifact is produced and the error is
    propagated to the caller (the HTTP layer records a rejected meta).
    """
    started = time.monotonic()
    start, size, end = core.parse_selection(start_raw, size_raw)

    info = core.inspect_core(upload_path)
    analysis = core.analyze_selection(info, start, size)

    if analysis.readable_bytes == 0:
        # Nothing readable inside the selection: we cannot produce a useful
        # cropped core.  This is a rejection with an explicit reason.
        raise core.CoreError(
            "NO_READABLE_BYTES",
            f"选区 [{start:#x}, {end:#x})（{size} 字节）内没有任何在 core 中完整"
            "可读的已转储字节：全部落在“未转储”“断尾缺失”或“无映射”范围，"
            "没有可裁出的内容，因此拒绝出片。请调整起始地址或字节数后重新上传。",
            status=422,
            detail={
                "request": {"start": start, "size": size, "end": end},
                "summary": analysis.counts(),
                "ranges": analysis.ranges_json(),
            },
        )

    artifact_path = store.artifact_path(job_id)
    artifact_info = core.build_cropped_core(info, analysis, artifact_path)
    output_name = safe_output_name(source_name)
    elapsed_ms = int((time.monotonic() - started) * 1000)

    result: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "job_id": job_id,
        "created_at": _now_iso(),
        "elapsed_ms": elapsed_ms,
        "download_url": f"/api/jobs/{job_id}/download",
        "job_url": f"/api/jobs/{job_id}",
        "request": {
            "source_name": source_name,
            "start": start,
            "start_hex": hex(start),
            "size": size,
            "size_hex": hex(size),
            "end": end,
            "end_hex": hex(end),
        },
        "source": {
            "name": source_name,
            "size_bytes": info.file_size,
            "e_type": info.e_type,
            "e_machine": info.e_machine,
            "phnum": info.e_phnum,
            "pt_load_count": len(info.load_phdrs),
            "pt_note_segment_count": len(info.note_segments),
            "prstatus_count": info.prstatus_count,
        },
        "summary": analysis.counts(),
        "ranges": analysis.ranges_json(),
        "artifact": {
            "filename": output_name,
            "path": str(artifact_path),
            "download_url": f"/api/jobs/{job_id}/download",
            "size_bytes": artifact_info["size_bytes"],
            "disk_bytes": artifact_info["disk_bytes"],
            "pt_load_count": artifact_info["pt_load_count"],
            "note_segment_count": artifact_info["note_segment_count"],
        },
    }
    result["storage"] = store.storage_stats()

    meta = dict(result)
    meta["status"] = "ok"
    store.save_meta(job_id, meta)
    store.cleanup_upload(job_id)
    return result


def record_rejection(
    store: JobStore,
    job_id: str,
    error: core.CoreError,
    source_name: str = "",
    start_raw: object = None,
    size_raw: object = None,
) -> None:
    """Persist a rejected-job record so history and operators can see why."""
    meta: dict[str, Any] = {
        "ok": False,
        "status": "rejected",
        "job_id": job_id,
        "created_at": _now_iso(),
        "source_name": source_name,
        "error": {
            "code": error.code,
            "message": error.message,
            "status": error.status,
            "detail": error.detail,
        },
        "request": None,
    }
    try:
        if start_raw is not None or size_raw is not None:
            try:
                start, size, end = core.parse_selection(start_raw, size_raw)
                meta["request"] = {
                    "start": start, "start_hex": hex(start),
                    "size": size, "size_hex": hex(size),
                    "end": end, "end_hex": hex(end),
                }
            except core.CoreError:
                meta["request"] = {
                    "start_raw": str(start_raw),
                    "size_raw": str(size_raw),
                }
        store.save_meta(job_id, meta)
    except Exception:
        pass
    store.cleanup_upload(job_id)
