# Core Framebuffer Cropper · Core 帧缓冲区裁取工具

图像服务崩溃后，开发者只想把帧缓冲区交给同事排查——整份 core 太大，
拷来的文件还可能断尾。本工具是一个**零第三方依赖**（仅 Python 3.11
标准库）的 Web 服务：

- 网页上传 **Linux x86-64 ELF core**（`ET_CORE` / `EM_X86_64` / ELF64
  小端）；
- 填写缓冲区**起始地址**与**字节数**，得到选区 `[start, start+size)` 内
  四类地址范围：
  - 🟢 **可读 readable**：PT_LOAD 中且文件字节完整存在，可裁入成品；
  - 🔵 **未转储 not_dumped**：属于映射段（`p_memsz`）但 core 未转储
    （`p_filesz < p_memsz`）；
  - 🔴 **断尾缺失 truncated**：程序头声明了数据，但上传文件在对应位置
    之前结束（拷贝断尾 / 上传中断）；
  - ⚪ **无映射 unmapped**：不在任何 PT_LOAD 内存区间内；
- 选区内有可读字节时，**流式裁出一个更小的 ELF core**：原样保留全部
  `PT_NOTE`（含每个线程的 `NT_PRSTATUS` 寄存器），只写入选区中原本可读
  的连续段；
- 用 GDB 单独打开成品：只能读到选区中原本可读的内存，**地址、字节、
  全部线程寄存器与原件一致**；
- 文件格式不符，或文件头 / 程序头表 / 线程状态不完整时，给出中文原因并
  **拒绝出片**（不生成成品），下一份文件照常处理；
- 同一成品可**重复下载**；页面与 API 显示成品给服务端增加的**占盘量**；
- 解析与裁取全程分块流式处理（1 MiB 级缓冲、只读头表与 note 头），
  **映射段数相同时，处理的额外内存不随转储数据量增长**
  （实测 16 MiB / 256 MiB 数据、均为 4 个 PT_LOAD 时，进程峰值 RSS
  均约 16 MiB；256 MiB 上传时服务端峰值 RSS 约 26 MiB）；
- **上传空闲时限（值班监控）**：网页按任务实时显示服务端**已收请求体
  字节数、无进展时长与当前阶段**（接收中等待数据 / 接收完成正在裁取）；
  可在网页或 API **在线设置或关闭空闲时限，无需重启服务，对在途上传立即
  生效**。接收期间连续无新字节达到时限，即使 TCP 连接仍开着，也会结束
  接收、释放暂存空间并把任务记为**超时（不出片）**；收包间隔未超限的
  慢传照常完成，已开始的裁取与成品下载不受影响；关闭时限后，尚未判超时
  的上传可继续等待数据；
- 可用 **Docker Compose** 一键启动。

## 快速开始

### 方式一：Docker Compose（推荐）

```bash
docker compose up --build -d
# 打开 http://localhost:8080
```

- 容器内监听 `8080`，宿主端口可用 `HOST_PORT` 覆盖：
  `HOST_PORT=9090 docker compose up --build -d`；
- 成品库与元数据保存在命名卷 `core-cropper-data`（容器内 `/data`），
  重建容器不丢失，同一成品可重复下载；
- 镜像基于 `python:3.11-slim-bookworm`，**无需联网安装任何 pip 依赖**。

### 方式二：直接运行（Python 3.11+）

```bash
python3 -m app.server                 # 默认 0.0.0.0:8080，数据目录 ./data
PORT=8090 CORE_SHRINK_DATA=/tmp/core-data python3 -m app.server
```

然后浏览器打开 <http://localhost:8080>。

### 命令行（可选，便于脚本化 / 自查）

```bash
python3 -m app.cli /path/to/frame.core \
  --start 0x7f1234560000 --size 8388608 \
  --out frame.cropped.core
```

