#!/usr/bin/env python3
"""Generate realistic Linux x86-64 ELF core fixtures for verification.

This is a test tool (not part of the runtime service).  It writes a family
of cores into the directory given as the first argument:

  good.core                 complete core: 1 PT_NOTE (PRPSINFO + 2 PRSTATUS
                            + AUXV + FILE) and 3 PT_LOAD segments covering
                            readable / not-dumped regions
  truncated_tail.core       byte prefix of good.core cut inside PT_LOAD #3
  truncated_notes.core      byte prefix cut inside the PT_NOTE payload
  truncated_phdrs.core      byte prefix cut inside the program-header table
  header_short.core         only the first 24 bytes
  not_elf.bin               non-ELF garbage
  patch_type.core           valid ELF64 header but e_type=ET_REL
  patch_arch.core           ET_CORE with e_machine=EM_AARCH64
  elf32.core                ELFCLASS32 header
  no_prstatus.core          notes without NT_PRSTATUS
  bad_prstatus_desc.core    NT_PRSTATUS descriptor far too short
  mem_<mb>.core             large cores with a fixed segment count for the
                            bounded-memory check (only with --big)

Run:  python3 tests/make_fixtures.py /tmp/corelab/fixtures [--big]
"""

from __future__ import annotations

import argparse
import os
import struct
import sys
from pathlib import Path

# ---------------------------------------------------------------- constants
MAGIC = b"\x7fELF"
EHDR_FMT = "<16sHHIQQQIHHHHHH"
EHDR_SIZE = struct.calcsize(EHDR_FMT)
PHDR_FMT = "<IIQQQQQQ"
PHDR_SIZE = struct.calcsize(PHDR_FMT)
NHDR_FMT = "<III"
NHDR_SIZE = struct.calcsize(NHDR_FMT)

PT_LOAD = 1
PT_NOTE = 4
NT_PRSTATUS = 1
NT_PRPSINFO = 3
NT_AUXV = 6
NT_FILE = 0x46694C45

# user_regs_struct order for x86-64 (27 gregs)
GREG_ORDER = [
    "r15", "r14", "r13", "r12", "rbp", "rbx", "r11", "r10", "r9", "r8",
    "rax", "rcx", "rdx", "rsi", "rdi", "orig_rax", "rip", "cs", "eflags",
    "rsp", "ss", "fs_base", "gs_base", "ds", "es", "fs", "gs",
]

BASE = 0x100000000000
SEL_START = BASE
SEL_SIZE = 0x500000  # 5 MiB selection used by the e2e checks

# Segment layout inside the selection (see module docstring / README).
SEG1_VADDR = BASE + 0x000000
SEG1_SIZE = 0x100000          # 1 MiB fully dumped
SEG2_VADDR = BASE + 0x100000
SEG2_MEMSZ = 0x100000         # 1 MiB mapped
SEG2_FILESZ = 0x80000         # only 512 KiB dumped -> not-dumped tail
SEG3_VADDR = BASE + 0x300000
SEG3_SIZE = 0x100000          # 1 MiB, fully present in good.core

PATTERN_SEEDS = {1: 0x11, 2: 0x22, 3: 0x33}


def pattern_byte(seg_id: int, offset: int) -> int:
    """Deterministic content byte for a fixture segment at memory offset."""
    return (offset * 31 + PATTERN_SEEDS[seg_id]) & 0xFF


def pattern_block(seg_id: int, offset: int, length: int) -> bytes:
    """Deterministic segment bytes.

    ``((offset + i) * 31 + seed) & 0xff`` has a 256-byte period, so the
    whole block is produced by repeating one cycle (fast even for GiB).
    """
    seed = PATTERN_SEEDS[seg_id]
    base = bytes(((i * 31 + seed) & 0xFF) for i in range(256))
    phase = offset & 0xFF
    unit = base if phase == 0 else base[phase:] + base[:phase]
    repeats, rem = divmod(length, 256)
    return unit * repeats + unit[:rem]


