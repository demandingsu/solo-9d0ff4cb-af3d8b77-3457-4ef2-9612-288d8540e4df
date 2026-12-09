#!/usr/bin/env python3
"""生成仓库附带的录音档案样例（只依赖标准库）。

默认生成两套：

小型演练样例
- ``samples/field-notes-ok.wav``
    完好的 16 位 PCM WAV（44.1 kHz 单声道，约 2 秒），块顺序为
    ``RIFF/WAVE → LIST(INFO 场记) → fmt  → EQPT(设备备注) → data``。
- ``samples/field-notes-truncated.wav``
    由完好样例截断得到，RIFF 声明长度远大于实际文件，用于演示“块越界/截断”报错。
- ``samples/field-notes-ok.preview.wav`` / ``field-notes-ok.archive.rarc``
    用本项目 wavcore 对完好样例做一次真实拆分得到的成品对，
    网页“样例”面板可一键载入还原演练。

大型场记密集样例（本机生成，不随仓库提交）
- ``samples/dense-notes-300k-128m.wav``
    **30 万条短场记记录（LIST/INFO/ICMT）+ 恰好 128 MiB 采样 + 末尾一条 NOTE 块**。
- ``samples/dense-notes-300k-128m.preview.wav`` / ``.archive.rarc``
    对应的试听件与 RARC1 留档（留档约 6 MB，不含采样）。
- ``samples/dense-notes-300k-128m.preview-mismatch.wav``
    与试听件等长但采样内容不同的“配错试听件”。
- ``samples/dense-notes-300k-128m.archive-truncated.rarc``
    留档**末条记录**（末尾 NOTE 块）被截断。
- ``samples/dense-notes-300k-128m.archive-tampered.rarc``
    留档记录区被改动一个字节，记录区 SHA-256 校验失败。

用法：
    python3 samples/make_samples.py                 # 两套都生成
    python3 samples/make_samples.py --small-only    # 只生成小型样例
    python3 samples/make_samples.py --large-only    # 只生成大型样例（拉取/CI 可用）
    python3 samples/make_samples.py --force         # 覆盖已存在的大文件

脚本结束前会用本项目还原逻辑自检：每一对“试听件 + 留档”都必须逐字节
还原出原档，损坏/配错样例必须按预期报错。
"""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import struct
import sys
import tempfile
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import wavcore  # noqa: E402

SAMPLES = ROOT / "samples"

DENSE_STEM = "dense-notes-300k-128m"
DENSE_NOTES = 300_000
DENSE_DATA = 128 * 1024 * 1024  # 恰好 128 MiB 采样
DENSE_RATE = 48_000


def chunk(cid: bytes, payload: bytes) -> bytes:
    """构造一个 RIFF 块：4 字节 ID + u32 长度 + 载荷 + 奇数字节填充。"""
    pad = b"\0" if len(payload) & 1 else b""
    return cid + struct.pack("<I", len(payload)) + payload + pad


def info_subchunk(cid: str, text: str) -> bytes:
    return chunk(cid.encode("ascii"), text.encode("utf-8"))


def build_ok_wav() -> bytes:
    sample_rate = 44100
    seconds = 2.0
    n_frames = int(sample_rate * seconds)

    # 一段带简单旋律轮廓的 16 位单声道信号（确定性，便于比对）。
    melody = [440.0, 523.25, 587.33, 659.25, 587.33, 523.25]
    samples = bytearray()
    for i in range(n_frames):
        t = i / sample_rate
        note_idx = min(len(melody) - 1, int(t / (seconds / len(melody))))
        freq = melody[note_idx]
        # 每音段加轻微包络，整体淡入淡出，避免爆音。
        seg_t = t - note_idx * (seconds / len(melody))
        seg_len = seconds / len(melody)
        env = min(1.0, seg_t / 0.02, (seg_len - seg_t) / 0.05)
        env = max(0.0, env)
        fade = min(1.0, t / 0.05, (seconds - t) / 0.08)
        value = 0.32 * env * fade * math.sin(2 * math.pi * freq * t)
        # 叠加一点低频“环境”成分。
        value += 0.04 * math.sin(2 * math.pi * 110 * t)
        pcm = int(max(-1.0, min(1.0, value)) * 32767)
        samples += struct.pack("<h", pcm)

    data_payload = bytes(samples)

    # 场记：LIST/INFO 子块（UTF-8 文本，模拟馆内场记单）。
    info_payload = b"INFO"
    info_payload += info_subchunk("INAM", "北山垭口晨录 · 2026-06-12")
    info_payload += info_subchunk("IART", "录音员：林知夏（馆内档案员）")
    info_payload += info_subchunk(
        "ICMT",
        "场记：06:12 抵达北山垭口，无风；06:20 录制晨鸟合唱约 40 秒；"
        "06:40 巡山员经过并对话两句；07:05 转场至溪边。"
        "本件为送审听长录音的开场样段，完整长档另存馆内。",
    )
    info_payload += info_subchunk("ICOP", "北山声音档案 · 馆藏限内部审听")
    list_chunk = chunk(b"LIST", info_payload)

    # 设备备注：自定义 EQPT 块（RIFF 块 ID 必须为 4 字节；馆内设备台账信息）。
    equip_text = (
        "设备备注：录音机 Zoom F6（32bit 浮点备份关闭，输出 16bit/44.1kHz）；"
        "话筒 Sennheiser MKH 416 配 Rycote 防风笼；"
        "话放增益 -12 dB，限幅关闭；闪存卡 SanDisk Extreme 64G；"
        "现场温度 18℃、湿度 62%；电池为 freshly charged NP-F970 ×2。"
    )
    equip_chunk = chunk(b"EQPT", equip_text.encode("utf-8"))

    # 标准 16-bit PCM fmt 块（16 字节）。
    fmt_payload = struct.pack(
        "<HHIIHH",
        1,                # wFormatTag = PCM
        1,                # channels =  mono
        sample_rate,      # samples per second
        sample_rate * 2,  # byte rate = 88200
        2,                # block align
        16,               # bits per sample
    )
    fmt_chunk = chunk(b"fmt ", fmt_payload)
    data_chunk = chunk(b"data", data_payload)

    body = list_chunk + fmt_chunk + equip_chunk + data_chunk
    riff = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body
    return riff