成功时向 stdout 输出 JSON 报告（分类范围 + 成品信息）；被拒绝时向
stderr 输出 `{ok:false, error, message, detail}` 并以退出码 2 结束。

## 网页使用

1. 拖入或选择 core 文件（可从 `gcore <pid>`、内核 core、同事拷贝的文件
   获得）；
2. 填写缓冲区起始地址（十进制或 `0x` 十六进制，例如程序打印的
   `fb=0x…`）和字节数（例如 `8388608` = 8 MiB，也接受 `0x800000`）；
3. 点击“分析范围并裁取 core”：
   - 页面展示五类统计卡、按比例的地址分布条（悬停看地址）、四个分类的
     范围明细表；
   - 成功后出现“下载裁出的 core”按钮、成品大小 / 实际占盘、GDB 验证
     命令片段，以及成品库累计占盘与历史记录；
   - 被拒绝时红色告警框给出错误码与中文原因，且不产生成品。

## HTTP API

所有响应均为 JSON（`Content-Type: application/json; charset=utf-8`）。

### `POST /api/process`

两种上传方式任选：

**A. `multipart/form-data`**（网页使用）

- 文件字段名：`core`（也兼容 `file` / `upload` / `core_file`）；
- 文本字段：`start`、`size`（别名 `start_addr`/`address`/`addr`/
  `buffer_start` 与 `length`/`bytes`/`len`/`count`/`buffer_size`）；
- 字段顺序不限（文件在前或在后都可）。

```bash
curl -F "start=0x100000000000" -F "size=0x500000" \
     -F "core=@good.core" http://localhost:8080/api/process
```

**B. `application/octet-stream` 原始 core 字节**

参数放在查询串或 `X-Start` / `X-Size` 头：

```bash
curl --data-binary @good.core \
  "http://localhost:8080/api/process?start=0x100000000000&size=5242880&name=frame.core"
```

成功（HTTP 200）响应关键字段：

```json
{
  "ok": true,
  "job_id": "32位hex",
  "download_url": "/api/jobs/<job_id>/download",
  "request": {"start": 17592186044416, "start_hex": "0x100000000000",
              "size": 5242880, "end_hex": "0x100000500000"},
  "source": {"name": "good.core", "size_bytes": 2622760, "phnum": 4,
             "pt_load_count": 3, "pt_note_segment_count": 1, "prstatus_count": 2},
  "summary": {"selection_bytes": 5242880, "readable_bytes": 2621440,
              "not_dumped_bytes": 524288, "truncated_bytes": 0,
              "unmapped_bytes": 2097152, "readable_runs": 2},
  "ranges": {
    "readable":   [{"start": 17592186044416, "start_hex": "0x100000000000",
                    "end_hex": "0x100000180000", "length": 1572864, "offset": 0}],
    "not_dumped": [], "truncated": [], "unmapped": []
  },
  "artifact": {"filename": "good.cropped.core", "size_bytes": 2622704,
               "disk_bytes": 2625536, "pt_load_count": 2,
               "note_segment_count": 1,
               "download_url": "/api/jobs/<job_id>/download"},
  "storage": {"artifact_count": 1, "total_bytes": 2622704,
              "total_disk_bytes": 2625536, "filesystem_free_bytes": ...}
}
```

每个范围对象含十进制 `start/end/length/offset` 与十六进制
`start_hex/end_hex`（JS 端用十六进制 + BigInt 做比例，避免 64 位精度
问题）。

失败返回 **400**（参数 / 上传格式问题）或 **422**（core 本身被拒绝）：

```json
{"ok": false, "status": "rejected", "error": "THREAD_STATE_INCOMPLETE",
 "message": "中文原因……", "detail": {...}, "job_id": "..."}
```

错误码：

