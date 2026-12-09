# 录音档案 · 试听拆分与逐字节还原网页

录音档案员把长录音送去审听：**试听 WAV 只含 `fmt ` 与 `data` 两块**，可以外发；
**场记（LIST/INFO 等）与设备备注（自定义块）保留在馆内的留档文件中，不含任何采样数据**。
把“试听 WAV + 留档文件”两份传回网页，校验通过后即可**逐字节还原原档**。
换成内容不同的试听件时，即使采样等长也会因 SHA-256 不一致而报错；魔数错误、
块越界、留档损坏都会给出中文原因，且当次没有任何成品可下载。

- 纯 Python 标准库实现，**零第三方依赖**；原生 HTML/CSS/JS 中文界面。
- 全流式分块处理（256 KiB 块），上传与产物均落盘，且**块清单与留档记录表都不
  整体驻留内存**：实测 30 万条短场记 + 128 MiB 采样，单次还原服务进程峰值 RSS
  较空闲仅增加约 **2.6 MiB**（限额 32 MiB）。
- 提供完好与截断的场记样例，以及一套可直接演练还原的拆分成品；另可用脚本在
  本机生成“30 万条短场记 + 128 MiB 采样”的大样例及配错/损坏演练件。
- 支持 Docker Compose 一键启动。

## 工作流

```
原档 field-notes-ok.wav                拆分
RIFF/WAVE
 ├─ LIST(INFO 场记)      ──┐
 ├─ fmt  (16bit PCM)      │      ┌──────────────────────────┐
 ├─ EQPT (设备备注)       ├──►   │ 试听 WAV（仅 fmt+data）    │ ──► 送审听
 └─ data (采样)           ┘      └──────────────────────────┘
                                 ┌──────────────────────────┐
                                 │ 留档 .rarc（RARC1，无采样）│ ──► 馆内留存
                                 │ 按原顺序保存 LIST/EQPT…    │
                                 └──────────────────────────┘
        传回 试听 WAV + 留档 .rarc ──► 校验魔数/边界/四重摘要 ──► 逐字节还原原档
```

## 快速启动

### 方式一：Docker Compose（推荐）

```bash
docker compose up --build -d
# 浏览器打开 http://localhost:8080
docker compose logs -f        # 看日志
docker compose down           # 停止（数据卷 archive-data 保留）
```

宿主机端口可用 `WEB_PORT` 覆盖，例如 `WEB_PORT=9090 docker compose up --build -d`。
容器内服务监听 `0.0.0.0:8080`，任务产物与临时文件放在命名卷 `/data`。
镜像基于 `python:3.12-slim`，无需联网安装任何 pip 包。

### 方式二：本地直接运行（Python 3.11+）

```bash
python3 -I app/server.py
# 或指定端口/数据目录
PORT=8080 HOST=0.0.0.0 APP_VAR_DIR=./var python3 -I app/server.py
```

### 生成场记密集大样例（可选）

```bash
python3 -I samples/make_samples.py --large-only   # 30 万条短场记 + 128 MiB 采样
python3 -I samples/make_samples.py               # 连同小型样例一起生成
```

生成约需 30–60 秒，产物位于 `samples/`（大样例约 148 MiB 原档 + 128 MiB 试听
件 + 22 MiB 留档，均已在 `.gitignore` 中排除）。网页“样例”页会自动列出这些
文件，可一键载入还原、配错试听件、留档末条截断、记录区被改等演练。

打开 <http://localhost:8080>。

## 网页操作

- **① 拆分归档**：选择一个 `fmt ` 与 `data` 各一块的 16 位 PCM RIFF/WAVE
  （可夹带 `LIST/INFO` 场记、`EQPT` 设备备注等任意其它块），提交后页面展示
  块清单、格式参数、时长与摘要，并给出两张下载卡片：
  - `*-试听.wav`：规范 RIFF/WAVE，仅含 `fmt ` + `data`，两块原始字节与原档一致；
  - `*-场记留档.rarc`：RARC1 容器，**不含采样**，保存其余全部块与结构摘要。
