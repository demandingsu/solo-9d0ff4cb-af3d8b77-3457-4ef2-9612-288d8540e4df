#!/usr/bin/env python3
"""端到端自测：启动真实服务，跑通拆分/还原/错误矩阵，并测量场记密集大样例下的 RSS 增量。

用法：
    python3 tests/selftest.py            # 自动起服务、生成/使用大样例、测 RSS
    BASE_URL=http://127.0.0.1:8080 python3 tests/selftest.py --no-server
                                          # 针对已运行的服务跑功能用例（不测 RSS）
    python3 tests/selftest.py --skip-dense
                                          # 不跑 30 万条场记 + 128 MiB 大样例

大样例（30 万条短场记 + 128 MiB 采样）由 ``samples/make_samples.py`` 生成；
若尚未生成，本脚本会自动生成到 ``samples/``（与手工生成相同，受 .gitignore 忽略），
也可用 ``DENSE_SAMPLES_DIR`` 指向已有完整样例的目录。

依赖：系统有 curl（用于大文件上传，避免测试进程自身缓冲 128 MiB）。
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "tests" / "tmp" / f"selftest-{int(time.time())}"
SAMPLES = ROOT / "samples"

sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "samples"))

RSS_LIMIT_KB = 32 * 1024  # 题目要求：峰值 RSS 较空闲最多增加 32 MiB
DENSE_STEM = "dense-notes-300k-128m"


def log(msg: str) -> None:
    print(f"[selftest] {msg}", flush=True)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(base: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.2)
    raise RuntimeError(f"服务未就绪: {last}")


def rss_kb(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


class RssSampler:
    def __init__(self, pid: int, interval: float = 0.01):
        self.pid = pid
        self.interval = interval
        self.samples: list[int] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            v = rss_kb(self.pid)
            if v is not None:
                self.samples.append(v)
            self._stop.wait(self.interval)

    def __enter__(self) -> "RssSampler":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    @property
    def peak(self) -> int:
        return max(self.samples) if self.samples else 0


def curl(code_out: Path, *args: str, timeout: int = 300) -> int:
    cmd = [
        "curl", "-sS", "--http1.1", "-H", "Expect:",
        "-o", str(code_out), "-w", "%{http_code}",
        *args,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"curl 失败 ({proc.returncode}): {proc.stderr.strip()}")
    try:
        return int(proc.stdout.strip() or "0")
    except ValueError:
        raise RuntimeError(f"curl 未返回 HTTP 码: {proc.stdout!r} {proc.stderr!r}")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(1 << 20)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def tmp_files_count(tmp_dir: Path) -> int:
    try:
        return sum(1 for _ in tmp_dir.iterdir())
    except OSError:
        return 0


def check(cond: bool, msg: str, failures: list[str]) -> None:
    if cond:
        log(f"PASS  {msg}")
    else:
        log(f"FAIL  {msg}")
        failures.append(msg)


def ensure_dense_samples(failures: list[str]) -> Path | None:
    """返回包含全部大样例的目录；缺失且未要求跳过时生成到 samples/。"""
    env_dir = os.environ.get("DENSE_SAMPLES_DIR")
    wanted = [f"{DENSE_STEM}.wav", f"{DENSE_STEM}.archive.rarc",
              f"{DENSE_STEM}.preview.wav", f"{DENSE_STEM}.preview-mismatch.wav",
              f"{DENSE_STEM}.archive-truncated.rarc", f"{DENSE_STEM}.archive-tampered.rarc"]
    candidates = ([Path(env_dir)] if env_dir else []) + [SAMPLES]
    for d in candidates:
        if all((d / name).is_file() for name in wanted):
            return d
    if "--skip-dense" in sys.argv:
        return None
    log("仓库内没有完整的大型样例，生成到 samples/（约 30–60 秒）…")
    import make_samples  # type: ignore

    try:
        make_samples._build_large(False)
    except (AssertionError, OSError, RuntimeError) as exc:
        check(False, f"大型样例生成失败: {exc}", failures)
        return None
    if all((SAMPLES / name).is_file() for name in wanted):
        return SAMPLES
    check(False, "大型样例生成后仍不完整", failures)
    return None


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    server_proc: subprocess.Popen | None = None
    base = os.environ.get("BASE_URL", "").rstrip("/")
    spawn = "--no-server" not in sys.argv and not base

    port = free_port() if spawn else None
    if spawn:
        var_dir = WORK / "var"
        var_dir.mkdir(exist_ok=True)
        (var_dir / "tmp").mkdir(exist_ok=True)
        env = os.environ.copy()
        env.update(
            {
                "HOST": "127.0.0.1",
                "PORT": str(port),
                "APP_VAR_DIR": str(var_dir),
                "MAX_UPLOAD_BYTES": str(512 * 1024 * 1024),
            }
        )
        log_path = WORK / "server.log"
        log_f = open(log_path, "wb")
        server_proc = subprocess.Popen(
            [sys.executable, "-I", str(ROOT / "app" / "server.py")],
            env=env, stdout=log_f, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        base = f"http://127.0.0.1:{port}"
        log(f"启动服务 pid={server_proc.pid} base={base}")
        wait_health(base)
        time.sleep(0.5)
        idle_samples = [rss_kb(server_proc.pid) for _ in range(5)]
        idle_kb = max(v for v in idle_samples if v is not None)
        log(f"空闲 RSS ≈ {idle_kb / 1024:.1f} MiB（/proc VmRSS）")
    else:
        wait_health(base)
        idle_kb = 0
        log(f"针对已有服务 {base} 跑功能用例（不测量 RSS）")

    dense_dir = ensure_dense_samples(failures)
    dense_ready = dense_dir is not None
    tmp_dir = (WORK / "var" / "tmp") if spawn else None

    try:
        # ---------- 页面与静态资源 ----------
        with urllib.request.urlopen(base + "/", timeout=10) as r:
            page = r.read().decode("utf-8")
        check(r.status == 200 and "拆分归档" in page and "还原原档" in page,
              "首页包含中文操作界面", failures)
        for path in ("/app.js", "/styles.css", "/healthz", "/api/samples"):
            with urllib.request.urlopen(base + path, timeout=10) as r:
                check(r.status == 200, f"GET {path} -> 200", failures)

        # ---------- 仓库小样例：完好样例拆分 + 还原 ----------
        ok_wav = SAMPLES / "field-notes-ok.wav"
        split_json = WORK / "ok-split.json"
        code = curl(split_json, "-X", "POST", base + "/api/split",
                    "-F", f"wav=@{ok_wav}")
        check(code == 200, f"完好样例拆分 HTTP 200（实际 {code}）", failures)
        meta = json.loads(split_json.read_text(encoding="utf-8"))
        check(meta.get("ok") is True and meta["job"]["notes_chunk_count"] == 2,
              "拆分元信息识别出 LIST 场记与 EQPT 设备备注两块", failures)
        job_id = meta["job"]["job_id"]
        prev = WORK / "ok-preview.wav"
        arc = WORK / "ok-archive.rarc"
        code = curl(prev, f"{base}/api/jobs/{job_id}/download/preview")
        check(code == 200 and prev.stat().st_size == meta["job"]["preview"]["size"],
              "试听 WAV 下载完整", failures)
        code = curl(arc, f"{base}/api/jobs/{job_id}/download/archive")
        check(code == 200 and arc.stat().st_size == meta["job"]["archive"]["size"],
              "留档文件下载完整", failures)
        # 试听件只含 fmt+data
        prev_bytes = prev.read_bytes()
        ids = []
        off = 12
        riff_end = 8 + int.from_bytes(prev_bytes[4:8], "little")
        while off < riff_end:
            ids.append(prev_bytes[off:off + 4])
            size = int.from_bytes(prev_bytes[off + 4:off + 8], "little")
            off += 8 + size + (size & 1)
        check(ids == [b"fmt ", b"data"], f"试听 WAV 仅含 fmt/data（实际 {ids}）", failures)
        check(arc.read_bytes()[:8] == b"RARCARC1", "留档文件魔数正确", failures)
        check(meta["job"]["archive"]["size"] < 4096,
              f"留档文件不含采样、体积极小（{meta['job']['archive']['size']} B）", failures)

        restored = WORK / "ok-restored.wav"
        hdr = WORK / "ok-restore.hdr"
        code = curl(restored, "-D", str(hdr), "-X", "POST", base + "/api/restore",
                    "-F", f"preview=@{prev}", "-F", f"archive=@{arc}")
        check(code == 200, f"样例对还原 HTTP 200（实际 {code}）", failures)
        check(sha256_file(restored) == sha256_file(ok_wav),
              "样例还原与原档 SHA-256 逐字节一致", failures)
        check("filename*=UTF-8''" in hdr.read_text(errors="replace"),
              "还原下载带 UTF-8 中文文件名", failures)

        # ---------- 错误矩阵 ----------
        def expect_error(name: str, out: Path, *curl_args: str, code_expected: str,
                         cleanup_before: int | None = None) -> None:
            code = curl(out, *curl_args)
            try:
                data = json.loads(out.read_text(encoding="utf-8"))
                got = data.get("error", {}).get("code")
                msg = data.get("error", {}).get("message", "")
            except Exception:  # noqa: BLE001
                got, msg = None, out.read_text(errors="replace")[:200]
            check(code == 400 and got == code_expected,
                  f"{name}: HTTP400 + {code_expected}（实际 HTTP {code}/{got}）", failures)
            check(bool(msg) and ("魔数" in msg or "越界" in msg or "损坏" in msg
                                 or "不匹配" in msg or "缺少" in msg or "不一致" in msg),
                  f"{name}: 网页可展示中文原因", failures)
            check(not (out.read_bytes().startswith(b"RIFF")), f"{name}: 无 WAV 成品", failures)
            if cleanup_before is not None and tmp_dir is not None:
                check(tmp_files_count(tmp_dir) == cleanup_before,
                      f"{name}: 失败后临时文件已清理", failures)

        baseline = tmp_files_count(tmp_dir) if tmp_dir is not None else None

        bad_magic = WORK / "bad-magic.wav"
        bad_magic.write_bytes(b"NOT A RIFF WAV" * 30)
        expect_error("魔数错误", WORK / "e-magic.json",
                     "-X", "POST", base + "/api/split", "-F", f"wav=@{bad_magic}",
                     code_expected="NOT_RIFF_MAGIC")

        oob = WORK / "oob.wav"
        oob_bytes = bytearray((SAMPLES / "field-notes-ok.wav").read_bytes()[:200])
        oob_bytes[4:8] = (0xFFFFFFFF).to_bytes(4, "little")
        oob.write_bytes(oob_bytes)
        expect_error("块越界", WORK / "e-oob.json",
                     "-X", "POST", base + "/api/split", "-F", f"wav=@{oob}",
                     code_expected="RIFF_OUT_OF_BOUNDS")

        expect_error("截断样例", WORK / "e-trunc.json",
                     "-X", "POST", base + "/api/split",
                     "-F", f"wav=@{SAMPLES / 'field-notes-truncated.wav'}",
                     code_expected="RIFF_OUT_OF_BOUNDS")

        # 等长但内容不同的试听件
        mismatch = WORK / "preview-mismatch.wav"
        mb = bytearray(prev.read_bytes())
        di = mb.find(b"data")
        pay = di + 8
        mb[pay + 100] ^= 0xFF
        mb[pay + 200] ^= 0x01
        mismatch.write_bytes(mb)
        expect_error("等长不同内容试听件", WORK / "e-mismatch.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{mismatch}", "-F", f"archive=@{arc}",
                     code_expected="PREVIEW_DATA_MISMATCH", cleanup_before=baseline)

        corrupt = WORK / "arc-corrupt.rarc"
        cb = bytearray(arc.read_bytes())
        cb[400] ^= 0xFF
        corrupt.write_bytes(cb)
        expect_error("留档损坏(摘要)", WORK / "e-arc-hash.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{prev}", "-F", f"archive=@{corrupt}",
                     code_expected="ARCHIVE_RECORD_HASH", cleanup_before=baseline)

        trunc_arc = WORK / "arc-trunc.rarc"
        trunc_arc.write_bytes(arc.read_bytes()[:200])
        expect_error("留档截断(头部)", WORK / "e-arc-trunc.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{prev}", "-F", f"archive=@{trunc_arc}",
                     code_expected="ARCHIVE_CORRUPT", cleanup_before=baseline)

        bad_arc = WORK / "arc-badmagic.rarc"
        bad_arc.write_bytes(b"RARCWRONG" + b"\0" * 500)
        expect_error("留档魔数错误", WORK / "e-arc-magic.json",
                     "-X", "POST", base + "/api/restore",
                     "-F", f"preview=@{prev}", "-F", f"archive=@{bad_arc}",
                     code_expected="ARCHIVE_BAD_MAGIC", cleanup_before=baseline)

        # ---------- 场记密集大样例：拆分/还原/RSS/损坏优先 ----------
        if dense_ready and dense_dir is not None:
            d_stem = dense_dir / DENSE_STEM
            big_wav = Path(str(d_stem) + ".wav")
            big_prev = Path(str(d_stem) + ".preview.wav")
            big_arc = Path(str(d_stem) + ".archive.rarc")
            mismatch_path = Path(str(d_stem) + ".preview-mismatch.wav")
            trunc_arc_path = Path(str(d_stem) + ".archive-truncated.rarc")
            tampered_path = Path(str(d_stem) + ".archive-tampered.rarc")
            orig_sha = sha256_file(big_wav)
            log(f"大型原档 {big_wav.name}: {big_wav.stat().st_size} 字节，data=128 MiB，场记 30 万条")

            if spawn and server_proc is not None:
                # 网页拆分路径也应把块清单控制在小体积。
                big_split_json = WORK / "dense-split.json"
                with RssSampler(server_proc.pid) as samp:
                    code = curl(big_split_json, "-X", "POST", base + "/api/split",
                                "-F", f"wav=@{big_wav}", timeout=600)
                split_peak = samp.peak
                check(code == 200, f"大型样例拆分 HTTP 200（实际 {code}）", failures)
                dm = json.loads(big_split_json.read_text(encoding="utf-8"))["job"]
                check(dm["chunk_count"] >= 300_000,
                      f"拆分识别出 ≥30 万块（实际 {dm['chunk_count']}）", failures)
                check(dm["chunk_count"] >= 300_000 and dm["notes_chunk_count"] >= 300_000,
                      "拆分识别出 30 万条场记/备注块", failures)
                check(dm["archive"]["size"] > 0 and dm["archive"]["size"] < 64 * 1024 * 1024,
                      f"大型留档不含采样、体积可控（{dm['archive']['size']} B）", failures)
                log(f"大型拆分峰值 RSS={split_peak / 1024:.1f} MiB，"
                    f"较空闲 +{(split_peak - idle_kb) / 1024:.1f} MiB")

                # 用网页拆分产物也还原一次（验证交付流程一致）。
                dprev = WORK / "dense-web-preview.wav"
                darc = WORK / "dense-web-archive.rarc"
                curl(dprev, f"{base}/api/jobs/{dm['job_id']}/download/preview", timeout=600)
                curl(darc, f"{base}/api/jobs/{dm['job_id']}/download/archive", timeout=600)
                drestored = WORK / "dense-web-restored.wav"
                code = curl(drestored, "-X", "POST", base + "/api/restore",
                            "-F", f"preview=@{dprev}", "-F", f"archive=@{darc}", timeout=600)
                check(code == 200, f"网页拆分产物还原 HTTP 200（实际 {code}）", failures)
                check(sha256_file(drestored) == orig_sha,
                      "网页拆分产物还原逐字节一致", failures)

                # 核心指标：单次还原这组样例，服务峰值 RSS 增量 ≤ 32 MiB。
                big_restored = WORK / "dense-restored.wav"
                with RssSampler(server_proc.pid) as samp:
                    code = curl(big_restored, "-D", str(WORK / "dense-restore.hdr"),
                                "-X", "POST", base + "/api/restore",
                                "-F", f"preview=@{big_prev}",
                                "-F", f"archive=@{big_arc}", timeout=600)
                restore_peak = samp.peak
                check(code == 200, f"大型样例还原 HTTP 200（实际 {code}）", failures)
                delta_restore = restore_peak - idle_kb
                log(f"大型样例还原峰值 RSS={restore_peak / 1024:.1f} MiB，"
                    f"较空闲 +{delta_restore / 1024:.1f} MiB（阈值 32 MiB）")
                check(sha256_file(big_restored) == orig_sha,
                      "大型样例还原结果与原档 SHA-256 一致（逐字节）", failures)
                check(big_restored.stat().st_size == big_wav.stat().st_size,
                      "大型样例还原文件大小一致", failures)
                check(delta_restore <= RSS_LIMIT_KB,
                      f"单次还原大型样例 RSS 增量 ≤ 32 MiB（实测 +{delta_restore / 1024:.1f} MiB）",
                      failures)
            else:
                log("未由本脚本启动服务，跳过大型样例 RSS 测量")

            if spawn and server_proc is not None and tmp_dir is not None:
                baseline_big = tmp_files_count(tmp_dir)
                # 配错试听件（等长不同内容）
                if mismatch_path.is_file():
                    expect_error("大型：配错试听件", WORK / "e-dense-mismatch.json",
                                 "-X", "POST", base + "/api/restore",
                                 "-F", f"preview=@{mismatch_path}", "-F", f"archive=@{big_arc}",
                                 code_expected="PREVIEW_DATA_MISMATCH",
                                 cleanup_before=baseline_big)
                # 留档末条记录截断
                if trunc_arc_path.is_file():
                    expect_error("大型：留档末条记录截断", WORK / "e-dense-arc-trunc.json",
                                 "-X", "POST", base + "/api/restore",
                                 "-F", f"preview=@{big_prev}", "-F", f"archive=@{trunc_arc_path}",
                                 code_expected="ARCHIVE_RECORD_BOUNDS",
                                 cleanup_before=baseline_big)
                    # 即使试听件也配错，仍须说明留档损坏
                    if mismatch_path.is_file():
                        expect_error("大型：留档截断 + 试听件配错",
                                     WORK / "e-dense-arc-trunc-mismatch.json",
                                     "-X", "POST", base + "/api/restore",
                                     "-F", f"preview=@{mismatch_path}",
                                     "-F", f"archive=@{trunc_arc_path}",
                                     code_expected="ARCHIVE_RECORD_BOUNDS",
                                     cleanup_before=baseline_big)
                # 记录区校验失败
                if tampered_path.is_file():
                    expect_error("大型：记录区校验失败", WORK / "e-dense-arc-tamper.json",
                                 "-X", "POST", base + "/api/restore",
                                 "-F", f"preview=@{big_prev}", "-F", f"archive=@{tampered_path}",
                                 code_expected="ARCHIVE_RECORD_HASH",
                                 cleanup_before=baseline_big)
                    if mismatch_path.is_file():
                        expect_error("大型：记录区损坏 + 试听件配错",
                                     WORK / "e-dense-arc-tamper-mismatch.json",
                                     "-X", "POST", base + "/api/restore",
                                     "-F", f"preview=@{mismatch_path}",
                                     "-F", f"archive=@{tampered_path}",
                                     code_expected="ARCHIVE_RECORD_HASH",
                                     cleanup_before=baseline_big)

            hwm = rss_kb(server_proc.pid) if server_proc is not None else None
            if hwm:
                log(f"请求后当前 VmRSS={hwm / 1024:.1f} MiB；服务日志见 {WORK / 'server.log'}")

    finally:
        if server_proc is not None:
            server_proc.send_signal(signal.SIGTERM)
            try:
                server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_proc.kill()
            log_f.close()

    print()
    if failures:
        log(f"共 {len(failures)} 项失败：")
        for m in failures:
            print("  -", m)
        return 1
    log("全部自测通过 ✅")
    log(f"工作目录（含大样例夹具，可手动删除）：{WORK}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