| code | 含义 |
|---|---|
| `BAD_PARAMS` (400) | 起始地址 / 字节数缺失或非法 |
| `NO_FILE` / `BAD_CONTENT_TYPE` / `UPLOAD_PARSE_ERROR` / `UPLOAD_TRUNCATED` (400) | 上传表单问题 |
| `NOT_ELF` | 魔数不是 `\x7fELF` |
| `HEADER_TRUNCATED` / `HEADER_INCOMPLETE` / `BAD_HEADER` | 文件头不足 64 字节或字段非法 |
| `UNSUPPORTED_CLASS` | 32 位 ELF（仅支持 ELFCLASS64） |
| `UNSUPPORTED_ENDIAN` | 大端序 |
| `NOT_CORE` | `e_type != ET_CORE(4)` |
| `UNSUPPORTED_ARCH` | `e_machine != EM_X86_64(62)` |
| `PHDR_TABLE_MISSING` / `PHDR_TABLE_INCOMPLETE` / `PHDR_TABLE_TRUNCATED` | 程序头表缺失 / 条目异常 / 超出 EOF |
| `THREAD_STATE_INCOMPLETE` | PT_NOTE 段或 note 记录截断、缺少完整 NT_PRSTATUS 寄存器记录 |
| `NO_READABLE_BYTES` | 选区内没有任何完整可读字节，无内容可裁 |
| `UPLOAD_IDLE_TIMEOUT` (408) | 接收期间连续无新字节达到空闲时限（连接可能仍开着），任务记为超时、不出片 |
| `INTERNAL_ERROR` (500) | 服务端意外错误（带 traceback 到日志） |

### 其他端点

- `GET /` 与 `/static/app.js`、`/static/styles.css`：网页与静态资源；
- `GET /api/health`：存活检查（Docker healthcheck 使用）；
- `GET /api/storage`：成品库逻辑大小 / 实际占盘（`st_blocks*512`）/
  成品数量 / 数据盘可用空间；
- `GET /api/jobs`：最近处理记录（成功、被拒绝与**超时**均含元数据）；
- `GET /api/jobs/<job_id>`：单个任务的完整 JSON；
- `GET /api/jobs/<job_id>/download`：**重复下载**成品
  （`Content-Disposition: attachment; filename="<源名>.cropped.core"`）。

### 上传空闲时限与在途监控（值班）

大份 core 传到一半停住时，需要分清服务是在**等数据**还是已经**开始
裁取**。服务为每个上传任务维护实时状态，并通过两个端点暴露：

- `GET /api/uploads`：在途（及刚结束）任务列表，每项含
  `stage`（`receiving` 接收中等待数据 / `processing` 接收完成正在裁取 /
  `ok` / `rejected` / `timeout`）、服务端已收请求体字节 `received_bytes`、
  声明的 `content_length` 与进度、`idle_seconds`（距上一个新字节的无进展
  时长）、`elapsed_seconds`，以及当前生效的 `idle_timeout_seconds`；
- `GET /api/upload-settings`：读取当前空闲时限
  （`idle_timeout_seconds` 为 `null` 表示关闭）；
- `POST /api/upload-settings`：**在线修改**，请求体
  `{"idle_timeout_seconds": 30}`；传 `0` 或 `null` 关闭。变更无需重启，
  下一次 socket 轮询（≤1 秒）即对**已经在途的上传**生效。

```bash
curl -s localhost:8080/api/upload-settings
curl -s -X POST -H 'Content-Type: application/json' \
     -d '{"idle_timeout_seconds":30}' localhost:8080/api/upload-settings
curl -s -X POST -H 'Content-Type: application/json' \
     -d '{"idle_timeout_seconds":null}' localhost:8080/api/upload-settings  # 关闭
```

行为约定：

- **超时判定**：接收请求体期间，连续 `idle_timeout_seconds` 秒没有收到
  任何**新的请求体字节**即判超时，**即使 TCP 连接仍然开着**。服务端结束
  接收、删除 `upload.bin` 暂存、把任务记为 `status:"timeout"`，并返回
  **HTTP 408 `UPLOAD_IDLE_TIMEOUT`**（带 `job_id` 与已收字节数），随后
  关闭该连接；**超时任务不出片**，其下载返回 404。