- **② 还原原档**：分别选择同一次拆分得到的试听 WAV 与 `.rarc` 留档，提交后
  服务端校验并重组，成功时自动下载 `*-还原.wav`（响应头带整档 SHA-256）。
- **样例与错误说明**页提供样例下载与“一键载入”，并列出各类错误的含义；
  若已生成场记密集大样例，还会列出“配错试听件 / 留档末条截断 / 记录区被改”
  的演练件。留档损坏时（即使试听件也配错）页面会优先说明“留档文件损坏”。

> 也可以用仓库自带的演练对 `samples/field-notes-ok.preview.wav` 与
> `samples/field-notes-ok.archive.rarc` 直接体验还原。

## HTTP API

所有请求/响应均为 UTF-8；错误响应统一为
`{"ok": false, "error": {"code": "...", "message": "中文原因"}}`，HTTP 状态为 4xx。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /` | 中文网页 |
| `GET /healthz` | 健康检查 `{"ok":true,...}` |
| `GET /api/samples` | 样例文件清单 |
| `GET /samples/<name>` | 下载 `samples/` 内样例 |
| `POST /api/split`（别名 `POST /split`） | multipart 字段 `wav=<WAV>`（也接受 `file`；或自动识别唯一 RIFF 文件）。返回 `{ok:true, job:{...}}`，含 `job_id`、两份成品的文件名/大小/SHA-256、块清单 |
| `GET /api/jobs/<job_id>` | 查询某次拆分元信息 |
| `GET /api/jobs/<job_id>/download/preview` | 下载试听 WAV（`Content-Disposition` 带 UTF-8 文件名） |
| `GET /api/jobs/<job_id>/download/archive` | 下载 RARC1 留档 |
| `POST /api/restore`（别名 `POST /restore`） | multipart 字段 `preview=<试听WAV>`、`archive=<留档>`；字段名/顺序不限，按魔数自动分类。成功直接流式返回还原 WAV（`X-Restore-Size`、`X-Restore-Sha256`）；失败返回 4xx JSON |

命令行示例：

```bash
# 拆分
curl -F "wav=@samples/field-notes-ok.wav" http://localhost:8080/api/split
# 下载两份成品（用上一步返回的 job_id）
curl -OJ http://localhost:8080/api/jobs/<job_id>/download/preview
curl -OJ http://localhost:8080/api/jobs/<job_id>/download/archive
# 还原（输出与原档逐字节相同）
curl -F "preview=@field-notes-ok-试听.wav" \
     -F "archive=@field-notes-ok-场记留档.rarc" \
     -o restored.wav http://localhost:8080/api/restore