def pattern_chunk(seg_id: int, offset: int, length: int, chunk: int = 1 << 20):
    """Yield pattern chunks for streaming writes."""
    done = 0
    while done < length:
        n = min(chunk, length - done)
        yield pattern_block(seg_id, offset + done, n)
        done += n


# ---------------------------------------------------------------- notes
def make_note(ntype: int, name: bytes, desc: bytes) -> bytes:
    name_padded = name + b"\0"
    name_padded = name_padded.ljust((len(name_padded) + 3) & ~3, b"\0")
    desc_padded = desc.ljust((len(desc) + 3) & ~3, b"\0")
    return struct.pack(NHDR_FMT, len(name_padded), len(desc), ntype) + \
        name_padded + desc_padded


def make_prstatus(pid: int, regs: dict[str, int]) -> bytes:
    pr_info = struct.pack("<iii", 11, 0, 0)          # SIGSEGV info
    pr_cursig = struct.pack("<h", 11) + b"\0" * 2   # short + align pad
    sig = struct.pack("<QQ", 0, 0)                  # pr_sigpend / pr_sighold
    pids = struct.pack("<iiii", pid, pid + 100, pid + 200, pid + 300)
    times = struct.pack("<qqqqqqqq", 0, 0, 0, 0, 0, 0, 0, 0)  # 4 timevals
    gregs = b"".join(struct.pack("<Q", regs[name] & 0xFFFFFFFFFFFFFFFF)
                     for name in GREG_ORDER)
    fpvalid = struct.pack("<i", 1)
    desc = pr_info + pr_cursig + sig + pids + times + gregs + fpvalid
    assert len(desc) == 332, len(desc)
    return desc.ljust(336, b"\0")


def make_prpsinfo() -> bytes:
    # struct elf_prpsinfo on x86-64 (136 bytes)
    head = struct.pack("<bbbb", 0, ord("R"), 0, 0)   # state/sname/zomb/nice
    head += b"\0" * 4                                # align pr_flag
    head += struct.pack("<Q", 0)                     # pr_flag
    head += struct.pack("<II", 1000, 1000)           # uid/gid
    head += struct.pack("<iiii", 1001, 500, 800, 800)  # pid/ppid/pgrp/sid
    fname = b"frame_svc".ljust(16, b"\0")
    psargs = b"frame_service --fb=0x100000000000 --size=5242880".ljust(80, b"\0")
    return (head + fname + psargs).ljust(136, b"\0")


def make_auxv() -> bytes:
    entries = [
        (15, 0x7FFE0000),   # AT_ENTRY-ish / AT_PLATFORM
        (6, 4096),          # AT_PAGESZ
        (16, 0),            # AT_HWCAP
        (0, 0),             # AT_NULL
    ]
    return b"".join(struct.pack("<QQ", k, v) for k, v in entries)


def make_file_note() -> bytes:
    # NT_FILE: count, then count * (start, end, file_offset), then names.
    count = 1
    entries = struct.pack("<QQQ", 0x100000000000, 0x100000400000, 0)
    names = b"/usr/bin/frame_service\0"
    return struct.pack("<Q", count) + entries + names