- **慢传不受影响**：只要相邻数据包的间隔不超过时限，无论整体多慢都能
  正常完成；完整请求体收齐后进入 `processing`，裁取与成品下载不再受
  空闲时限约束。
- **在线关闭**：关闭时限后，尚未被判超时的上传会继续等待数据，数据
  恢复后同一请求仍可完成。
- 启动默认值可用环境变量 `CROPPER_UPLOAD_IDLE_TIMEOUT`（秒；`0`/`off`
  关闭）覆盖，Docker Compose 下用 `UPLOAD_IDLE_TIMEOUT` 注入；运行期仍以
  网页 / API 的在线设置为准。
- 网页“在途上传与空闲时限”卡片每 1.5 秒刷新一次，无进展时长在接近时限时
  变黄、达到时限变红；处理记录表中超时任务显示“上传超时 · 不出片”。

服务端存储布局（`CORE_SHRINK_DATA`，容器内 `/data`）：

```
jobs/<job_id>/upload.bin      # 上传暂存，处理结束即删除
jobs/<job_id>/cropped.core    # 成品（长期保留，可重复下载）
jobs/<job_id>/meta.json       # 请求、分类、成品与拒绝原因
```

## 成品 core 的结构与 GDB 验证

成品是一个合法的 ELF64 ET_CORE / EM_X86_64：

- `e_ident` 沿用原件；重建的程序头表 = **每个原 PT_NOTE 一个 PT_NOTE**
  （note 载荷**逐字节复制**，因此 `NT_PRSTATUS` / `NT_X86_XSTATE` /
  `NT_AUXV` / `NT_FILE` 等全部原样保留，线程数量、PID、所有寄存器值与
  原件一致）+ **每个最大连续可读 run 一个 PT_LOAD**（`p_vaddr` 为原始
  虚拟地址，`p_filesz=p_memsz=run 长度`，数据由源段分块拼装）；
- 不含任何选区外的 PT_LOAD，因此 GDB 无法读到选区中原本不可读的地址。

验证示例（`gdb` 13 实测通过）：

```bash
# 原件与成品的全部线程寄存器转储应完全一致
gdb -q -nx -batch -core original.core \
    -ex 'thread apply all info registers' > regs.orig.txt
gdb -q -nx -batch -core frame.cropped.core \
    -ex 'thread apply all info registers' > regs.crop.txt
diff regs.orig.txt regs.crop.txt   # 无输出即一致

# 按地址导出字节并与原件 / 已知帧缓冲图案比对
gdb -q -nx -batch -core frame.cropped.core \
  -ex 'dump binary memory probe.bin 0x100000000010 0x100000000050'

# 选区中的空洞 / 未转储 / 断尾地址在成品中应不可读（GDB 报错、无输出文件）
gdb -q -nx -batch -core frame.cropped.core \
  -ex 'dump binary memory gap.bin 0x100000200000 0x100000200040'
```

## 流式与内存边界

- 只 `seek/read` 64 字节 ELF 头与 `e_phnum*56` 程序头（通常几十项），
  以及 PT_NOTE 的 note 头做完整性校验；
- 内存分类是纯区间运算（每段拆成 readable / truncated / not_dumped，
  再与选区求交、合并），复杂度 O(段数 log 段数)；
- 上传 multipart 直接落盘（流式边界扫描，1 MiB 块、小体积 pushback）；
  请求体读取经过空闲感知包装器：`select` 以 ≤1 秒的窗口轮询 socket，并
  先用非阻塞 `peek` 探测 BufferedReader 的 C 层缓冲（keep-alive 下读头
  可能预读部分请求体），因此既能在连接停滞时及时判超时，又不会误杀
  已在内核 / 缓冲层到达的字节，也不改动 socket 的阻塞状态；
