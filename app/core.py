"""Linux x86-64 ELF core inspection, range classification and cropping.

Design goals
------------
* Only the ELF header, the program-header table and the (small) note
  headers are read into memory.  Dump payloads are copied in fixed-size
  chunks with seek/read/write, so peak extra memory is independent of the
  dumped data volume as long as the number of program headers is fixed.
* Every rejection carries a stable ``code`` and a Chinese ``message`` that
  explains the problem.  A truncated *load-data tail* is reported as
  ``truncated`` ranges and the readable prefix can still be cropped; an
  incomplete header / program-header table / thread-state note rejects the
  whole output.
* The cropped core rebuilds the program-header table with one PT_NOTE per
  original PT_NOTE (payload copied byte-for-byte, which keeps every thread
  register value identical) and one PT_LOAD per maximal contiguous readable
  run inside the selection.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from typing import Iterable

# ---------------------------------------------------------------------------
# ELF64 / core constants (little-endian x86-64)
# ---------------------------------------------------------------------------

ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
ELFDATA2LSB = 1

ET_NONE = 0
ET_REL = 1
ET_EXEC = 2
ET_DYN = 3
ET_CORE = 4

EM_386 = 3
EM_X86_64 = 62
EM_AARCH64 = 183
EM_RISCV = 243

PT_NULL = 0
PT_LOAD = 1
PT_NOTE = 4

NT_PRSTATUS = 1

EHDR_FMT = "<16sHHIQQQIHHHHHH"
EHDR_SIZE = struct.calcsize(EHDR_FMT)  # 64
PHDR_FMT = "<IIQQQQQQ"
PHDR_SIZE = struct.calcsize(PHDR_FMT)  # 56
NHDR_FMT = "<III"
NHDR_SIZE = struct.calcsize(NHDR_FMT)  # 12

# Offset / size of elf_gregset_t (27 * u64) inside struct elf_prstatus on
# Linux x86-64.  Real cores carry a 336-byte descriptor; we only need the
# register area to be complete to trust the thread state.
PRSTATUS_REG_OFFSET = 112
PRSTATUS_REG_SIZE = 27 * 8  # 216
PRSTATUS_MIN_DESC = PRSTATUS_REG_OFFSET + PRSTATUS_REG_SIZE  # 328

COPY_CHUNK = 1 << 20  # 1 MiB streaming copy buffer

U64_MAX = (1 << 64) - 1


class CoreError(Exception):
    """A user-facing core processing failure.

    ``status`` is the suggested HTTP status; ``detail`` is machine-readable
    extra context.
    """

    def __init__(self, code: str, message: str, status: int = 422,
                 detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail or {}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def align_up(value: int, alignment: int) -> int:
    if alignment <= 1:
        return value
    return (value + alignment - 1) & ~(alignment - 1)


def align4(value: int) -> int:
    return (value + 3) & ~3


def human_bytes(n: int) -> str:
    """Format a byte count with binary units (used by the CLI/tests)."""
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{n} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} TiB"


def parse_address(text: object, what: str = "地址") -> int:
    """Parse a 64-bit address / length: decimal or ``0x`` hex."""
    if isinstance(text, int) and not isinstance(text, bool):
        value = text
    elif text is None:
        raise CoreError("BAD_PARAMS", f"缺少{what}。")
    else:
        raw = str(text).strip()
        if not raw:
            raise CoreError("BAD_PARAMS", f"{what}不能为空。")
        try:
            low = raw.lower()
            if low.startswith("0x"):
                value = int(raw, 16)
            elif low.startswith("0o"):
                value = int(raw, 8)
            elif low.startswith("0b"):
                value = int(raw, 2)
            else:
                value = int(raw, 10)
        except ValueError:
            raise CoreError(
                "BAD_PARAMS",
                f"{what}“{raw}”不是合法整数；请填写十进制字节数或 0x 开头的十六进制地址。",
                status=400,
            )
    if value < 0:
        raise CoreError("BAD_PARAMS", f"{what}不能为负数。", status=400)
    if value > U64_MAX:
        raise CoreError("BAD_PARAMS", f"{what}超出 64 位地址范围。", status=400)
    return value


def parse_selection(start_raw: object, size_raw: object) -> tuple[int, int, int]:
    start = parse_address(start_raw, "缓冲区起始地址")
    size = parse_address(size_raw, "字节数")
    if size == 0:
        raise CoreError("BAD_PARAMS", "字节数必须大于 0。", status=400)
    end = start + size
    if end > (1 << 64):
        raise CoreError(
            "BAD_PARAMS",
            f"选区结束地址 {end:#x} 超出 64 位地址空间，请减小起始地址或字节数。",
            status=400,
        )
    return start, size, end


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Phdr:
    index: int
    p_type: int
    p_flags: int
    p_offset: int
    p_vaddr: int
    p_paddr: int
    p_filesz: int
    p_memsz: int
    p_align: int


@dataclass
class Range:
    start: int
    end: int  # exclusive

    @property
    def length(self) -> int:
        return self.end - self.start

    def to_json(self, selection_start: int) -> dict:
        return {
            "start": self.start,
            "start_hex": hex(self.start),
            "end": self.end,
            "end_hex": hex(self.end),
            "length": self.length,
            "offset": self.start - selection_start,
        }


@dataclass
class Chunk:
    """A contiguous piece of readable selection memory and its source bytes."""

    vaddr: int
    src_offset: int
    length: int
    flags: int


@dataclass
class Run:
    """A maximal contiguous readable output run (one cropped PT_LOAD)."""

    start: int
    end: int
    parts: list[tuple[int, int, int]] = field(default_factory=list)
    flags: int = 0

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass
class NoteSegment:
    phdr: Phdr
    note_count: int
    prstatus_count: int


@dataclass
class CoreInfo:
    path: str
    file_size: int
    ident: bytes
    e_type: int
    e_machine: int
    e_flags: int
    e_phoff: int
    e_phentsize: int
    e_phnum: int
    phdrs: list[Phdr]
    note_segments: list[NoteSegment]

    @property
    def load_phdrs(self) -> list[Phdr]:
        return [p for p in self.phdrs if p.p_type == PT_LOAD]

    @property
    def prstatus_count(self) -> int:
        return sum(n.prstatus_count for n in self.note_segments)


# ---------------------------------------------------------------------------
# Parsing / validation
# ---------------------------------------------------------------------------

def _machine_name(machine: int) -> str:
    return {
        EM_386: "Intel x86 (32-bit)",
        EM_X86_64: "x86-64 (AMD64)",
        EM_AARCH64: "AArch64 (ARM 64-bit)",
        EM_RISCV: "RISC-V",
    }.get(machine, f"未知架构({machine})")


def _type_name(e_type: int) -> str:
    return {
        ET_NONE: "ET_NONE",
        ET_REL: "ET_REL(可重定位)",
        ET_EXEC: "ET_EXEC(可执行)",
        ET_DYN: "ET_DYN(共享对象/PIE)",
        ET_CORE: "ET_CORE(核心转储)",
    }.get(e_type, f"e_type={e_type}")


def _read_exact(f, offset: int, length: int) -> bytes:
    f.seek(offset)
    data = f.read(length)
    if len(data) != length:
        raise CoreError(
            "HEADER_TRUNCATED",
            f"文件在偏移 {offset:#x} 处提前结束：需要 {length} 字节，实际读到 {len(data)} 字节。",
        )
    return data


def _validate_notes(f, ph: Phdr, file_size: int) -> NoteSegment:
    """Walk one PT_NOTE payload and verify the thread-state records."""
    seg_start = ph.p_offset
    seg_end = ph.p_offset + ph.p_filesz
    if ph.p_offset > file_size or seg_end > file_size:
        missing = seg_end - file_size
        raise CoreError(
            "THREAD_STATE_INCOMPLETE",
            f"第 {ph.index + 1} 个 PT_NOTE 程序头声明的线程状态段"
            f"（文件偏移 {ph.p_offset:#x}，长度 {ph.p_filesz} 字节，结束于 {seg_end:#x}）"
            f"超出文件末尾（文件仅 {file_size} 字节，约缺 {missing} 字节）。"
            "线程状态因断尾不完整，无法保证成品中的线程寄存器与原件一致，因此拒绝出片。",
            detail={
                "phdr_index": ph.index,
                "note_offset": ph.p_offset,
                "note_filesz": ph.p_filesz,
                "file_size": file_size,
                "missing_bytes": missing,
            },
        )

    note_count = 0
    prstatus_count = 0
    pos = seg_start
    limit = seg_start + ph.p_filesz
    while pos < limit:
        if limit - pos < NHDR_SIZE:
            raise CoreError(
                "THREAD_STATE_INCOMPLETE",
                f"PT_NOTE（程序头 #{ph.index + 1}）在文件偏移 {pos:#x} 处残留 "
                f"{limit - pos} 字节，不足 {NHDR_SIZE} 字节的 note 头，线程状态不完整。",
                detail={"phdr_index": ph.index, "offset": pos},
            )
        namesz, descsz, ntype = struct.unpack(NHDR_FMT, _read_exact(f, pos, NHDR_SIZE))
        name_span = align4(namesz)
        desc_span = align4(descsz)
        record_end = pos + NHDR_SIZE + name_span + desc_span
        if record_end > limit:
            raise CoreError(
                "THREAD_STATE_INCOMPLETE",
                f"PT_NOTE（程序头 #{ph.index + 1}）中的 note（type={ntype}，"
                f"namesz={namesz}，descsz={descsz}）声明的记录结束于 {record_end:#x}，"
                f"超出 note 段边界 {limit:#x}：note 被截断，线程状态不完整，拒绝出片。",
                detail={
                    "phdr_index": ph.index,
                    "note_type": ntype,
                    "namesz": namesz,
                    "descsz": descsz,
                    "record_end": record_end,
                    "segment_end": limit,
                },
            )
        if ntype == NT_PRSTATUS:
            if descsz < PRSTATUS_MIN_DESC:
                raise CoreError(
                    "THREAD_STATE_INCOMPLETE",
                    f"找到 NT_PRSTATUS 线程记录，但描述符仅 {descsz} 字节"
                    f"（x86-64 寄存器区至少需要 {PRSTATUS_MIN_DESC} 字节），"
                    "线程寄存器状态不完整，拒绝出片。",
                    detail={"phdr_index": ph.index, "descsz": descsz,
                            "required": PRSTATUS_MIN_DESC},
                )
            prstatus_count += 1
        note_count += 1
        pos = record_end

    if note_count == 0:
        raise CoreError(
            "THREAD_STATE_INCOMPLETE",
            f"第 {ph.index + 1} 个 PT_NOTE 段为空，没有任何 note 记录。",
            detail={"phdr_index": ph.index},
        )
    return NoteSegment(phdr=ph, note_count=note_count, prstatus_count=prstatus_count)


def inspect_core(path: str | os.PathLike[str]) -> CoreInfo:
    """Parse and strictly validate an uploaded core file.

    Raises :class:`CoreError` with a Chinese, actionable reason when the
    file is not a supported x86-64 ELF core or its header / phdr table /
    thread state is incomplete.
    """
    path = os.fspath(path)
    try:
        file_size = os.stat(path).st_size
    except OSError as exc:
        raise CoreError("READ_FAILED", f"无法读取上传文件：{exc}", status=500)

    if file_size < EHDR_SIZE:
        raise CoreError(
            "HEADER_TRUNCATED",
            f"文件只有 {file_size} 字节，不足 ELF 文件头所需的 {EHDR_SIZE} 字节；"
            "文件头不完整（可能上传中断或拷贝断尾），拒绝出片。",
            detail={"file_size": file_size, "required": EHDR_SIZE},
        )

    with open(path, "rb") as f:
        header = _read_exact(f, 0, EHDR_SIZE)
        ident = header[:16]
        if ident[:4] != ELF_MAGIC:
            preview = ident[:16].hex(" ")
            raise CoreError(
                "NOT_ELF",
                "文件头魔数不是 \\x7fELF（前 16 字节："
                f"{preview}），这不是 ELF 文件，更不是 Linux core 转储，拒绝出片。",
                detail={"magic_hex": ident[:4].hex(), "preview": preview},
            )

        elf_class = ident[4]
        if elf_class != ELFCLASS64:
            if elf_class == 1:
                raise CoreError(
                    "UNSUPPORTED_CLASS",
                    "这是 32 位（ELFCLASS32）ELF core；本服务仅支持 Linux x86-64 "
                    "（ELFCLASS64、小端、EM_X86_64）core，拒绝出片。",
                )
            raise CoreError(
                "BAD_HEADER",
                f"ELF 标识的 EI_CLASS={elf_class} 非法（应为 2=ELF64），文件头不符，拒绝出片。",
            )

        endian = ident[5]
        if endian != ELFDATA2LSB:
            if endian == 2:
                raise CoreError(
                    "UNSUPPORTED_ENDIAN",
                    "这是大端序（ELFDATA2MSB）ELF core；本服务仅支持小端 x86-64 core，拒绝出片。",
                )
            raise CoreError(
                "BAD_HEADER",
                f"ELF 标识的 EI_DATA={endian} 非法（应为 1=小端），文件头不符，拒绝出片。",
            )

        (hdr_ident, e_type, e_machine, e_version, e_entry, e_phoff, e_shoff,
         e_flags, e_ehsize, e_phentsize, e_phnum, e_shentsize, e_shnum,
         e_shstrndx) = struct.unpack(EHDR_FMT, header)
        ident = hdr_ident

        if e_ehsize < EHDR_SIZE:
            raise CoreError(
                "HEADER_INCOMPLETE",
                f"ELF 头声明 e_ehsize={e_ehsize}，小于 ELF64 标准头大小 {EHDR_SIZE}；"
                "文件头字段不完整，拒绝出片。",
            )
        if e_version != 1:
            raise CoreError(
                "BAD_HEADER",
                f"ELF 头 e_version={e_version}（需要 1=EV_CURRENT），文件格式不符，拒绝出片。",
            )
        if e_type != ET_CORE:
            raise CoreError(
                "NOT_CORE",
                f"文件 e_type={e_type}（{_type_name(e_type)}），不是 ET_CORE(4) 核心转储；"
                "请上传 gcore / 内核生成的 Linux core 文件，拒绝出片。",
                detail={"e_type": e_type},
            )
        if e_machine != EM_X86_64:
            raise CoreError(
                "UNSUPPORTED_ARCH",
                f"文件 e_machine={e_machine}（{_machine_name(e_machine)}），"
                "本服务仅处理 Linux x86-64（e_machine=62, EM_X86_64）core，拒绝出片。",
                detail={"e_machine": e_machine},
            )

        if e_phoff == 0 or e_phnum == 0:
            raise CoreError(
                "PHDR_TABLE_MISSING",
                f"程序头表缺失（e_phoff={e_phoff:#x}，e_phnum={e_phnum}）；"
                "core 必须包含程序头表来描述 PT_LOAD/PT_NOTE，拒绝出片。",
            )
        if e_phentsize < PHDR_SIZE:
            raise CoreError(
                "PHDR_TABLE_INCOMPLETE",
                f"ELF 头声明 e_phentsize={e_phentsize}，小于 ELF64 程序头条目大小 "
                f"{PHDR_SIZE}；程序头表不完整，拒绝出片。",
                detail={"e_phentsize": e_phentsize},
            )

        table_end = e_phoff + e_phentsize * e_phnum
        if e_phoff > file_size or table_end > file_size:
            missing = table_end - file_size if table_end > file_size else 0
            raise CoreError(
                "PHDR_TABLE_TRUNCATED",
                f"程序头表不完整：表从文件偏移 {e_phoff:#x} 开始，共 {e_phnum} 项、"
                f"每项 {e_phentsize} 字节，结束于 {table_end}（{table_end:#x}），"
                f"但文件只有 {file_size} 字节"
                + (f"，缺少约 {missing} 字节。" if missing else "。")
                + "文件头后的程序头表因断尾缺失，无法定位内存段与线程状态，拒绝出片。",
                detail={
                    "e_phoff": e_phoff,
                    "e_phentsize": e_phentsize,
                    "e_phnum": e_phnum,
                    "table_end": table_end,
                    "file_size": file_size,
                    "missing_bytes": missing,
                },
            )

        phdrs: list[Phdr] = []
        for i in range(e_phnum):
            entry_off = e_phoff + i * e_phentsize
            raw = _read_exact(f, entry_off, PHDR_SIZE)
            (p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz,
             p_memsz, p_align) = struct.unpack(PHDR_FMT, raw)
            phdrs.append(Phdr(
                index=i, p_type=p_type, p_flags=p_flags, p_offset=p_offset,
                p_vaddr=p_vaddr, p_paddr=p_paddr, p_filesz=p_filesz,
                p_memsz=p_memsz, p_align=p_align,
            ))

        note_segments: list[NoteSegment] = []
        for ph in phdrs:
            if ph.p_type == PT_NOTE and ph.p_filesz > 0:
                note_segments.append(_validate_notes(f, ph, file_size))

        if not note_segments:
            raise CoreError(
                "THREAD_STATE_INCOMPLETE",
                "程序头表中没有任何非空 PT_NOTE 段，找不到线程状态（NT_PRSTATUS）；"
                "成品将无法保留线程寄存器，拒绝出片。",
            )
        if sum(n.prstatus_count for n in note_segments) == 0:
            raise CoreError(
                "THREAD_STATE_INCOMPLETE",
                "PT_NOTE 中没有完整的 NT_PRSTATUS 线程寄存器记录（x86-64 至少需要 "
                f"{PRSTATUS_MIN_DESC} 字节描述符）；线程状态不完整，拒绝出片。",
            )

    return CoreInfo(
        path=path, file_size=file_size, ident=ident, e_type=e_type,
        e_machine=e_machine, e_flags=e_flags, e_phoff=e_phoff,
        e_phentsize=e_phentsize, e_phnum=e_phnum, phdrs=phdrs,
        note_segments=note_segments,
    )


# ---------------------------------------------------------------------------
# Selection classification
# ---------------------------------------------------------------------------

def _clip(lo: int, hi: int, sel_start: int, sel_end: int) -> tuple[int, int] | None:
    c_lo = max(lo, sel_start)
    c_hi = min(hi, sel_end)
    if c_hi > c_lo:
        return c_lo, c_hi
    return None


def merge_ranges(intervals: Iterable[tuple[int, int]]) -> list[Range]:
    ordered = sorted((lo, hi) for lo, hi in intervals if hi > lo)
    merged: list[Range] = []
    for lo, hi in ordered:
        if merged and lo <= merged[-1].end:
            if hi > merged[-1].end:
                merged[-1].end = hi
        else:
            merged.append(Range(lo, hi))
    return merged


def build_runs(chunks: list[Chunk]) -> list[Run]:
    """Merge contiguous readable chunks into output runs.

    Chunks are sorted by virtual address.  Adjacent chunks (even from
    different PT_LOAD segments) become one PT_LOAD whose data is assembled
    from the source spans; overlapping chunks are emitted as separate runs
    (a situation that does not occur in well-formed cores).
    """
    chunks.sort(key=lambda c: (c.vaddr, c.src_offset))
    runs: list[Run] = []
    for c in chunks:
        if runs and c.vaddr == runs[-1].end:
            run = runs[-1]
            run.parts.append((c.src_offset, c.length, c.flags))
            run.end = c.vaddr + c.length
            run.flags |= c.flags
        else:
            runs.append(Run(
                start=c.vaddr, end=c.vaddr + c.length,
                parts=[(c.src_offset, c.length, c.flags)],
                flags=c.flags,
            ))
    return runs


@dataclass
class Analysis:
    start: int
    size: int
    end: int
    readable: list[Range]
    not_dumped: list[Range]
    truncated: list[Range]
    unmapped: list[Range]
    runs: list[Run]
    chunks: list[Chunk]

    @property
    def readable_bytes(self) -> int:
        return sum(r.length for r in self.readable)

    @property
    def not_dumped_bytes(self) -> int:
        return sum(r.length for r in self.not_dumped)

    @property
    def truncated_bytes(self) -> int:
        return sum(r.length for r in self.truncated)

    @property
    def unmapped_bytes(self) -> int:
        return sum(r.length for r in self.unmapped)

    def counts(self) -> dict:
        return {
            "selection_bytes": self.size,
            "readable_bytes": self.readable_bytes,
            "not_dumped_bytes": self.not_dumped_bytes,
            "truncated_bytes": self.truncated_bytes,
            "unmapped_bytes": self.unmapped_bytes,
            "readable_runs": len(self.runs),
        }

    def ranges_json(self) -> dict:
        return {
            "readable": [r.to_json(self.start) for r in self.readable],
            "not_dumped": [r.to_json(self.start) for r in self.not_dumped],
            "truncated": [r.to_json(self.start) for r in self.truncated],
            "unmapped": [r.to_json(self.start) for r in self.unmapped],
        }


def analyze_selection(info: CoreInfo, start: int, size: int) -> Analysis:
    """Classify every byte of ``[start, start+size)``.

    Per PT_LOAD segment the memory image is split into:

    * readable prefix ``[p_vaddr, p_vaddr + available)`` where ``available``
      is the number of declared dumped bytes that are actually present in
      the uploaded file (a truncated tail shortens this prefix);
    * tail-missing-by-truncation ``[p_vaddr+available, p_vaddr+p_filesz)``
      when the declared file span runs past EOF;
    * not-dumped ``[p_vaddr+p_filesz, p_vaddr+p_memsz)`` (mapping exists but
      the core carries no bytes for it).

    Addresses outside every PT_LOAD memory span are unmapped.
    """
    end = start + size
    truncated_raw: list[tuple[int, int]] = []
    not_dumped_raw: list[tuple[int, int]] = []
    coverage_raw: list[tuple[int, int]] = []
    chunks: list[Chunk] = []

    for ph in info.load_phdrs:
        if ph.p_memsz == 0:
            continue
        seg_lo = ph.p_vaddr
        seg_hi = ph.p_vaddr + ph.p_memsz
        coverage_raw.append((seg_lo, seg_hi))

        dumped_len = min(ph.p_filesz, ph.p_memsz)
        if ph.p_offset < info.file_size:
            available = min(dumped_len, info.file_size - ph.p_offset)
        else:
            available = 0
        available = max(0, available)

        # Bytes physically present in the file for this segment's dump.
        clip = _clip(seg_lo, seg_lo + available, start, end)
        if clip is not None:
            c_lo, c_hi = clip
            chunks.append(Chunk(
                vaddr=c_lo,
                src_offset=ph.p_offset + (c_lo - seg_lo),
                length=c_hi - c_lo,
                flags=ph.p_flags,
            ))

        # Declared as dumped (p_filesz) but absent because the file tail is
        # broken / cut short.
        clip = _clip(seg_lo + available, seg_lo + dumped_len, start, end)
        if clip is not None:
            truncated_raw.append(clip)

        # Mapped memory beyond the dumped file image (p_filesz < p_memsz).
        clip = _clip(seg_lo + dumped_len, seg_hi, start, end)
        if clip is not None:
            not_dumped_raw.append(clip)

    runs = build_runs(chunks)
    readable = [Range(r.start, r.end) for r in runs]
    truncated = merge_ranges(truncated_raw)
    not_dumped = merge_ranges(not_dumped_raw)

    covered = merge_ranges(coverage_raw)
    unmapped: list[Range] = []
    cursor = start
    for cov in covered:
        if cov.end <= start or cov.start >= end:
            continue
        c_lo = max(cov.start, start)
        c_hi = min(cov.end, end)
        if c_lo > cursor:
            unmapped.append(Range(cursor, c_lo))
        if c_hi > cursor:
            cursor = c_hi
        if cursor >= end:
            break
    if cursor < end:
        unmapped.append(Range(cursor, end))

    return Analysis(
        start=start, size=size, end=end,
        readable=readable, not_dumped=not_dumped,
        truncated=truncated, unmapped=unmapped,
        runs=runs, chunks=chunks,
    )


# ---------------------------------------------------------------------------
# Cropped core writer (streaming, bounded memory)
# ---------------------------------------------------------------------------

def _copy_range(src, dst, src_offset: int, length: int) -> None:
    """Copy exactly ``length`` bytes from src at ``src_offset`` to dst."""
    src.seek(src_offset)
    remaining = length
    while remaining > 0:
        chunk = src.read(min(COPY_CHUNK, remaining))
        if not chunk:
            raise CoreError(
                "SOURCE_TRUNCATED",
                f"读取源 core 偏移 {src_offset:#x} 处 {length} 字节时意外遇到 EOF；"
                "源文件在处理过程中可能被改动或断尾，拒绝出片。",
            )
        dst.write(chunk)
        remaining -= len(chunk)


def build_cropped_core(info: CoreInfo, analysis: Analysis,
                       out_path: str | os.PathLike[str]) -> dict:
    """Write the cropped ELF core to ``out_path`` (temp + atomic rename).

    Returns ``{"size_bytes", "disk_bytes", "phnum", "pt_load_count",
    "note_segment_count"}``.
    """
    runs = analysis.runs
    note_phdrs = [n.phdr for n in info.note_segments]
    phnum = len(note_phdrs) + len(runs)
    if phnum == 0:
        raise CoreError("NO_OUTPUT_SEGMENTS", "没有可写入成品的程序头段。", status=500)

    phoff = EHDR_SIZE
    cursor = align_up(phoff + phnum * PHDR_SIZE, 8)

    note_layout: list[tuple[Phdr, int]] = []
    for ph in note_phdrs:
        note_layout.append((ph, cursor))
        cursor += ph.p_filesz
        cursor = align_up(cursor, 8)

    load_layout: list[tuple[Run, int]] = []
    for run in runs:
        load_layout.append((run, cursor))
        cursor += run.length
        cursor = align_up(cursor, 8)

    planned_size = cursor
    out_path = os.fspath(out_path)
    tmp_path = out_path + ".tmp"

    try:
        with open(info.path, "rb") as src, open(tmp_path, "wb") as dst:
            # ---- ELF header: keep the original e_ident (OSABI etc.) ----
            ehdr = struct.pack(
                EHDR_FMT,
                info.ident,
                ET_CORE,
                EM_X86_64,
                1,          # e_version
                0,          # e_entry
                phoff,      # e_phoff
                0,          # e_shoff (no section table)
                info.e_flags,
                EHDR_SIZE,
                PHDR_SIZE,
                phnum,
                0, 0, 0,    # e_shentsize / e_shnum / e_shstrndx
            )
            dst.write(ehdr)

            # ---- Program header table ----
            for ph, off in note_layout:
                dst.write(struct.pack(
                    PHDR_FMT, PT_NOTE, 0,
                    off, 0, 0,
                    ph.p_filesz, 0,
                    ph.p_align if ph.p_align else 4,
                ))
            for run, off in load_layout:
                dst.write(struct.pack(
                    PHDR_FMT, PT_LOAD, run.flags | 4,  # ensure PF_R
                    off,
                    run.start, run.start,
                    run.length, run.length,
                    1,  # p_align=1: no alignment requirement
                ))

            # ---- pad to the first data offset ----
            first_data_off = note_layout[0][1] if note_layout else (
                load_layout[0][1] if load_layout else planned_size)
            written = dst.tell()
            if written < first_data_off:
                dst.write(b"\0" * (first_data_off - written))

            # ---- verbatim PT_NOTE payloads (thread registers etc.) ----
            for ph, off in note_layout:
                if dst.tell() != off:
                    dst.seek(off)
                _copy_range(src, dst, ph.p_offset, ph.p_filesz)
                end_pos = dst.tell()
                padded = align_up(end_pos, 8)
                if padded > end_pos:
                    dst.write(b"\0" * (padded - end_pos))

            # ---- selected readable load data, assembled per run ----
            for run, off in load_layout:
                if dst.tell() != off:
                    dst.seek(off)
                for src_offset, length, _flags in run.parts:
                    _copy_range(src, dst, src_offset, length)
                end_pos = dst.tell()
                expected = off + run.length
                if end_pos != expected:
                    raise CoreError(
                        "WRITE_ERROR",
                        f"成品 run {run.start:#x} 写入长度不一致："
                        f"期望 {run.length}，实际 {end_pos - off}。",
                        status=500,
                    )
                padded = align_up(end_pos, 8)
                if padded > end_pos:
                    dst.write(b"\0" * (padded - end_pos))

            dst.flush()
            os.fsync(dst.fileno())

        actual_size = os.stat(tmp_path).st_size
        if actual_size != planned_size:
            # The alignment padding makes the file exactly planned_size.
            # Being off here indicates a writer bug; do not publish.
            raise CoreError(
                "WRITE_ERROR",
                f"成品大小校验失败：计划 {planned_size} 字节，实际 {actual_size} 字节。",
                status=500,
            )
        os.replace(tmp_path, out_path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise

    st = os.stat(out_path)
    return {
        "size_bytes": st.st_size,
        "disk_bytes": st.st_blocks * 512,
        "phnum": phnum,
        "pt_load_count": len(runs),
        "note_segment_count": len(note_phdrs),
    }
