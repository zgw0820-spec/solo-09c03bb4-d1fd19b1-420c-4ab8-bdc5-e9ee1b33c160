"""Command-line wrapper around the same engine used by the web service.

Example::

    python3 -m app.cli frame.core --start 0x7f0000000000 --size 8388608 \
        --out frame.cropped.core

Prints a JSON report (classification + artifact) to stdout.  Rejection
reasons are printed as JSON to stderr with exit code 2.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import core, pipeline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m app.cli",
        description="裁出 Linux x86-64 ELF core 选区内原本可读的内存",
    )
    parser.add_argument("core", help="输入的 ELF core 文件路径")
    parser.add_argument("--start", required=True, help="缓冲区起始地址（十进制或 0x 十六进制）")
    parser.add_argument("--size", required=True, help="选区字节数")
    parser.add_argument("--out", default=None, help="成品输出路径（默认 <源名>.cropped.core）")
    args = parser.parse_args(argv)

    src = Path(args.core)
    if not src.is_file():
        print(json.dumps({"ok": False, "error": "FILE_NOT_FOUND",
                          "message": f"找不到 core 文件：{src}"}, ensure_ascii=False),
              file=sys.stderr)
        return 2

    out = Path(args.out) if args.out else src.with_name(pipeline.safe_output_name(src.name))
    try:
        start, size, end = core.parse_selection(args.start, args.size)
        info = core.inspect_core(src)
        analysis = core.analyze_selection(info, start, size)
        if analysis.readable_bytes == 0:
            raise core.CoreError(
                "NO_READABLE_BYTES",
                "选区内没有任何完整可读的字节，拒绝出片。",
                detail={"summary": analysis.counts(), "ranges": analysis.ranges_json()},
            )
        artifact = core.build_cropped_core(info, analysis, out)
    except core.CoreError as exc:
        print(json.dumps({"ok": False, "error": exc.code, "message": exc.message,
                          "detail": exc.detail}, ensure_ascii=False, indent=2),
              file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": "INTERNAL_ERROR",
                          "message": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    report = {
        "ok": True,
        "input": str(src),
        "output": str(out),
        "request": {"start": start, "start_hex": hex(start),
                    "size": size, "end": end, "end_hex": hex(end)},
        "source": {"size_bytes": info.file_size, "phnum": info.e_phnum,
                   "prstatus_count": info.prstatus_count},
        "summary": analysis.counts(),
        "ranges": analysis.ranges_json(),
        "artifact": artifact,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