def build_notes_blob(include_prstatus: bool = True,
                     bad_prstatus_desc: bool = False) -> bytes:
    notes = b""
    notes += make_note(NT_PRPSINFO, b"CORE", make_prpsinfo())
    if include_prstatus:
        regs1 = {name: 0 for name in GREG_ORDER}
        regs1.update({
            "rax": 0x1111000000000001, "rbx": 0x1111000000000002,
            "rcx": 0x1111000000000003, "rdx": 0x1111000000000004,
            "rsi": 0x1111000000000005, "rdi": 0x1111000000000006,
            "rbp": 0x7FFF11110000, "rsp": 0x7FFF1111F000,
            "rip": 0x401234, "cs": 0x33, "ss": 0x2B, "eflags": 0x00000202,
            "fs_base": 0x7FFF22220000, "gs_base": 0,
            "r15": 0x1515, "r14": 0x1414, "r13": 0x1313, "r12": 0x1212,
            "r11": 0x111100000000000B, "r10": 0x111100000000000A,
            "r9": 0x1111000000000009, "r8": 0x1111000000000008,
            "orig_rax": 11,
        })
        regs2 = {name: 0 for name in GREG_ORDER}
        regs2.update({
            "rax": 0x2222000000000001, "rip": 0x401567, "rsp": 0x7FFF3333E000,
            "rbp": 0x7FFF33330000, "cs": 0x33, "ss": 0x2B, "eflags": 0x00000206,
            "rdi": 2, "orig_rax": 0,
        })
        if bad_prstatus_desc:
            notes += make_note(NT_PRSTATUS, b"CORE", b"\x00" * 64)
        else:
            notes += make_note(NT_PRSTATUS, b"CORE", make_prstatus(1001, regs1))
            notes += make_note(NT_PRSTATUS, b"CORE", make_prstatus(1002, regs2))
    notes += make_note(NT_AUXV, b"CORE", make_auxv())
    notes += make_note(NT_FILE, b"CORE", make_file_note())
    return notes


# ---------------------------------------------------------------- core writer
class CoreBuilder:
    """Lays out an ELF64 core and streams segment data to a file."""

    def __init__(self, out_path: Path, ident: bytes | None = None,
                 e_type: int = 4, e_machine: int = 62):
        self.out_path = out_path
        self.ident = ident or (MAGIC + bytes([2, 1, 1, 0]) + b"\0" * 8)
        self.e_type = e_type
        self.e_machine = e_machine
        self.note_blobs: list[bytes] = []
        # segment specs: dict(vaddr, memsz, filesz, seg_id or data bytes/writer)
        self.loads: list[dict] = []

    def add_notes(self, blob: bytes) -> None:
        self.note_blobs.append(blob)

    def add_load(self, vaddr: int, memsz: int, filesz: int,
                 seg_id: int | None = None, data: bytes | None = None,
                 flags: int = 6) -> None:
        self.loads.append({
            "vaddr": vaddr, "memsz": memsz, "filesz": filesz,
            "seg_id": seg_id, "data": data, "flags": flags,
        })

    def build(self) -> int:
        phnum = len(self.note_blobs) + len(self.loads)
        phoff = EHDR_SIZE
        cur = (phoff + phnum * PHDR_SIZE + 7) & ~7

        note_layout = []
        for blob in self.note_blobs:
            note_layout.append((blob, cur))
            cur += len(blob)
            cur = (cur + 7) & ~7

        load_layout = []
        for spec in self.loads:
            off = cur
            load_layout.append((spec, off))
            cur += spec["filesz"]
            cur = (cur + 7) & ~7

        total = cur
        with open(self.out_path, "wb") as f:
            ehdr = struct.pack(
                EHDR_FMT, self.ident, self.e_type, self.e_machine, 1,
                0, phoff, 0, 0, EHDR_SIZE, PHDR_SIZE, phnum, 0, 0, 0)
            f.write(ehdr)
            for blob, off in note_layout:
                f.write(struct.pack(PHDR_FMT, PT_NOTE, 0, off, 0, 0,
                                     len(blob), 0, 4))
            for spec, off in load_layout:
                f.write(struct.pack(PHDR_FMT, PT_LOAD, spec["flags"], off,
                                    spec["vaddr"], spec["vaddr"],
                                    spec["filesz"], spec["memsz"], 0x1000))
            # Pad from the end of the phdr table to the first data offset.
            first = note_layout[0][1] if note_layout else load_layout[0][1]
            if f.tell() < first:
                f.write(b"\0" * (first - f.tell()))

            for blob, off in note_layout:
                if f.tell() != off:
                    f.seek(off)
                f.write(blob)
                end = f.tell()
                pad = (end + 7) & ~7
                if pad > end:
                    f.write(b"\0" * (pad - end))

            for spec, off in load_layout:
                if f.tell() != off:
                    f.seek(off)
                if spec["data"] is not None:
                    f.write(spec["data"][:spec["filesz"]])
                else:
                    sid = spec["seg_id"]
                    done = 0
                    while done < spec["filesz"]:
                        n = min(1 << 20, spec["filesz"] - done)
                        f.write(pattern_block(sid, done, n))
                        done += n
                end = f.tell()
                expected = off + spec["filesz"]
                if end != expected:
                    raise RuntimeError(f"short write at segment {spec['vaddr']:#x}")
                pad = (end + 7) & ~7
                if pad > end:
                    f.write(b"\0" * (pad - end))
            f.flush()
            os.fsync(f.fileno())
        return os.path.getsize(self.out_path)