- 裁取时用 1 MiB 缓冲分块 `seek → read → write`，输出先写
  `cropped.core.tmp` 再 `os.replace` 原子发布；
- HTTP 层用 `ThreadingHTTPServer`，任务间无共享可变状态；
  `CORE_SHRINK_DATA` 下按 job 隔离目录。

## 仓库结构

```
app/
  __init__.py
  __main__.py        # python3 -m app.server 入口
  server.py          # HTTP 路由、流式 multipart 接入、静态资源、下载、在途监控/设置 API
  multipart.py       # 流式 multipart 解析（read1 短读语义 + 长度上限）
  uploads.py         # 在途上传注册表、可变空闲时限、空闲感知读取器（select 轮询 + 缓冲探测）
  core.py            # ELF64 解析/校验、范围分类、流式裁取 writer
  pipeline.py        # 校验→分析→出片→meta 的编排与中文错误（含超时任务落盘）
  store.py           # 任务目录、meta、占盘统计
  cli.py             # 命令行入口
  web/
    index.html
    styles.css
    app.js           # 原生 JS（无框架、无 CDN）
tests/
  make_fixtures.py   # 生成真实布局的合成 core 与各类断尾/畸形样本
  e2e_check.py       # 起服务 + HTTP + 真实 GDB 的 61 项端到端校验
  timeout_check.py   # 裸 socket 停滞/慢传/在线改时限/关闭恢复的空闲超时校验
  memory_probe.py    # 同段数不同数据量的峰值 RSS 测量
Dockerfile
docker-compose.yml
.dockerignore
```

## 自测

```bash
# 1) 生成测试样本到 /tmp/corelab/fixtures（--big 额外生成 16/256 MiB 大样本）
python3 tests/make_fixtures.py /tmp/corelab/fixtures --big

# 2) 端到端：自动起服务、跑全部 API/拒绝/重复下载/占盘断言，
#    并调用系统中的 gdb（或 /tmp/tooling/bin/gdb）做寄存器与字节比对
python3 tests/e2e_check.py /tmp/corelab/fixtures

# 2b) 上传空闲时限：裸 socket 模拟连接不断开但停滞、收包间隔未超限的慢传、
#     在线缩短/关闭时限、在途任务即时生效等 43 项断言
python3 tests/timeout_check.py /tmp/corelab/fixtures

# 3) 内存边界
python3 tests/memory_probe.py /tmp/corelab/fixtures/mem_16m.core  \
    0x200000000000 0x40000000 /tmp/mem16
python3 tests/memory_probe.py /tmp/corelab/fixtures/mem_256m.core \
    0x200000000000 0x40000000 /tmp/mem256
```

`tests/e2e_check.py` 覆盖：静态资源 / health / storage / jobs、
good.core 的四类范围精确计数、重复下载哈希一致、下载字节等于服务端
成品、GDB 寄存器全量一致与 6 个探针字节一致、3 个空洞地址在成品中
不可读、9 类拒绝样本的错误码与“无成品”、拒绝后下一份成功、文件字段名
`file`、字段在文件之后、`application/octet-stream` 原始上传、断尾样本
裁出前缀并用 GDB 验证、非法参数与空 multipart。

## 说明与边界

- 仅支持 **Linux x86-64**（ELFCLASS64 + 小端 + `ET_CORE` +
  `EM_X86_64`）；32 位 / 大端 / 其他架构 / 非 core 会明确拒绝。
- 线程寄存器保真依赖 `PT_NOTE` 完整；note 段或 `NT_PRSTATUS` 截断时
  一律拒绝出片（即使 PT_LOAD 数据可读），避免交出寄存器不一致的成品。
- 所有处理都在服务端本地完成，不向任何外部服务发送文件；数据目录可通过
  `CORE_SHRINK_DATA` 指向挂载卷，按需清理 `jobs/` 即可释放占盘。
