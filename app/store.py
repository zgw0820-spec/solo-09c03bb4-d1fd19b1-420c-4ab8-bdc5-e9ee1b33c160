"""Persistent per-job storage for uploaded cores and cropped artifacts.

Layout under ``CORE_SHRINK_DATA`` (default ``./data``)::

    jobs/<job_id>/upload.bin        # spooled upload, deleted after processing
    jobs/<job_id>/cropped.core      # the repeatably downloadable artifact
    jobs/<job_id>/meta.json         # request, classification and result

Only artifact files contribute to the "disk added by products" accounting.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any


class JobStore:
    def __init__(self, data_dir: str | os.PathLike[str]):
        self.root = Path(data_dir)
        self.jobs_dir = self.root / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    # -- paths -------------------------------------------------------------
    def new_job_id(self) -> str:
        return uuid.uuid4().hex

    def job_dir(self, job_id: str) -> Path:
        if not job_id or not all(c in "0123456789abcdef" for c in job_id):
            raise ValueError(f"invalid job id: {job_id!r}")
        d = self.jobs_dir / job_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def upload_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "upload.bin"

    def artifact_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "cropped.core"

    def meta_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "meta.json"

    # -- metadata ----------------------------------------------------------
    def save_meta(self, job_id: str, meta: dict[str, Any]) -> None:
        tmp = self.meta_path(job_id).with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.meta_path(job_id))

    def load_meta(self, job_id: str) -> dict[str, Any] | None:
        p = self.meta_path(job_id)
        if not p.is_file():
            return None
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    def list_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for mp in self.jobs_dir.glob("*/meta.json"):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            meta["_mtime"] = mp.stat().st_mtime
            items.append(meta)
        items.sort(key=lambda m: m.get("_mtime", 0), reverse=True)
        for m in items:
            m.pop("_mtime", None)
        return items[:limit]

    # -- storage accounting ------------------------------------------------
    def storage_stats(self) -> dict[str, Any]:
        total_bytes = 0
        total_disk = 0
        count = 0
        for ap in self.jobs_dir.glob("*/cropped.core"):
            try:
                st = ap.stat()
            except OSError:
                continue
            total_bytes += st.st_size
            total_disk += st.st_blocks * 512
            count += 1
        try:
            usage = shutil.disk_usage(self.root)
            free_bytes = usage.free
            disk_total = usage.total
        except OSError:
            free_bytes = None
            disk_total = None
        return {
            "artifact_count": count,
            "total_bytes": total_bytes,
            "total_disk_bytes": total_disk,
            "data_dir": str(self.root),
            "filesystem_total_bytes": disk_total,
            "filesystem_free_bytes": free_bytes,
            "generated_at": time.time(),
        }

    def cleanup_upload(self, job_id: str) -> None:
        try:
            os.remove(self.upload_path(job_id))
        except OSError:
            pass