def cut_prefix(src: Path, dst: Path, cut_offset: int) -> int:
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        remaining = cut_offset
        while remaining > 0:
            chunk = fi.read(min(1 << 20, remaining))
            if not chunk:
                break
            fo.write(chunk)
            remaining -= len(chunk)
    return dst.stat().st_size


def build_standard_core(path: Path, *, include_prstatus: bool = True,
                        bad_prstatus_desc: bool = False) -> None:
    b = CoreBuilder(path)
    b.add_notes(build_notes_blob(include_prstatus=include_prstatus,
                                 bad_prstatus_desc=bad_prstatus_desc))
    b.add_load(SEG1_VADDR, SEG1_SIZE, SEG1_SIZE, seg_id=1, flags=6)
    b.add_load(SEG2_VADDR, SEG2_MEMSZ, SEG2_FILESZ, seg_id=2, flags=6)
    b.add_load(SEG3_VADDR, SEG3_SIZE, SEG3_SIZE, seg_id=3, flags=6)
    b.build()


def build_large_core(path: Path, per_segment_mb: int, segments: int = 4) -> None:
    b = CoreBuilder(path)
    b.add_notes(build_notes_blob())
    vaddr = 0x200000000000
    size = per_segment_mb * 1024 * 1024
    for i in range(segments):
        # Each segment uses its own pattern seed id 1..9 (pattern_byte supports
        # arbitrary seeds via the formula; seed map only covers 1..3 for the
        # standard fixture, so pass explicit data generation through seg id
        # encoded as 10+i with a custom seed table).
        b.add_load(vaddr + i * (size + 0x100000), size, size,
                   seg_id=10 + i, flags=6)
    # Extend PATTERN_SEEDS for large segments.
    for i in range(segments):
        PATTERN_SEEDS[10 + i] = 0x40 + i
    b.build()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir", type=Path)
    ap.add_argument("--big", action="store_true",
                    help="also generate same-segment-count large memory fixtures")
    ap.add_argument("--big-mb", type=int, default=128)
    args = ap.parse_args()
    out = args.outdir
    out.mkdir(parents=True, exist_ok=True)

    good = out / "good.core"
    build_standard_core(good)
    print(f"wrote {good} ({good.stat().st_size} bytes)")

    # Truncated tail inside PT_LOAD #3 data.  Locate segment #3 data offset
    # by re-reading the phdrs of good.core.
    with open(good, "rb") as f:
        ehdr = f.read(EHDR_SIZE)
        # Packed (<) ELF64 Ehdr offsets: e_phoff @32, e_phentsize @54,
        # e_phnum @56.
        phoff = struct.unpack_from("<Q", ehdr, 32)[0]
        phentsize = struct.unpack_from("<H", ehdr, 54)[0]
        phnum = struct.unpack_from("<H", ehdr, 56)[0]
        f.seek(phoff)
        phdrs = [struct.unpack(PHDR_FMT, f.read(phentsize))
                 for _ in range(phnum)]
    load3 = [p for p in phdrs if p[0] == PT_LOAD][2]
    # PHDR_FMT tuple order: type, flags, offset, vaddr, paddr,
    # filesz, memsz, align  ->  p_offset is index 2, p_filesz index 5.
    l3_offset = load3[2]
    l3_filesz = load3[5]
    cut_at = l3_offset + 0x40000  # keep first 256 KiB of segment 3
    n = cut_prefix(good, out / "truncated_tail.core", cut_at)
    print(f"wrote {out / 'truncated_tail.core'} ({n} bytes, cut at {cut_at:#x})")

    # Cut inside the note payload: find the PT_NOTE phdr data offset.
    note_ph = [p for p in phdrs if p[0] == PT_NOTE][0]
    note_off, note_filesz = note_ph[2], note_ph[5]
    cut_notes = note_off + min(64, note_filesz)  # only first 64 note bytes
    n = cut_prefix(good, out / "truncated_notes.core", cut_notes)
    print(f"wrote {out / 'truncated_notes.core'} ({n} bytes, cut at {cut_notes:#x})")

    # Cut inside the phdr table (keep 2.5 entries worth).
    cut_phdrs = phoff + 2 * PHDR_SIZE + 24
    n = cut_prefix(good, out / "truncated_phdrs.core", cut_phdrs)
    print(f"wrote {out / 'truncated_phdrs.core'} ({n} bytes, cut at {cut_phdrs:#x})")

    cut_prefix(good, out / "header_short.core", 24)
    print(f"wrote {out / 'header_short.core'} (24 bytes)")

    (out / "not_elf.bin").write_bytes(
        b"this is absolutely not an ELF core file\n" + os.urandom(256))
    print(f"wrote {out / 'not_elf.bin'}")

    # Patch e_type -> ET_REL (offset 16 in ELF64 Ehdr).
    data = bytearray(good.read_bytes())
    struct.pack_into("<H", data, 16, 1)
    (out / "patch_type.core").write_bytes(data)
    print(f"wrote {out / 'patch_type.core'}")

    # Patch e_machine -> EM_AARCH64 (offset 18).
    data = bytearray(good.read_bytes())
    struct.pack_into("<H", data, 18, 183)  # EM_AARCH64
    (out / "patch_arch.core").write_bytes(data)
    print(f"wrote {out / 'patch_arch.core'}")

    # Minimal ELFCLASS32 / little-endian / ET_CORE header (padded to 64 B so
    # the class check is reached rather than the header-size check).
    elf32_ident = MAGIC + bytes([1, 1, 1, 0]) + b"\0" * 8  # exactly 16 bytes
    elf32_hdr = elf32_ident + struct.pack(
        "<HHIIIIIHHHHHH", 4, 3, 1, 0, 52, 0, 0,
        52, 32, 1, 0, 0, 0)
    elf32_hdr = elf32_hdr.ljust(64, b"\0")
    (out / "elf32.core").write_bytes(elf32_hdr)
    print(f"wrote {out / 'elf32.core'} ({len(elf32_hdr)} bytes)")

    build_standard_core(out / "no_prstatus.core", include_prstatus=False)
    print(f"wrote {out / 'no_prstatus.core'}")

    build_standard_core(out / "bad_prstatus_desc.core", bad_prstatus_desc=True)
    print(f"wrote {out / 'bad_prstatus_desc.core'}")

    if args.big:
        small = out / "mem_16m.core"
        build_large_core(small, per_segment_mb=4, segments=4)
        print(f"wrote {small} ({small.stat().st_size} bytes)")
        big = out / f"mem_{args.big_mb}m.core"
        build_large_core(big, per_segment_mb=args.big_mb // 4, segments=4)
        print(f"wrote {big} ({big.stat().st_size} bytes)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