sha256sum restored.wav samples/field-notes-ok.wav   # 应完全一致
```

## RARC1 留档格式（`*.rarc`）

小端序，结构如下（实现见 `app/wavcore.py`）：

- **312 字节固定头**：8 字节魔数 `RARCARC1`、版本=1、头部长度、原档大小、
  RIFF 长度、`fmt`/`data` 长度、PCM 参数（格式标记/声道/采样率/字节率/
  块对齐/位深）、四个 SHA-256（`fmt` 原始块、`data` 原始块、**整档原文件**、
  记录区）、记录数、128 字节 UTF-8 原文件名。
- **顺序记录区**，每条记录 = 6 字节头（`u8 kind, u8 flags, u32 blob_len`）+ 可选内容：
  - `kind=1 FMT_REF` / `kind=2 DATA_REF`：引用记录，**不携带字节**，
    还原时从试听 WAV 中取出对应的整条原始块（含块头与填充）；
  - `kind=3 RAW_CHUNK`：原档中除 `fmt `、`data` 外的每个块，按原顺序整条
    原样保存（块 ID、长度字段、载荷、奇数字节填充都在）；
  - `kind=4 TRAILER`：RIFF 信封之外的尾部字节（若有），保证任意原档可逐字节重组。
- 记录区整体有 SHA-256，头部之外的任何截断/篡改都会在还原时被发现；
  逐条场记就是逐条 `RAW_CHUNK`，30 万条短场记也只占块头与文本，不含采样。

还原时**先完整校验留档**魔数/版本/记录边界/记录区摘要，再解析试听 WAV 的魔数与
块边界，比对 `fmt`/`data` 原始块摘要（因此**等长但内容不同的试听件必然被拒**）。
因为留档校验在前，**末条记录截断或记录区校验失败时，即使试听件也配错，网页仍会
说明“留档文件损坏”**，不会被试听件的错误掩盖。随后按记录顺序流式重组并计算整档
SHA-256，与头部保存的原档摘要一致才发送下载。
重组先写临时文件并完成校验，任何失败都会删除当次临时文件与上传分段，
**当次绝不产生可下载成品**。

## 错误码（网页会显示对应中文原因）

| code | 触发情形 |
| --- | --- |
| `NOT_RIFF_MAGIC` / `NOT_WAVE_MAGIC` / `BAD_MAGIC` | 上传文件魔数不是 RIFF / WAVE / 头部不完整 |
| `RIFF_OUT_OF_BOUNDS` / `CHUNK_OUT_OF_BOUNDS` | RIFF 或块声明长度超出文件/RIFF 范围（截断或长度字段损坏） |
| `NO_FMT` / `NO_DATA` / `MULTIPLE_FMT` / `MULTIPLE_DATA` | fmt/data 缺失或不止一块 |
| `BAD_FMT` / `UNSUPPORTED_FORMAT` | fmt 过短或不是 16 位线性 PCM（wFormatTag=1、bits=16） |
| `ARCHIVE_BAD_MAGIC` / `ARCHIVE_VERSION` | 留档不是 RARC1 或版本不支持 |
| `ARCHIVE_CORRUPT` / `ARCHIVE_RECORD_BOUNDS` / `ARCHIVE_COUNT` / `ARCHIVE_RECORD_HASH` | 留档头部/记录截断（含末条记录）、越界、数量不符或摘要不符（损坏/篡改）；这类错误优先于试听件配错 |
| `PREVIEW_STRUCTURE` / `PREVIEW_FMT_MISMATCH` | 试听 WAV 结构或 fmt 块不配套 |
| `PREVIEW_DATA_SIZE_MISMATCH` | 试听 data 长度与留档记录不同 |
| `PREVIEW_DATA_MISMATCH` | **data 摘要不一致：等长但采样内容不同（换了试听件）** |
| `RESTORE_INTEGRITY` | 重组结果整档摘要不符（防御性，正常不会出现） |
| `UPLOAD_FIELD_MISSING` / `PREVIEW_MISSING` / `ARCHIVE_MISSING` | 缺少上传文件或其中一份 |
| `MULTIPART_ERROR` / `FILE_TOO_LARGE` | 请求体格式错误或超过大小上限（默认 512 MiB，`MAX_UPLOAD_BYTES` 可调） |

## 内存与流式设计

- multipart 解析器按 64 KiB 滚动扫描边界，文件分段落盘到 `var/tmp`，不在内存累积；
  对 `BufferedReader` 使用 `read1()` 语义，避免 `read(n)` 为凑满 n 而在
  keep-alive 尾部阻塞。
- WAV 解析、留档记录校验、重组与复制一律 256 KiB 小块；SHA-256 增量更新；
  下载用分块写并处理短写。
- **块清单不常驻内存**：`analyze_wav` 扫描时不保留每块对象，需要清单时再流式
  扫描；拆分元信息最多内联 1000 条块描述（其余只报总数），避免 30 万条场记
  撑爆 JSON 与内存。
- **留档记录表不常驻内存**：`iter_archive_records` 边校验边逐条产出，还原时
  按序流式重组，10 万级小记录也不会整体进内存。
- 拆分产物写 `var/jobs/<job_id>/`，还原结果写 `var/tmp/restored-*.wav`，
  发送后立即删除；上传分段请求结束即清理。
- 自测 `tests/selftest.py` 使用“30 万条短场记 + 128 MiB 采样”的样例，
  用 `/proc/<pid>/status` 以 10 ms 粒度采样服务进程 RSS：
  实测空闲 ≈ 23 MiB，还原峰值仅增加约 2.6 MiB（阈值 32 MiB），
  且还原文件 SHA-256 与原档逐字节一致；失败场景断言临时文件清零。

## 附带样例（`samples/`）

| 文件 | 说明 |
| --- | --- |
| `field-notes-ok.wav` | 完好：44.1 kHz/16 bit/单声道/2 s，块顺序 `LIST(INFO 场记) → fmt → EQPT(设备备注) → data` |
| `field-notes-truncated.wav` | 截断：仅保留前 320 字节，RIFF 长度仍为原值，提交拆分即报块越界/截断 |
| `field-notes-ok.preview.wav` | 上述完好样例的拆分试听件（仅 fmt+data） |
| `field-notes-ok.archive.rarc` | 对应的 RARC1 留档（1004 字节，无采样），与试听件配对可还原 |
| `make_samples.py` | 重新生成全部样例并自检往返：`python3 -I samples/make_samples.py` |
| `dense-notes-300k-128m.wav` | **本机生成**：30 万条短场记 + 128 MiB 采样 + 末尾 NOTE 块 |
| `dense-notes-300k-128m.preview.wav` / `.archive.rarc` | 对应的试听件与 RARC1 留档（约 22 MiB，无采样） |
| `dense-notes-300k-128m.preview-mismatch.wav` | 与试听件等长但采样内容不同（`PREVIEW_DATA_MISMATCH`） |
| `dense-notes-300k-128m.archive-truncated.rarc` | 留档末条记录被截断（`ARCHIVE_RECORD_BOUNDS`） |
| `dense-notes-300k-128m.archive-tampered.rarc` | 记录区被改一字节（`ARCHIVE_RECORD_HASH`） |

## 自测

```bash
python3 -I tests/selftest.py
# 或对已运行的服务跑功能用例（不测 RSS）：
BASE_URL=http://127.0.0.1:8080 python3 -I tests/selftest.py --no-server
# 跳过 30 万条场记 + 128 MiB 大样例：
python3 -I tests/selftest.py --skip-dense
```

大样例未生成时，自测会自动生成到 `samples/`（也可用 `DENSE_SAMPLES_DIR`
指定已有完整样例的目录）。自测覆盖：首页与静态资源、样例
拆分/下载/块内容、逐字节还原、错误码与中文原因、错误时无成品、失败后临时文件
清理、“留档损坏优先于试听件配错”，以及大型样例拆分/还原的正确性与 RSS 增量。
需要 `curl`。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | 监听地址 |
| `PORT` | `8080` | 监听端口 |
| `APP_VAR_DIR` | 仓库下 `var/` | 任务与临时文件目录（Compose 中为 `/data`） |
| `MAX_UPLOAD_BYTES` | `536870912`（512 MiB） | 单次请求体上限 |
| `APP_REPO_ROOT` | 代码根目录 | 静态页与样例目录定位（一般无需设置） |

## 目录结构

```
app/
  server.py          HTTP 服务、流式 multipart 解析、路由、下载
  wavcore.py         RIFF/WAVE 流式解析、RARC1 格式、拆分与还原校验
  static/            index.html / app.js / styles.css（中文网页）
samples/             场记完好/截断样例 + 演练对 + 生成脚本（大样例按需本机生成）
tests/selftest.py    端到端与 128 MiB RSS 自测
Dockerfile
docker-compose.yml
.dockerignore
```

本服务只处理本机/内网档案流转，不向任何外部服务发送数据。