# ---------------------------------------------------------------- 大型样例

def _dense_note_batch(start: int, count: int) -> bytes:
    """批量构造短场记块：LIST(INFO ICMT “CUE nnnnnn …”)。"""
    out = bytearray()
    for i in range(start, start + count):
        text = f"CUE {i:06d} 巡场记录 · 第 {i + 1} 条短场记".encode("utf-8")
        info = b"INFO" + chunk(b"ICMT", text)
        out += chunk(b"LIST", info)
    return bytes(out)


def _dense_data_block(n: int) -> bytes:
    """确定性的 16 位 PCM 采样内容（以 4 KiB 周期重复，流式写入）。"""
    pattern = bytes((i * 37 + (i >> 8)) & 0xFF for i in range(4096))
    return (pattern * ((n // len(pattern)) + 1))[:n]


def build_dense_wav(path: Path, notes: int = DENSE_NOTES, data_bytes: int = DENSE_DATA) -> str:
    """流式写含 ``notes`` 条短场记与恰好 ``data_bytes`` 采样的 WAV。

    返回整档 SHA-256。块顺序：300k 条 LIST 场记 → fmt → data → 末尾 NOTE 块。
    末尾 NOTE 块使留档的**末条记录**是普通原始块，截断它即可演示
    “末条记录截断”。RIFF 长度先写占位值，全部块写完后回填。
    """
    fmt_payload = struct.pack("<HHIIHH", 1, 1, DENSE_RATE, DENSE_RATE * 2, 2, 16)
    fmt_chunk = chunk(b"fmt ", fmt_payload)
    final_note = chunk(b"NOTE", "场记收尾：全天巡录结束，设备关机归档。".encode("utf-8"))
    data_header = b"data" + struct.pack("<I", data_bytes)

    written = 0

    def emit(buf: bytes) -> None:
        nonlocal written
        f.write(buf)
        written += len(buf)

    with open(path, "wb") as f:
        emit(b"RIFF" + b"\0\0\0\0" + b"WAVE")

        # 30 万条短场记，按批写入，避免逐条小写放大。
        batch = 2000
        i = 0
        while i < notes:
            n = min(batch, notes - i)
            emit(_dense_note_batch(i, n))
            i += n

        emit(fmt_chunk)
        emit(data_header)

        blk = _dense_data_block(1 << 20)
        left = data_bytes
        while left > 0:
            n = min(len(blk), left)
            emit(blk[:n])
            left -= n

        emit(final_note)

        body_len = written - 8
        f.seek(4)
        f.write(struct.pack("<I", body_len))

    final_size = 8 + body_len
    if path.stat().st_size != final_size:
        raise AssertionError(f"WAV 大小不符：写入 {path.stat().st_size}，应 {final_size}")
    return wavcore.sha256_file(path)


def _copy_flip_bytes(src: Path, dst: Path, flips: Iterable[tuple[int, int]]) -> None:
    """复制文件，并在指定绝对偏移处异或字节（用于造“等长不同内容”试听件）。"""
    flips = sorted(flips)
    fi = 0
    ignored = 0
    h = hashlib.sha256()
    with open(src, "rb") as s, open(dst, "wb") as d:
        pos = 0
        while True:
            buf = s.read(1 << 20)
            if not buf:
                break
            b = bytearray(buf)
            while fi < len(flips) and flips[fi][0] < pos:
                ignored += 1
                fi += 1
            while fi < len(flips) and flips[fi][0] < pos + len(b):
                off = flips[fi][0] - pos
                b[off] ^= flips[fi][1]
                fi += 1
            d.write(b)
            h.update(b)
            pos += len(buf)
    if ignored:
        raise AssertionError(f"有 {ignored} 个偏移不在文件范围内")


def _copy_truncate(src: Path, dst: Path, cut: int) -> None:
    size = src.stat().st_size
    with open(src, "rb") as s, open(dst, "wb") as d:
        left = size - cut
        while left > 0:
            buf = s.read(min(1 << 20, left))
            if not buf:
                break
            d.write(buf)
            left -= len(buf)


def _find_data_payload_offset(path: Path) -> int:
    """扫描 WAV 找到 data 块载荷起点（小样例/试听件用）。"""
    with open(path, "rb") as f:
        f.read(12)
        while True:
            hdr = f.read(8)
            if len(hdr) < 8:
                raise AssertionError("找不到 data 块")
            cid, size = hdr[:4], struct.unpack("<I", hdr[4:])[0]
            if cid == b"data":
                return f.tell()
            f.seek(size + (size & 1), 1)


def _build_small(force: bool) -> None:
    ok_path = SAMPLES / "field-notes-ok.wav"
    ok_bytes = build_ok_wav()
    ok_path.write_bytes(ok_bytes)
    print(f"[samples] 完好样例: {ok_path} ({len(ok_bytes)} 字节, sha256={hashlib.sha256(ok_bytes).hexdigest()[:16]}…)")

    # 截断样例：保留前 320 字节（落在 LIST 块内部），RIFF 长度字段仍为原值。
    trunc_path = SAMPLES / "field-notes-truncated.wav"
    trunc_path.write_bytes(ok_bytes[:320])
    print(f"[samples] 截断样例: {trunc_path} ({trunc_path.stat().st_size} 字节，原档 {len(ok_bytes)} 字节)")

    # 用真实拆分逻辑生成演练对，并自检还原。
    preview_dst = SAMPLES / "field-notes-ok.preview.wav"
    archive_dst = SAMPLES / "field-notes-ok.archive.rarc"

    with tempfile.TemporaryDirectory(prefix="sample-build-") as tmp:
        meta = wavcore.split_wav(ok_path, ok_path.name, Path(tmp))
        job_dir = Path(tmp) / meta["job_id"]
        preview_dst.write_bytes((job_dir / "preview.wav").read_bytes())
        archive_dst.write_bytes((job_dir / "archive.rarc").read_bytes())

        with tempfile.TemporaryDirectory(prefix="sample-restore-") as rtmp:
            out_path, stem, info = wavcore.restore_files(preview_dst, archive_dst, Path(rtmp))
            restored = Path(out_path).read_bytes()
            assert restored == ok_bytes, "样例对还原结果与完好样例不一致！"
            print(
                f"[samples] 演练对还原自检通过: {stem} ({info['size']} 字节, "
                f"sha256={info['sha256'][:16]}…)"
            )

    print(f"[samples] 试听件: {preview_dst} ({preview_dst.stat().st_size} 字节)")
    print(f"[samples] 留档件: {archive_dst} ({archive_dst.stat().st_size} 字节)")


def _build_large(force: bool) -> None:
    wav_path = SAMPLES / f"{DENSE_STEM}.wav"
    preview_path = SAMPLES / f"{DENSE_STEM}.preview.wav"
    archive_path = SAMPLES / f"{DENSE_STEM}.archive.rarc"

    if wav_path.exists() and not force:
        print(f"[samples] 大型样例已存在，跳过生成: {wav_path}（--force 可重建）")
    else:
        print(
            f"[samples] 正在生成大型样例：{DENSE_NOTES} 条短场记 + "
            f"{DENSE_DATA // (1024 * 1024)} MiB 采样 → {wav_path}"
        )
        sha = build_dense_wav(wav_path)
        print(f"[samples] 大型原档: {wav_path} ({wav_path.stat().st_size} 字节, sha256={sha[:16]}…)")

    # 真实拆分出试听件与留档。
    with tempfile.TemporaryDirectory(prefix="dense-split-") as tmp:
        meta = wavcore.split_wav(wav_path, wav_path.name, Path(tmp))
        job_dir = Path(tmp) / meta["job_id"]
        import shutil

        if not preview_path.exists() or force:
            shutil.copyfile(job_dir / "preview.wav", preview_path)
        if not archive_path.exists() or force:
            shutil.copyfile(job_dir / "archive.rarc", archive_path)
        print(
            f"[samples] 大型拆分成品: 试听 {preview_path.stat().st_size} 字节，"
            f"留档 {archive_path.stat().st_size} 字节（无采样）"
        )
        print(
            f"[samples] 拆分元信息: 块 {meta['chunk_count']} 个，"
            f"场记/备注块 {meta['notes_chunk_count']} 个，data {meta['data_size']} 字节"
        )

    # 等长但内容不同的试听件（在 data 载荷内改两个字节）。
    mismatch_path = SAMPLES / f"{DENSE_STEM}.preview-mismatch.wav"
    if not mismatch_path.exists() or force:
        payload = _find_data_payload_offset(preview_path)
        _copy_flip_bytes(
            preview_path,
            mismatch_path,
            [(payload + 1000, 0xFF), (payload + 2000, 0x01)],
        )
        print(f"[samples] 配错试听件: {mismatch_path} ({mismatch_path.stat().st_size} 字节)")

    # 留档末条记录（末尾 NOTE 块）截断：去掉最后 9 字节，块头仍在、内容不足。
    trunc_arc = SAMPLES / f"{DENSE_STEM}.archive-truncated.rarc"
    if not trunc_arc.exists() or force:
        _copy_truncate(archive_path, trunc_arc, 9)
        print(f"[samples] 末条记录截断的留档: {trunc_arc} ({trunc_arc.stat().st_size} 字节)")

    # 记录区校验失败：改动末条 NOTE 块内容中的 1 字节。
    tampered = SAMPLES / f"{DENSE_STEM}.archive-tampered.rarc"
    if not tampered.exists() or force:
        last_raw = _last_raw_record_offset(archive_path)
        _copy_flip_bytes(archive_path, tampered, [(last_raw + 20, 0x40)])
        print(f"[samples] 记录区被改的留档: {tampered} ({tampered.stat().st_size} 字节)")

    # 自检：正确配对逐字节还原；配错/损坏必须报错。
    with tempfile.TemporaryDirectory(prefix="dense-restore-") as rtmp:
        out_path, stem, info = wavcore.restore_files(preview_path, archive_path, Path(rtmp))
        orig = hashlib.sha256()
        with open(wav_path, "rb") as f:
            for blk in iter(lambda: f.read(1 << 20), b""):
                orig.update(blk)
        with open(out_path, "rb") as f:
            got = hashlib.sha256()
            for blk in iter(lambda: f.read(1 << 20), b""):
                got.update(blk)
        assert got.hexdigest() == orig.hexdigest(), "大型样例还原结果与原档不一致！"
        assert info["size"] == wav_path.stat().st_size
        print(
            f"[samples] 大型样例还原自检通过: {stem} ({info['size']} 字节, "
            f"sha256={info['sha256'][:16]}…)"
        )

    def expect(code: str, preview: Path, archive: Path, label: str) -> None:
        try:
            wavcore.restore_files(preview, archive, Path(rtmp))
        except wavcore.WavError as exc:
            assert exc.code == code, f"{label}: 期望 {code}，实际 {exc.code}"
            print(f"[samples] 自检 {label}: 预期 {code} ✓")
        else:
            raise AssertionError(f"{label}: 本应报 {code}，却还原成功")

    expect("PREVIEW_DATA_MISMATCH", mismatch_path, archive_path, "配错试听件")
    expect("ARCHIVE_RECORD_BOUNDS", preview_path, trunc_arc, "末条记录截断的留档")
    expect("ARCHIVE_RECORD_HASH", preview_path, tampered, "记录区被改的留档")
    # 留档损坏优先于试听件配错：即使试听件也配错，仍报留档损坏。
    expect("ARCHIVE_RECORD_BOUNDS", mismatch_path, trunc_arc, "留档截断 + 试听件配错")
    expect("ARCHIVE_RECORD_HASH", mismatch_path, tampered, "记录区损坏 + 试听件配错")


def _last_raw_record_offset(archive_path: Path) -> int:
    """返回留档最后一条记录的内容偏移。"""
    hdr = wavcore.read_archive_header(archive_path)
    last = None
    for rec in wavcore.iter_archive_records(archive_path, hdr):
        last = rec
    assert last is not None and last.blob_offset is not None
    return last.blob_offset


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成本项目附带的录音档案样例")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--small-only", action="store_true", help="只生成小型演练样例")
    group.add_argument("--large-only", action="store_true", help="只生成 30 万条场记 + 128 MiB 大型样例")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的大型样例文件")
    args = parser.parse_args(argv)

    SAMPLES.mkdir(parents=True, exist_ok=True)
    if not args.large_only:
        _build_small(args.force)
    if not args.small_only:
        _build_large(args.force)
    print("[samples] 全部样例生成完毕。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
