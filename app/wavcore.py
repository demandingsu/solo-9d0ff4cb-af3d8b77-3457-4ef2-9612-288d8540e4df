"""录音档案拆分 / 还原核心（纯标准库、全流式）。

工作流
------
1. ``split_wav`` 接收一块 ``fmt `` 与一块 ``data`` 的 16 位 PCM RIFF/WAVE
   （允许夹带 LIST/INFO、自定义备注等其它块），产出：

   - ``preview.wav``：只含 ``fmt `` 与 ``data`` 两块的规范试听 WAV，
     两块的原始字节（块头、长度字段、载荷、填充）与原档完全一致；
   - ``archive.rarc``：RARC1 留档容器，**不含任何采样数据**。它按原档块顺序
     保存“块清单”：fmt/data 为引用记录（还原时从试听件取字节），
     其余块（场记、设备备注等）连同块头逐字节保存，尾部杂散字节也保存。

2. ``restore_files`` 读回试听 WAV 与留档容器，**先完整校验留档**（魔数、
   记录边界、记录区摘要），再校验试听 WAV 结构及其 fmt/data 原始块 SHA-256，
   随后按原顺序流式重组，最后用整档 SHA-256 确认与原档逐字节相同。
   留档损坏的提示优先于试听件配错。

内存约束：所有文件复制/哈希都以 :data:`BLOCK` 小块进行；WAV 块清单与留档
记录表都不整体驻留内存（块对象/记录按需流式产出），因此 30 万条逐条场记
加 128 MiB 采样时，进程内存也不会随块数或采样大小线性增长。
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import shutil
import struct
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, Optional

# ---------------------------------------------------------------- 常量

RIFF_MAGIC = b"RIFF"
WAVE_MAGIC = b"WAVE"
FMT_ID = b"fmt "
DATA_ID = b"data"

#: 留档容器魔数（8 字节）。选错文件（例如把试听 WAV 当留档）会报魔数错误。
ARCHIVE_MAGIC = b"RARCARC1"
ARCHIVE_VERSION = 1

#: 记录类型
KIND_FMT_REF = 1      # fmt 块：字节在试听 WAV 中
KIND_DATA_REF = 2     # data 块：字节在试听 WAV 中（采样数据不进留档）
KIND_RAW_CHUNK = 3    # 其它 RIFF 块：整条原始块保存在留档中
KIND_TRAILER = 4      # RIFF 信封之外的尾部字节（为保证逐字节还原而保存）

#: 固定头部结构（小端，无对齐填充）。字段顺序见 HEADER_FIELDS。
HEADER_FORMAT = (
    "<8sHHIQ"          # magic, version, header_size, flags, original_size
    "III"              # riff_size, fmt_size, data_size
    "HH"               # audio_format, channels
    "II"               # sample_rate, byte_rate
    "HH"               # block_align, bits_per_sample
    "32s32s32s32s"     # sha_fmt_raw, sha_data_raw, sha_original, sha_records
    "I"                # record_count
    "128s"             # original_name (UTF-8, NUL 填充)
)
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 312

HEADER_FIELDS = (
    "magic", "version", "header_size", "flags", "original_size",
    "riff_size", "fmt_size", "data_size",
    "audio_format", "channels", "sample_rate", "byte_rate",
    "block_align", "bits_per_sample",
    "sha_fmt_raw", "sha_data_raw", "sha_original", "sha_records",
    "record_count", "original_name",
)

RECORD_HEADER = struct.Struct("<BBI")  # kind, reserved/flags, blob_len
RECORD_HEADER_SIZE = RECORD_HEADER.size  # 6

#: 流式复制 / 哈希块大小（256 KiB）。
BLOCK = 256 * 1024

MAX_NAME_BYTES = 128

#: 拆分元信息里最多展示的块条目数（留档本身仍保存全部块）。
CHUNK_LIST_LIMIT = 1000


class WavError(Exception):
    """面向网页的可预期错误；``code`` 用于程序判断，``message`` 为中文原因。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------- 小工具

def sha256_file(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(BLOCK)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def sanitize_stem(name: str) -> str:
    """把原始文件名清理成可安全用于下载文件名的主干。"""
    stem = Path(name or "recording").stem
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", stem).strip().strip(".")
    return stem[:80] or "recording"


def _read_exact(fp: BinaryIO, n: int, code: str, message: str) -> bytes:
    """读满 n 字节；提前 EOF 时抛指定 WavError。"""
    chunks = []
    remaining = n
    while remaining > 0:
        buf = fp.read(remaining)
        if not buf:
            raise WavError(code, message)
        chunks.append(buf)
        remaining -= len(buf)
    return b"".join(chunks)


def _copy_through(
    src: BinaryIO,
    dst: Optional[BinaryIO],
    length: int,
    hasher: Optional["hashlib._Hash"] = None,
) -> None:
    """从 src 复制恰好 length 字节到 dst（可为 None），并可选喂给 hasher。"""
    remaining = length
    while remaining > 0:
        buf = src.read(min(BLOCK, remaining))
        if not buf:
            raise WavError(
                "CHUNK_OUT_OF_BOUNDS",
                "块越界：读取块内容时遇到文件结束，声明长度超出了实际文件（文件已截断或长度字段损坏）。",
            )
        if dst is not None:
            dst.write(buf)
        if hasher is not None:
            hasher.update(buf)
        remaining -= len(buf)


def _drain(fp: BinaryIO, length: int, hasher: "hashlib._Hash") -> None:
    """跳过（并哈希）length 字节。"""
    _copy_through(fp, None, length, hasher)


# ---------------------------------------------------------------- WAV 解析

@dataclass
class Chunk:
    index: int
    cid: bytes
    offset: int          # 块起始偏移（chunk id 处）
    size: int             # 声明的载荷字节数
    pad: int              # 奇数载荷的填充字节（0/1）
    raw_len: int          # 整条原始块长度 = 8 + size + pad
    raw_sha: bytes        # 整条原始块（含块头与填充）的 SHA-256
    payload_offset: int
    fmt_prefix: bytes = b""  # fmt 块载荷前 40 字节（解析 PCM 参数用）


@dataclass
class WavInfo:
    path: str
    file_size: int
    riff_size: int
    riff_end: int
    full_sha: bytes
    trailing_len: int
    fmt: Optional[Chunk] = None
    data: Optional[Chunk] = None
    fmt_params: dict = None  # type: ignore[assignment]
    # 一个 WAV 可能有数十万个小块（逐条场记）。块清单不常驻内存，只有访问
    # ``chunks()`` 时才按需再扫描一遍文件。
    chunk_count_value: int = 0
    _chunk_iter: Optional[Callable[[], Iterator[Chunk]]] = None
    _chunks: Optional[list[Chunk]] = None

    def __post_init__(self) -> None:
        if self.fmt_params is None:
            self.fmt_params = {}

    def iter_chunks(self) -> Iterator[Chunk]:
        """按需再扫描文件，逐块产出（不建立清单）。"""
        if self._chunks is not None:
            return iter(self._chunks)
        if self._chunk_iter is not None:
            return self._chunk_iter()
        return iter(())

    def chunks(self) -> list[Chunk]:
        """按需生成完整块清单（仅调试/测试等小文件场合使用）。"""
        if self._chunks is None:
            if self._chunk_iter is not None:
                self._chunks = list(self._chunk_iter())
                self._chunk_iter = None
            else:
                self._chunks = []
        return self._chunks

    @property
    def chunk_count(self) -> int:
        return self.chunk_count_value


def iter_wav_chunks(
    path: str | os.PathLike,
    riff_end: int,
    hasher: Optional["hashlib._Hash"] = None,
    fp: Optional[BinaryIO] = None,
) -> Iterator[Chunk]:
    """顺序产出 RIFF 信封内的块，并在需要时把全部原始字节喂给 hasher。

    只保留“当前一块”的对象；因此无论原档里有十几万个逐条场记小块，
    块清单都不会整体驻留内存。``analyze_wav`` 与需要再次遍历块的调用方
    （如留档记录区校验、还原重组）都按需使用本迭代器。
    """
    f = fp
    owns = f is None
    if owns:
        f = open(path, "rb")
    try:
        f.seek(12)
        offset = 12
        index = 0
        while offset < riff_end:
            index += 1
            hdr = _read_exact(
                f, 8, "CHUNK_OUT_OF_BOUNDS",
                f"块越界：读取第 {index} 个块的 8 字节块头时文件已结束"
                f"（RIFF 范围结束于偏移 {riff_end}），文件已截断。",
            )
            if hasher is not None:
                hasher.update(hdr)

            cid = hdr[:4]
            size = struct.unpack_from("<I", hdr, 4)[0]
            pad = size & 1
            raw_len = 8 + size + pad
            end = offset + raw_len
            if end > riff_end:
                label = cid.decode("latin-1", "replace").strip() or "(不可见)"
                raise WavError(
                    "CHUNK_OUT_OF_BOUNDS",
                    f"块越界：第 {index} 个块 “{label}” 声明载荷 {size} 字节，"
                    f"加上块头与填充后结束于偏移 {end}，超出 RIFF 范围（结束于 {riff_end}）。"
                    "该块长度字段损坏或录音被截断，本次无法处理。",
                )

            h_raw = hashlib.sha256()
            h_raw.update(hdr)

            fmt_prefix = b""
            remaining = size
            while remaining > 0:
                buf = f.read(min(BLOCK, remaining))
                if not buf:
                    raise WavError(
                        "CHUNK_OUT_OF_BOUNDS",
                        f"块越界：块 “{cid.decode('latin-1', 'replace')}” 的载荷读取中途遇到文件结束，"
                        "文件已截断。",
                    )
                if hasher is not None:
                    hasher.update(buf)
                h_raw.update(buf)
                if cid == FMT_ID and len(fmt_prefix) < 40:
                    fmt_prefix += buf[: 40 - len(fmt_prefix)]
                remaining -= len(buf)

            if pad:
                pad_byte = _read_exact(
                    f, 1, "CHUNK_OUT_OF_BOUNDS",
                    f"块越界：块 “{cid.decode('latin-1', 'replace')}” 的奇数字节填充缺失。",
                )
                if hasher is not None:
                    hasher.update(pad_byte)
                h_raw.update(pad_byte)

            yield Chunk(
                index=index,
                cid=cid,
                offset=offset,
                size=size,
                pad=pad,
                raw_len=raw_len,
                raw_sha=h_raw.digest(),
                payload_offset=offset + 8,
                fmt_prefix=fmt_prefix,
            )
            offset = end
    finally:
        if owns:
            f.close()


def analyze_wav(path: str | os.PathLike) -> WavInfo:
    """单遍顺序扫描 WAV，校验魔数与块边界并计算各摘要。

    不把任何块整体读入内存，也不累积块清单（数十万个小块时尤其重要）；
    fmt 参数从 fmt 块前 40 字节中解出。块清单只在访问 ``info.chunks()``
    时按需再扫描一次。
    """
    path = os.fspath(path)
    try:
        file_size = os.path.getsize(path)
    except OSError as exc:
        raise WavError("FILE_UNREADABLE", f"无法读取上传的录音文件：{exc}") from exc

    h_full = hashlib.sha256()
    fmt_chunk: Optional[Chunk] = None
    data_chunk: Optional[Chunk] = None
    fmt_params: dict = {}
    chunk_count = 0

    with open(path, "rb") as f:
        head = _read_exact(
            f, 12, "BAD_MAGIC",
            "文件不足 12 字节，连 RIFF/WAVE 头部都不完整，不是有效的 WAV 录音。",
        )
        h_full.update(head)

        if head[:4] != RIFF_MAGIC:
            raise WavError(
                "NOT_RIFF_MAGIC",
                "魔数错误：文件开头 4 字节不是 “RIFF”，无法按 RIFF/WAVE 录音处理。"
                "请确认上传的是本流程接收的 16 位 PCM WAV 文件，而不是改名的其它文件。",
            )
        riff_size = struct.unpack_from("<I", head, 4)[0]
        if head[8:12] != WAVE_MAGIC:
            raise WavError(
                "NOT_WAVE_MAGIC",
                "魔数错误：“RIFF” 之后的格式标识不是 “WAVE”，不是 WAVE 录音文件。",
            )

        riff_end = 8 + riff_size
        if riff_end > file_size:
            raise WavError(
                "RIFF_OUT_OF_BOUNDS",
                f"块越界/文件截断：RIFF 长度字段声明录音应结束于偏移 {riff_end}（RIFF 长度 "
                f"{riff_size} 字节），但文件实际只有 {file_size} 字节。录音未传完整或头部长度被损坏，"
                "本次无法拆分。",
            )

        # 第一遍：复用已打开的句柄顺序扫描并计算 fmt/data 与整档摘要。
        for chunk in iter_wav_chunks(path, riff_end, h_full, fp=f):
            chunk_count = chunk.index
            if chunk.cid == FMT_ID:
                if fmt_chunk is not None:
                    raise WavError(
                        "MULTIPLE_FMT",
                        "发现多个 fmt 块：本流程要求 fmt 块恰好一块，请整理录音后再提交。",
                    )
                fmt_chunk = chunk
            elif chunk.cid == DATA_ID:
                if data_chunk is not None:
                    raise WavError(
                        "MULTIPLE_DATA",
                        "发现多个 data 块：本流程要求 data 块恰好一块，请先合并采样数据后再提交。",
                    )
                data_chunk = chunk

        if fmt_chunk is not None:
            size = fmt_chunk.size
            if size < 16:
                raise WavError(
                    "BAD_FMT",
                    f"fmt 块长度只有 {size} 字节，少于 16 字节 PCM 基础参数，无法识别录音格式。",
                )
            (
                audio_format,
                channels,
                sample_rate,
                byte_rate,
                block_align,
                bits_per_sample,
            ) = struct.unpack_from("<HHIIHH", fmt_chunk.fmt_prefix, 0)
            fmt_params = {
                "audio_format": audio_format,
                "channels": channels,
                "sample_rate": sample_rate,
                "byte_rate": byte_rate,
                "block_align": block_align,
                "bits_per_sample": bits_per_sample,
            }

        # RIFF 信封之后若有尾部杂散字节，也计入整档摘要并作为 TRAILER 记录保存，
        # 以保证重组结果与原档逐字节一致。
        trailing_len = file_size - riff_end
        if trailing_len > 0:
            remaining = trailing_len
            while remaining > 0:
                buf = f.read(min(BLOCK, remaining))
                if not buf:
                    break
                h_full.update(buf)
                remaining -= len(buf)

    return WavInfo(
        path=path,
        file_size=file_size,
        riff_size=riff_size,
        riff_end=riff_end,
        _chunk_iter=lambda: iter_wav_chunks(path, riff_end),
        _chunks=None,
        chunk_count_value=chunk_count,
        full_sha=h_full.digest(),
        trailing_len=trailing_len,
        fmt=fmt_chunk,
        data=data_chunk,
        fmt_params=fmt_params,
    )


def require_pcm16(info: WavInfo) -> None:
    p = info.fmt_params
    tag = p.get("audio_format")
    bits = p.get("bits_per_sample")
    if tag != 1:
        raise WavError(
            "UNSUPPORTED_FORMAT",
            f"仅接收 16 位线性 PCM（fmt 的 wFormatTag=1）；该录音的格式标记为 {tag}"
            "（0xFFFE 为 extensible、3 为 IEEE float 等），请先转成 16 位 PCM WAV。",
        )
    if bits != 16:
        raise WavError(
            "UNSUPPORTED_FORMAT",
            f"仅接收 16 位 PCM；该录音 fmt 声明位深为 {bits} 位，请转换为 16 位后再拆分。",
        )


# ---------------------------------------------------------------- 拆分

def _write_ref_record(a: BinaryIO, body_hash: "hashlib._Hash", kind: int) -> None:
    rec = RECORD_HEADER.pack(kind, 0, 0)
    a.write(rec)
    body_hash.update(rec)


def _write_raw_record(
    a: BinaryIO,
    body_hash: "hashlib._Hash",
    kind: int,
    src: BinaryIO,
    offset: int,
    length: int,
) -> None:
    rec = RECORD_HEADER.pack(kind, 0, length)
    a.write(rec)
    body_hash.update(rec)
    src.seek(offset)
    _copy_through(src, a, length, body_hash)


def _chunk_role(cid: bytes) -> str:
    table = {
        FMT_ID: "格式块 fmt",
        DATA_ID: "采样数据块 data",
        b"LIST": "列表块 LIST（通常含场记/信息）",
        b"INFO": "信息块 INFO",
        b"fact": "事实块 fact",
        b"JUNK": "填充块 JUNK",
        b"PADS": "填充块 PADS",
        b"EQPT": "设备备注块 EQPT",
        b"NOTE": "备注块 NOTE",
    }
    return table.get(cid, f"备注/自定义块 {cid.decode('latin-1', 'replace').strip()}")


def split_wav(
    src_path: str | os.PathLike,
    original_filename: str,
    jobs_dir: str | os.PathLike,
) -> dict:
    """拆分原档，在 ``jobs_dir/<job_id>/`` 下生成 preview.wav 与 archive.rarc。

    成功返回可直接序列化给网页的元信息字典；失败抛 :class:`WavError` 并清理目录。
    """
    info = analyze_wav(src_path)
    if info.fmt is None:
        raise WavError(
            "NO_FMT",
            "缺少 fmt 块：该 WAV 中没有 fmt 块，无法识别采样格式；本流程要求 fmt 与 data 各一块。",
        )
    if info.data is None:
        raise WavError(
            "NO_DATA",
            "缺少 data 块：该 WAV 中没有采样数据块；本流程要求 fmt 与 data 各一块。",
        )
    require_pcm16(info)

    fmt = info.fmt
    data = info.data
    params = info.fmt_params
    stem = sanitize_stem(original_filename)

    job_id = uuid.uuid4().hex
    job_dir = Path(jobs_dir) / job_id
    job_dir.mkdir(parents=True, exist_ok=False)
    preview_path = job_dir / "preview.wav"
    archive_path = job_dir / "archive.rarc"

    try:
        # ---- 试听 WAV：规范 RIFF/WAVE，仅 fmt + data，原始块字节原样复制 ----
        preview_riff_size = 4 + fmt.raw_len + data.raw_len
        with open(src_path, "rb") as s, open(preview_path, "wb") as out:
            out.write(RIFF_MAGIC)
            out.write(struct.pack("<I", preview_riff_size))
            out.write(WAVE_MAGIC)
            s.seek(fmt.offset)
            _copy_through(s, out, fmt.raw_len)
            s.seek(data.offset)
            _copy_through(s, out, data.raw_len)

        # ---- 留档容器：固定头占位 + 顺序记录 ----
        name_field = original_filename.encode("utf-8")[:MAX_NAME_BYTES].ljust(
            MAX_NAME_BYTES, b"\0"
        )
        record_count = info.chunk_count + (1 if info.trailing_len else 0)
        body_hash = hashlib.sha256()

        with open(archive_path, "wb") as a, open(src_path, "rb") as s:
            a.write(b"\0" * HEADER_SIZE)  # 头部最后回填
            # 逐块流式写记录；不依赖内存中的块清单，10 万级小场记也不会占内存。
            for ch in iter_wav_chunks(src_path, info.riff_end):
                if ch.cid == FMT_ID:
                    _write_ref_record(a, body_hash, KIND_FMT_REF)
                elif ch.cid == DATA_ID:
                    _write_ref_record(a, body_hash, KIND_DATA_REF)
                else:
                    _write_raw_record(
                        a, body_hash, KIND_RAW_CHUNK, s, ch.offset, ch.raw_len
                    )
            if info.trailing_len:
                _write_raw_record(
                    a,
                    body_hash,
                    KIND_TRAILER,
                    s,
                    info.riff_end,
                    info.trailing_len,
                )

            header = struct.pack(
                HEADER_FORMAT,
                ARCHIVE_MAGIC,
                ARCHIVE_VERSION,
                HEADER_SIZE,
                0,
                info.file_size,
                info.riff_size,
                fmt.size,
                data.size,
                params["audio_format"],
                params["channels"],
                params["sample_rate"],
                params["byte_rate"],
                params["block_align"],
                params["bits_per_sample"],
                fmt.raw_sha,
                data.raw_sha,
                info.full_sha,
                body_hash.digest(),
                record_count,
                name_field,
            )
            a.seek(0)
            a.write(header)

        duration = (
            data.size / params["byte_rate"] if params.get("byte_rate") else None
        )
        # 元信息中的块清单只用于网页展示：大档案（尤其是 10 万级逐条场记）
        # 不可能把全部块塞进 JSON；这里最多保留 CHUNK_LIST_LIMIT 条，其余以
        # 计数说明。留档文件本身始终按原顺序完整保存所有块。
        chunk_items = [
            {
                "index": ch.index,
                "id": ch.cid.decode("latin-1", "replace"),
                "size": ch.size,
                "raw_length": ch.raw_len,
                "role": _chunk_role(ch.cid),
                "is_notes": ch.cid not in (FMT_ID, DATA_ID),
            }
            for ch in itertools.islice(info.iter_chunks(), CHUNK_LIST_LIMIT)
        ]
        notes_chunk_count = info.chunk_count - int(fmt is not None) - int(
            data is not None
        )
        meta = {
            "job_id": job_id,
            "created_at": time.time(),
            "original_filename": original_filename,
            "stem": stem,
            "preview": {
                "file": "preview.wav",
                "download_name": f"{stem}-试听.wav",
                "size": preview_path.stat().st_size,
                "sha256": sha256_file(preview_path),
            },
            "archive": {
                "file": "archive.rarc",
                "download_name": f"{stem}-场记留档.rarc",
                "size": archive_path.stat().st_size,
                "sha256": sha256_file(archive_path),
            },
            "source": {
                "filename": original_filename,
                "size": info.file_size,
                "riff_size": info.riff_size,
                "sha256": info.full_sha.hex(),
            },
            "format": params,
            "duration_seconds": round(duration, 3) if duration is not None else None,
            "data_size": data.size,
            "trailing_bytes": info.trailing_len,
            "chunk_count": info.chunk_count,
            "chunks_truncated": info.chunk_count > len(chunk_items),
            "chunks": chunk_items,
            "notes_chunk_count": notes_chunk_count,
        }
        (job_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return meta
    except WavError:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise


# ---------------------------------------------------------------- 还原

@dataclass
class ArchiveRecord:
    kind: int
    blob_offset: Optional[int]  # RAW/TRAILER 记录内容在留档文件中的绝对偏移
    blob_len: int
    number: int = 0             # 第几条记录（1 起，便于错误定位）


def _unpack_header(raw: bytes) -> dict:
    values = struct.unpack(HEADER_FORMAT, raw)
    hdr = dict(zip(HEADER_FIELDS, values))
    hdr["original_name"] = (
        hdr["original_name"].rstrip(b"\0").decode("utf-8", "replace")
    )
    return hdr


def read_archive_header(archive_path: str | os.PathLike) -> dict:
    with open(archive_path, "rb") as f:
        raw = _read_exact(
            f,
            HEADER_SIZE,
            "ARCHIVE_CORRUPT",
            f"留档文件损坏：文件不足 {HEADER_SIZE} 字节，缺少完整的 RARC1 头部"
            "（可能被截断或不是留档文件）。",
        )
    hdr = _unpack_header(raw)
    if hdr["magic"] != ARCHIVE_MAGIC:
        raise WavError(
            "ARCHIVE_BAD_MAGIC",
            "魔数错误：留档文件开头不是 “RARCARC1”，它不是本流程拆分生成的留档文件"
            "（请确认选择的是下载得到的“场记留档 .rarc”，而不是试听 WAV 或其它文件）。",
        )
    if hdr["version"] != ARCHIVE_VERSION or hdr["header_size"] != HEADER_SIZE:
        raise WavError(
            "ARCHIVE_VERSION",
            f"留档文件版本/头部不受支持（version={hdr['version']}, "
            f"header_size={hdr['header_size']}），本服务仅支持 RARC1。",
        )
    return hdr


def iter_archive_records(
    archive_path: str | os.PathLike, hdr: dict
) -> Iterator[ArchiveRecord]:
    """顺序校验记录边界并重算记录区 SHA-256，逐条产出记录。

    记录逐条产出（调用方可立即消费），因此留档里有十几万条小场记时也不需要
    把整张记录表留在内存里。整段记录区在产出结束后统一做两项核对：
    记录数与头部一致、记录区 SHA-256 与头部一致。
    """
    arc_size = os.path.getsize(archive_path)
    body_hash = hashlib.sha256()
    pos = HEADER_SIZE
    count = 0

    with open(archive_path, "rb") as f:
        f.seek(HEADER_SIZE)
        while pos < arc_size:
            hdr_bytes = _read_exact(
                f,
                RECORD_HEADER_SIZE,
                "ARCHIVE_CORRUPT",
                f"留档文件损坏：第 {count + 1} 条记录的记录头不完整（偏移 {pos}），文件已截断。",
            )
            body_hash.update(hdr_bytes)
            kind, _flags, blob_len = RECORD_HEADER.unpack(hdr_bytes)
            pos += RECORD_HEADER_SIZE
            count += 1

            if kind not in (
                KIND_FMT_REF,
                KIND_DATA_REF,
                KIND_RAW_CHUNK,
                KIND_TRAILER,
            ):
                raise WavError(
                    "ARCHIVE_CORRUPT",
                    f"留档文件损坏：第 {count} 条记录类型标记未知（kind={kind}），文件内容异常。",
                )

            if kind in (KIND_FMT_REF, KIND_DATA_REF):
                if blob_len != 0:
                    raise WavError(
                        "ARCHIVE_CORRUPT",
                        f"留档文件损坏：第 {count} 条引用记录不应携带内容（声明 {blob_len} 字节）。",
                    )
                yield ArchiveRecord(kind, None, 0, count)
                continue

            if blob_len == 0:
                raise WavError(
                    "ARCHIVE_CORRUPT",
                    f"留档文件损坏：第 {count} 条块记录的长度为 0，无法还原备注块。",
                )
            if pos + blob_len > arc_size:
                raise WavError(
                    "ARCHIVE_RECORD_BOUNDS",
                    f"块越界/留档损坏：第 {count} 条记录声明的 {blob_len} 字节内容结束于偏移 "
                    f"{pos + blob_len}，超出留档文件边界（文件大小 {arc_size}）；留档已截断。",
                )
            _drain(f, blob_len, body_hash)
            yield ArchiveRecord(kind, pos, blob_len, count)
            pos += blob_len

    if count != hdr["record_count"]:
        raise WavError(
            "ARCHIVE_COUNT",
            f"留档文件损坏：实际记录数 {count} 与头部声明的 {hdr['record_count']} 不一致。",
        )
    if body_hash.digest() != hdr["sha_records"]:
        raise WavError(
            "ARCHIVE_RECORD_HASH",
            "留档文件损坏：记录区 SHA-256 校验不通过，内容可能被截断、篡改或在传输中损坏；"
            "本次无法还原，也不会提供下载。",
        )


def validate_archive_records(
    archive_path: str | os.PathLike, hdr: dict
) -> list[ArchiveRecord]:
    """校验并返回完整记录表（仅适合小留档的调试/测试用途）。"""
    return list(iter_archive_records(archive_path, hdr))


def _copy_ref_block(
    p: BinaryIO, o: BinaryIO, chunk: Chunk, out_hash: "hashlib._Hash"
) -> None:
    p.seek(chunk.offset)
    _copy_through(p, o, chunk.raw_len, out_hash)


def restore_files(
    preview_path: str | os.PathLike,
    archive_path: str | os.PathLike,
    out_dir: str | os.PathLike,
) -> tuple[str, str, dict]:
    """用试听 WAV + 留档容器重组原档，输出到 out_dir 下的临时 WAV。

    成功返回 ``(输出路径, 下载文件名主干, 校验信息)``；调用方负责发送并删除输出文件。
    任何校验失败都抛 :class:`WavError`，且不会留下成品文件。

    两条关键约束：
    - 记录表不整体驻留内存：记录区边校验边按序重组，支持 10 万级逐条场记；
    - 记录区校验若失败，绝不产生任何可下载成品（临时文件会被删除）。
    """
    hdr = read_archive_header(archive_path)

    # 先完整校验留档（魔数/版本/记录边界/记录区摘要），再检查试听件。
    # 这样即使试听件同时配错，网页也会先明确提示“留档损坏”，而不是被
    # 试听件错误掩盖；整段校验是流式的，不保留记录表。
    for _ in iter_archive_records(archive_path, hdr):
        pass

    preview = analyze_wav(preview_path)
    if preview.fmt is None or preview.data is None:
        raise WavError(
            "PREVIEW_STRUCTURE",
            "试听 WAV 结构不完整：必须包含一个 fmt 块和一个 data 块；"
            "请选择拆分时下载的“试听 WAV”。",
        )

    if preview.fmt.raw_sha != hdr["sha_fmt_raw"]:
        if preview.fmt.size != hdr["fmt_size"]:
            raise WavError(
                "PREVIEW_FMT_MISMATCH",
                f"试听 WAV 的 fmt 块长度（{preview.fmt.size} 字节）与留档记录"
                f"（{hdr['fmt_size']} 字节）不一致，两份文件不配套。",
            )
        raise WavError(
            "PREVIEW_FMT_MISMATCH",
            "试听 WAV 的 fmt 块与留档记录的 SHA-256 不一致：请使用同一次拆分得到的试听 WAV。",
        )

    if preview.data.raw_sha != hdr["sha_data_raw"]:
        if preview.data.size != hdr["data_size"]:
            raise WavError(
                "PREVIEW_DATA_SIZE_MISMATCH",
                f"试听件与留档不匹配：试听 WAV 的 data 长度为 {preview.data.size} 字节，"
                f"留档记录为 {hdr['data_size']} 字节，长度不同，无法逐字节还原。",
            )
        raise WavError(
            "PREVIEW_DATA_MISMATCH",
            f"试听件与留档不匹配：data 采样块的 SHA-256 不一致。两者采样长度相同"
            f"（均为 {hdr['data_size']} 字节），但采样内容不同——换成了另一段试听件。"
            "请传回与该留档同一次拆分下载的试听 WAV；本次没有可下载的还原成品。",
        )

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fd, out_path = tempfile.mkstemp(prefix="restored-", suffix=".wav", dir=out_dir)
    os.close(fd)

    out_hash = hashlib.sha256()
    record_count = 0
    fmt_refs = data_refs = 0
    try:
        with open(preview_path, "rb") as p, open(archive_path, "rb") as a, open(
            out_path, "wb"
        ) as o:
            riff_header = RIFF_MAGIC + struct.pack("<I", hdr["riff_size"]) + WAVE_MAGIC
            o.write(riff_header)
            out_hash.update(riff_header)

            # 记录区与重组同时进行：校验不通过时迭代器在此处抛错，
            # 半成品会落入下面的清理分支，绝不会被发送。
            for rec in iter_archive_records(archive_path, hdr):
                record_count = rec.number
                if rec.kind == KIND_FMT_REF:
                    fmt_refs += 1
                    _copy_ref_block(p, o, preview.fmt, out_hash)
                elif rec.kind == KIND_DATA_REF:
                    data_refs += 1
                    _copy_ref_block(p, o, preview.data, out_hash)
                else:
                    assert rec.blob_offset is not None
                    a.seek(rec.blob_offset)
                    _copy_through(a, o, rec.blob_len, out_hash)

        if fmt_refs != 1 or data_refs != 1:
            raise WavError(
                "ARCHIVE_CORRUPT",
                f"留档文件损坏：fmt/data 引用记录应各恰好一条，实际为 "
                f"fmt={fmt_refs}、data={data_refs}。",
            )

        actual_size = os.path.getsize(out_path)
        if (
            actual_size != hdr["original_size"]
            or out_hash.digest() != hdr["sha_original"]
        ):
            raise WavError(
                "RESTORE_INTEGRITY",
                "还原结果的大小或整档 SHA-256 与留档中保存的原档摘要不符；"
                "为保证逐字节还原，本次不提供下载。两份文件可能不配套或已损坏。",
            )
    except WavError:
        try:
            os.unlink(out_path)
        except OSError:
            pass
        raise
    except Exception:
        try:
            os.unlink(out_path)
        except OSError:
            pass
        raise

    stem = sanitize_stem(hdr.get("original_name") or "recording")
    info = {
        "size": actual_size,
        "sha256": out_hash.hexdigest(),
        "record_count": record_count,
        "original_name": hdr.get("original_name", ""),
    }
    return out_path, stem, info
