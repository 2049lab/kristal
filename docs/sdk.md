# Python 库模式与客户端核心 API 文档

本文档面向直接通过 Python 集成 Kristal 的应用开发者（如本地隐私优先的桌面记忆可视化 App、CLI 编程助手、Agent 工作流或后端微服务）。完整 HTTP 协议细节见 [HTTP 接口文档](api.md)，对象字段定义见 [数据结构](data-model.md)，领域与权限规则见 [概念与规则](concepts.md)。

Kristal 提供两个方法签名**完全对称**的核心入口类：
- **`Kristal`（嵌入式库模式）**：零网络开销、无需启动独立 HTTP 服务。默认将结构化数据、向量与多模态原文件全部持久化在本地目录 `~/.kristal`（SQLite + `files/blobs/`），除调用配置的大模型接口外 **0 字节上云**。
- **`KristalClient`（HTTP 签名客户端模式）**：仅依赖 `httpx`，自动完成每次请求的 HMAC-SHA256 签名与预签名文件上传/下载，连接远端单机或多副本集群版 `kristal serve`。

---

## 目录与能力速览

- [0. 运行模式选型、初始化与多应用切换](#0-运行模式选型初始化与多应用切换)
- [1. 类型、来源与数据目录发现（Discovery）](#1-类型来源与数据目录发现discovery)
- [2. 多模态文件存取（Multimodal Blobs）](#2-多模态文件存取multimodal-blobs)
- [3. 原文写入与后台追平（Capture & Flush）](#3-原文写入与后台追平capture--flush)
- [4. 纵切面一：原始信息检索（Item Layer）](#4-纵切面一原始信息检索item-layer)
- [5. 纵切面二：成段观察检索（Segment Layer）](#5-纵切面二成段观察检索segment-layer)
- [6. 纵切面三 & 横切面：记忆检索与上下文组装（Memory & Context Layer）](#6-纵切面三--横切面记忆检索与上下文组装memory--context-layer)
- [7. 自顶向下全链路溯源（Provenance Trace）](#7-自顶向下全链路溯源provenance-trace)
- [8. 人物图谱、审计与用户注销（Graph, Audit & Erasure）](#8-人物图谱审计与用户注销graph-audit--erasure)
- [9. 端到端实战配方（Cookbooks）](#9-端到端实战配方cookbooks)

| 分类 | 核心方法 | 适用场景 |
|---|---|---|
| **初始化与身份** | `Kristal(...)` / `KristalClient(...)` / `k.app(app_id)` | 启动本地库或连接远端服务；在同一账号域内切换不同写入/读取方 App 身份 |
| **发现与目录** | `types()` · `origins()` · `memory_types()` · `catalog()` | 查看平台支持的 `kind/subtype`、标准 `origin`、当前开启的记忆切面，以及某用户名下实际已有的数据分布 |
| **多模态文件** | `put_blob()` · `put_blobs()` · `blob()` · `open_blob()` · `read_blob()` | 1 MiB 分块流式单/批量上传大录音/视频/图片/文档、SHA-256 秒传去重、获取本地只读磁盘路径 `path` 播放或按流读取 |
| **写入与追平** | `add()` · `flush()` | 对称快捷写入对话（`messages`）、文档/笔记（`content`）、图/音/视/任意可解析文件（`media`）或标准 `items` 列表；等待后台切段与记忆构建就绪 |
| **Item 纵切面** | `items()` · `get_items()` · `item()` | **原样进、原样出**：按时间窗、类型、来源分页查原始记录或批量点查 |
| **Segment 纵切面** | `segments()` · `get_segments()` | **黄金中间粒度**：覆盖第一期全部 8 种公开标准类型，按人物共现、会话线、时间窗分页查成段摘要或完整多模态块（含音视频 `time_ms` 与页码 `pages`） |
| **Memory 横/纵切面** | `context()` · `memories()` · `social_graph()` · `social_memories()` | 按问题跨记忆切面召回精排组装上下文包，或直接读取日/月/年叙事与社交关系图 |
| **全链路溯源** | `trace()` | 给定任意 `memory_id`，一键拿齐支撑它的 `Memory → Segment → Item` 全套证据 |
| **人物、审计与注销** | `persons()` · `person()` · `audit()` · `delete_user()` | 读取人物卡片与本我画像、查询读写审计日志、彻底擦除用户全量数据 |

---

## 0. 运行模式选型、初始化与多应用切换

### 使用场景
- **开发本地桌面 App / CLI Agent / 单测脚本**：使用 `Kristal(data_dir="...")`。进程退出时务必调用 `close()` 或使用 `with Kristal(...) as k:` 上下文管理器优雅停止后台线程并释放单实例文件锁。
- **微服务架构 / 多端共享服务端**：服务端运行 `kristal serve`（及可选独立 `kristal-worker`），业务侧使用 `KristalClient(base_url, ak, sk)`。
- **同一进程模拟或承载多个业务方 App**：在 `Kristal` 实例上调用 `k.app("ops")` 返回轻量视图 `_AppView`，共享同一个底层运行时但各自独立计算 `owner_app_id`、密级与跨 App 权限。

### 初始化示例

```python
from kristal import Kristal, KristalClient, KristalError

# 方式 A：纯本地嵌入式库模式（默认持久化在 ~/.kristal/kristal.db 与 ~/.kristal/files/）
# 注意：正式模式（默认 llm_provider="config"）在初始化时与服务端同源强校验 kristal.toml 中全部 6 大 [* 必填] 模型模块
# （[models]+[stages]、[multimodal]、[asr]、[jev]、[embedding]、[rerank]），缺失任一项会汇总报错拒绝初始化；
# 本地无 API Key 离线联调或单测时，显式传 llm_provider="mock" 即可零外部依赖运行。
with Kristal(
    data_dir="~/.my_memory_app",   # 本地数据与多模态文件根目录
    app="desktop-assistant",       # 默认调用方 app_id（仅允许小写字母、数字和连字符 -）
    account_domain="default",      # 账号域，同域内多 app 可按权限共享同一用户上下文
    # config_file="kristal.toml",  # 可显式指定模型配置文件路径（参考仓库根目录 kristal.toml.template）
    # llm_provider="mock",         # 离线测试模式（免模型配置）
) as k:
    # 切换成另一个同域应用写入数据
    k.app("watch-sync").add(...)

# 方式 B：连接远端 HTTP 服务（strict 签名模式下自动完成每次请求的 HMAC-SHA256 签名）
with KristalClient(
    base_url="https://kristal.example.com",
    ak="ak_63e1dd6b399b95046b0bb4bd",
    sk="sk_...",
    timeout=30.0,
) as client:
    ctx = client.context("u_alex", "上周的架构决议")
```

**错误处理约定**：所有参数校验错误、权限拒绝或资源不存在统一抛出 `KristalError`（属性包含 `http_status: int`、`code: str`、`message: str`、`details: dict | None`），与 HTTP 接口错误码完全一致。

---

## 1. 类型、来源与数据目录发现（Discovery）

### 使用场景
- 在写入或构建筛选器前，动态查询当前实例支持哪些 `kind/subtype`（`types`）、标准软硬件来源标识（`origins`）以及开启了哪些记忆引擎（`memory_types`）；
- 在个人记忆看板首页或 Agent 规划检索前，调用 `catalog(user_id)` 查看该用户名下**实际已经写入了哪些 `(owner_app_id, kind, subtype)` 数据、各有多少条、时间跨度如何**。

### 方法签名

```python
k.types(*, kind: str | None = None, subtype: str | None = None) -> dict[str, Any]
k.origins() -> dict[str, Any]
k.memory_types() -> dict[str, Any]
k.catalog(user_id: str, *, owner_app_id: str | None = None, scope: str | None = None,
          limit: int = 50, cursor: str | None = None) -> dict[str, Any]
```

### 真实入参与出参示例

```python
# 1. 查询当前启用的记忆切面及其订阅的数据范围
print(k.memory_types())
```
```json
{
  "memory_types": [
    {
      "memory_type": "life_timeline",
      "mode": "builtin",
      "sources": ["conversation/transcript.ambient", "media/audio"]
    },
    {
      "memory_type": "social_graph",
      "mode": "builtin",
      "sources": ["conversation/*", "media/audio"]
    }
  ]
}
```

```python
# 2. 查询第一期公开的标准 media 子类型
print(k.types(kind="media"))
```
```json
{
  "types": [
    { "kind": "media", "subtype": "audio", "version": "1", "context": { "description": "通用音频（语音备忘录、会议/环境录音、播客、音频片段等）" } },
    { "kind": "media", "subtype": "file", "version": "1", "context": { "description": "可解析的独立原始文件（PDF、Office 文档/表格/演示、HTML、CSV、代码源文件或独立图音视文件）" } },
    { "kind": "media", "subtype": "image", "version": "1", "context": { "description": "通用图片（照片、截图、设计图、图表、扫描件等）" } },
    { "kind": "media", "subtype": "video", "version": "1", "context": { "description": "通用视频（实拍视频、录屏、短视频、录像片段等）" } }
  ]
}
```

```python
# 3. 查看用户 u_alex 名下实际存有哪些类别的上下文数据
print(k.catalog("u_alex"))
```
```json
{
  "entries": [
    {
      "owner_app_id": "glasses-app",
      "owner_app_name": "glasses-app",
      "kind": "conversation",
      "subtype": "agent.session",
      "count": 1,
      "by_visibility": { "app": 1 },
      "time_range": ["2026-12-16T06:10:00+00:00", "2026-12-16T06:10:00+00:00"]
    },
    {
      "owner_app_id": "glasses-app",
      "owner_app_name": "glasses-app",
      "kind": "document",
      "subtype": "note",
      "count": 1,
      "by_visibility": { "app": 1 },
      "time_range": ["2026-12-15T23:30:00+00:00", "2026-12-15T23:30:00+00:00"]
    },
    {
      "owner_app_id": "glasses-app",
      "owner_app_name": "glasses-app",
      "kind": "media",
      "subtype": "audio",
      "count": 1,
      "by_visibility": { "domain": 1 },
      "time_range": ["2026-12-16T02:00:00+00:00", "2026-12-16T02:00:00+00:00"]
    }
  ],
  "next_cursor": null
}
```

---

## 2. 多模态文件存取（Multimodal Blobs）

### 使用场景
- **对话/文档内联多模态免手动传 `blob_id`**：调用 `k.add(messages=...)`、`k.add(content=..., subtype="note" | "doc")` 或 `k.add(items=...)`（`Kristal` 本地库与 `KristalClient` 远端客户端行为一致）时，消息或文档内容块可直接传入：
  - Python 本机 `pathlib.Path` 对象或 `bytes`（如 `{"type": "image", "data": Path("./error.png")}`），客户端自动在本地流式调 `put_blob()` 秒传去重换取 `blob_id`；
  - 内联 Base64 / `data:<mime>;base64,...` 字符串，或原样透传 OpenAI `image_url` / `input_audio`、Anthropic `source.type="base64"` 多模态消息块，服务端自动解码落盘并原地替换为标准 `ref: {"blob_id": "blob_..."}`（**注**：HTTP JSON 接口仅接收 Base64/URL/`blob_id`，不接收客户端本机磁盘路径字符串）；
  - 写个人笔记或文档时，可直接调 `k.add(content="## 标题\n正文...", subtype="note", title="...", user_id="...")` 或传入图文 `ContentBlock[]` 列表（可选带 `author`、`url`、`attachments`），无需手拼完整 `Item` 信封；
  - 写单文件或多文件同类型媒体与通用文档文件时，可直接调 `k.add(media=Path("./demo.mp4"), subtype="video", script=[...], user_id="...")`、`k.add(media=Path("./spec.pdf"), subtype="file", user_id="...")` 或传列表 `media=[Path("./1.png"), Path("./2.png")]`（支持 `Path` / `bytes` / 二进制流 / `blob_id`，客户端本地按 1 MiB 流式分块秒传上传，可选附带 `description`、`transcript`、`script` 理解内容）。
- **独立上传本地大录音、高清视频或大型 PDF/Office 文档**：单文件独立上传（分模态单文件上限：图片 `20 MiB`、可解析文件 `100 MiB`、音视频 `200 MiB`）时可直接调 `put_blob()` / `put_blobs()` 拿到 `blob_id`。
- **大文件低内存流式保障**：传入本地 `Path` 或二进制流对象时，内部按 **1 MiB 分块**流式计算 SHA-256（同用户同 App 已传过相同内容直接秒传复用 `blob_id`、零重复落盘）并流式写入临时文件后原子替换，处理百兆级长录音峰值堆内存仅约 2 MiB。
- **在本地记忆可视化 App 中播放原声或展示图片**：
  - 优先调 **`k.blob(user_id, blob_id)`**：校验读取权限并写审计后，**0 字节读入 Python 内存**，在本地库模式下直接返回磁盘只读路径 `path`（如 `~/.kristal/files/blobs/blob_xxx`，可直接交给桌面播放器并结合 `Segment.entries[].content[]` 中音视频块的 `time_ms` 定位毫秒区间播放）；在 `KristalClient` 模式下返回带签名的 `download.url`；
  - 需要按流分块处理大文件时使用 `with k.open_blob(user_id, blob_id) as f:`；
  - 读取小图片或短语音字节时直接调 `k.read_blob(user_id, blob_id)`。

### 方法签名

```python
k.put_blob(data: bytes | bytearray | memoryview | str | Path | BinaryIO, *,
           user_id: str, mime_type: str, name: str | None = None) -> dict[str, Any]

# 批量流式上传多个文件（单次最多 20 个），每项为 {"data": Path | bytes | BinaryIO, "mime_type": "...", "name": "..."}
k.put_blobs(files: Sequence[Mapping[str, Any]], *, user_id: str) -> list[dict[str, Any]]

k.blob(user_id: str, blob_id: str, *, purpose: str | None = None) -> dict[str, Any]

# 上下文管理器：yield 二进制可读流（支持 .read(chunk_size)）
with k.open_blob(user_id: str, blob_id: str, *, purpose: str | None = None) as stream: ...

k.read_blob(user_id: str, blob_id: str, *, purpose: str | None = None) -> bytes
```

### 真实入参与出参示例

```python
from pathlib import Path

# 传本地文件路径流式落盘（也支持直接传 bytes 或 open(..., "rb") 文件流）
uploaded = k.put_blob(Path("./arch_sync.m4a"), user_id="u_alex", mime_type="audio/mp4")
print(uploaded)

# 一次批量流式上传多个文件（最多 20 个，KristalClient 下自动走 POST /v1/blobs:batch 并对重复内容秒传复用）
batch_blobs = k.put_blobs(
    [
        {"data": Path("./slide-1.png"), "mime_type": "image/png"},
        {"data": Path("./slide-2.png"), "mime_type": "image/png"},
        {"data": Path("./spec.pdf"), "mime_type": "application/pdf"},
    ],
    user_id="u_alex",
)

# 召回时先拿元信息与本地路径（或远端签名 URL），不把大音频读进内存
meta = k.blob("u_alex", uploaded["blob_id"], purpose="播放会议片段原声")
print(meta)

# 流式按 512 KiB 分块读取大文件
with k.open_blob("u_alex", uploaded["blob_id"]) as stream:
    first_chunk = stream.read(512 * 1024)
```

`put_blob()` 与本地库模式 `blob()` 输出：
```json
{
  "blob_id": "blob_0mxpz46jey6chqtyvfb",
  "status": "ready",
  "size": 18432000,
  "mime_type": "audio/mp4",
  "sha256": "597cc9796eaabe0fd9911ac79eb6f2c775a56c534f2230f31ef95a6c4904710b",
  "name": "arch_sync.m4a",
  "path": "/Users/demo/.kristal/files/blobs/blob_0mxpz46jey6chqtyvfb"
}
```
*(若通过 `KristalClient` 调用 `blob()`，返回结构中不带服务端 `path`，而是返回 `"download": {"url": "https://...", "expires_at": "2026-12-16T11:14:23+00:00"}`。)*

---

## 3. 原文写入与后台追平（Capture & Flush）

### 使用场景
- **快捷对话与 Code Agent 会话写入 `k.add(messages=[...], ...)`**：快速接入环境录音转写（`transcript.ambient`）或通用 AI / Code Agent 主会话（`agent.session`）。消息支持纯文本或多模态 `ContentBlock` 数组，且原样无损保留 `thinking`、`tool_calls`、分离式工具消息 `tool_call_id` / `is_error`、`content=None` 纯工具轮、`model`、`usage`、`message_type`、`visibility`；同一个 `external_id` 再次调用会按消息 `id` 自动增量续写。
  - **Code Agent 厂商格式薄转换约定（由调用方在写入前转换）**：Kristal 统一校验标准协议，采集 Claude Code / Anthropic 原始日志时，需把 `thinking`、`tool_use` 提到消息的 `thinking` / `tool_calls`，**并把原始报文中挂在 `role="user"` 下的 `tool_result` 转为 `role="tool"`（配 `tool_call_id`）或填回 `tool_calls[].output`**（切勿保留 `role="user"`，否则工具长输出会被误判为用户本人的话）；原始日志中的 UTC `Z` 时间需换算为当地偏移 `±HH:MM`；单场超长编程会话接近 `2 MiB` 时，换新 `external_id` 并传相同的 `thread_id` 即可无缝分片续写。
- **完整协议批量写入 `k.add(items=[...], ...)`（单批最多 100 条，逐条返回 `item_id`）**：
  - **多模态媒体与可解析原始文件（`media`）**：第一期公开标准子类型包括 `image`、`audio`、`video`、`file`：
    - `image` / `audio` / `video`：已带合法 `description` / `transcript` / `script` 时直接采信（0 模型调用）；仅传裸文件时分别由 `[multimodal]` 与 `[asr]` 自动看图、拆视频分镜、分离说话人 `spk1/spk2` 转写（外部转写未传说话人标识时标为 `unknown`）；
    - `file`：支持可解析文档（PDF、Word/Excel/PPT/ODF、EPUB、RTF、HTML/XML、MD/TXT）、表格/数据（CSV/TSV、JSON/YAML/TOML）、主流代码源文件及图音视文件（**压缩包 `.zip/.tar/.7z/.rar`、可执行程序 `.exe/.dll/.so` 与未知二进制在写入期直接返回 `42201` 拒收**），由 `xberg` 前置拆解为有序 `ContentBlock[]` + 页码 `pages` 坐标并过滤 `<64px` 装饰小图标后落派生 `Blob`，与 `document/doc` 走同一条切段管线；
    - 单条可传单个 `ref` 或多文件列表 `files`（最多 20 个）；同一音视频/文件需覆盖更新时，上传新文件后保持相同的 `kind` 与 `external_id`（`thread_id` 不变或不传）再次写入即可原地更新（`item_id` 不变，`version + 1`）；
  - **富文本文档与笔记（`document`）**：第一期公开标准子类型包括随手笔记 `note` 与通用文档 `doc`（写入即闭合 `silence=0`），正文 `content` 用非空 `ContentBlock[]` 按阅读顺序混排文字与图片/音视频；
  - **第一期记忆层消费边界**：当前 `conversation/transcript.ambient` 与 `media/audio` 默认进入 `life_timeline` / `social_graph` 记忆切面；其余 6 种标准类型（`agent.session`、`note`、`doc`、`image`、`video`、`file`）第一期严格截止于 `Segment` 层；
  - **自定义业务结构或事件（`custom` / `event`）**：免预注册的业务自定义结构 `custom/x.<app_id>.<name>` 或业务自有事件 `event/x.<app_id>.<name>`；
  - **来源标识（`source.origin`）**：优先使用 `k.origins()` 推荐的标准名，传入其他符合 `[a-z0-9._-]+` 规范的小写来源名（如 `"gemini"`、`"obsidian"`）同样直接放行；写入不在当前标准清单里的未开放标准 `subtype` 会在该条返回 `status="rejected"`（`42201 schema_invalid`）；
- **主动追平处理 `k.flush()`**（与 HTTP 模式 `POST /v1/memories:flush` 同源）：库模式默认与服务端一致采用 **30 分钟（`1800s`）** 记忆级防抖合并节奏与 **10 分钟（`600s`）** 尾部静默窗口，多条素材线持续写入时自动合并重建、避免频繁调用大模型；在脚本、导入任务或调试需要立即看到最新记忆时调用 `k.flush()`，会强制闭合未收尾素材线、追平各记忆类型消费游标、重建脏单元并刷新向量索引（`full=True` 还会催熟人物画像等长尾任务；未配置切段规则的类型自动记为 `segmenting="skipped"`，立即可通过 `k.items()` / `k.item()` 读取）。

### 方法签名

```python
k.add(
    messages: Iterable[Mapping[str, Any]] | None = None,
    *,
    user_id: str,
    content: str | Sequence[Mapping[str, Any]] | None = None,
    media: Any | None = None,
    items: Iterable[Mapping[str, Any]] | None = None,
    defaults: Mapping[str, Any] | None = None,
    external_id: str | None = None,
    thread_id: str | None = None,
    subtype: str | None = None,            # 对话默认 "transcript.ambient"；文档默认 "note"；媒体传 "image"|"audio"|"video"|"file"
    visibility: str | None = None,         # "once" | "session" | "app" | "domain"
    title: str | None = None,
    description: str | None = None,        # 媒体说明或图片附加理解文本
    transcript: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    script: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    participants: Sequence[Mapping[str, Any]] | None = None,
    duration_ms: int | None = None,
    author: str | None = None,
    url: str | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    occurred_at: str | None = None,
    context_info: Mapping[str, Any] | None = None,
    source: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]

k.flush(
    timeout: float = 600,
    *,
    full: bool = False,
    horizon: float = 120,
    user_id: str | None = None,
    memory_types: list[str] | None = None,
) -> bool
```

### 真实入参与出参示例

```python
# 同时示范：1) 标准协议写入带原声引用的音频 + 随手笔记；2) 快捷写入带内嵌白板图片的 AI 会话
res = k.add(
    user_id="u_alex",
    items=[
        {
            "schema_version": "1.0",
            "kind": "media",
            "kind_version": "1",
            "subtype": "audio",
            "external_id": "mtg-20261216-01",
            "thread_id": "th-arch-sync",
            "occurred_at": "2026-12-16T10:00:00+08:00",
            "visibility": "domain",
            "source": {"origin": "glasses", "device_id": "gl-pro-1"},
            "payload": {
                "media_type": "audio",
                "duration_ms": 600000,
                "ref": {"blob_id": "blob_0mxpz46jey6chqtyvfb"},
                "participants": [{"id": "spk1", "person_id": "p_0mxpz46jcz9yqqqrnot", "name": "陈明"}],
                "transcript": {
                    "segments": [
                        {"time_ms": [5000, 14000], "sender": {"id": "spk1"}, "role": "participant",
                         "text": "下周把多端上下文同步压测跑完。"},
                        {"time_ms": [15000, 23000], "role": "user",
                         "text": "好，我今天先把本地文件流式接口定下来。"},
                    ]
                },
            },
        },
        {
            "schema_version": "1.0",
            "kind": "document",
            "kind_version": "1",
            "subtype": "note",
            "external_id": "note-20261216-morning",
            "occurred_at": "2026-12-16T07:30:00+08:00",
            "visibility": "app",
            "source": {"origin": "obsidian", "device_id": "mac-01"},
            "metadata": {"sync_batch": "morning"},
            "payload": {"title": "晨间待办", "content": [{"type": "text", "text": "定下 Segment 多模态块协议。"}]},
        },
    ],
)

k.add(
    user_id="u_alex",
    external_id="sess-afternoon",
    subtype="agent.session",
    title="排查缓存穿透与记录白板草图",
    context_info={"cwd": "/Users/demo/backend", "git_branch": "fix/cache"},
    source={"origin": "cursor", "device_id": "mac-01"},
    messages=[
        {
            "id": "m1",
            "role": "user",
            "at": "2026-12-16T14:10:00+08:00",
            "content": [
                {"type": "text", "text": "这是刚拍的白板草图，顺便帮我查下 cache.py 的 TTL"},
                {"type": "image", "ref": {"blob_id": "blob_0mxpz46jgoenpgeqv9w"},
                 "mime_type": "image/png", "name": "whiteboard.png"},
            ],
        },
        {
            "id": "m2",
            "role": "assistant",
            "at": "2026-12-16T14:10:04+08:00",
            "content": None,
            "thinking": "先读取 cache.py 核对默认过期时间",
            "tool_calls": [{"id": "tc_01", "name": "read_file", "input": {"path": "cache.py"}, "status": "ok"}],
            "model": "claude-sonnet-4",
            "usage": {"input_tokens": 640, "output_tokens": 52},
        },
        {
            "id": "m3",
            "role": "tool",
            "tool_call_id": "tc_01",
            "is_error": False,
            "at": "2026-12-16T14:10:05+08:00",
            "content": "DEFAULT_TTL = 300",
        },
        {"id": "m4", "role": "assistant", "at": "2026-12-16T14:10:08+08:00", "content": "已记录白板架构草图，当前 `DEFAULT_TTL` 为 300 秒。"},
    ],
)

# 批量写入多模态与文档标准类型（组图列表 media/image、独立原始文件 media/file、通用文档 document/doc）
k.add(
    user_id="u_alex",
    defaults={"schema_version": "1.0", "kind_version": "1", "occurred_at": "2026-12-16T15:00:00+08:00"},
    items=[
        {
            "kind": "media",
            "subtype": "image",
            "external_id": "album-slides-01",
            "payload": {
                "media_type": "image",
                "title": "评审幻灯片组图",
                "files": [
                    {"ref": {"blob_id": batch_blobs[0]["blob_id"]}, "mime_type": "image/png", "name": "slide-1.png"},
                    {"ref": {"blob_id": batch_blobs[1]["blob_id"]}, "mime_type": "image/png", "name": "slide-2.png"},
                ],
            },
        },
        {
            "kind": "media",
            "subtype": "file",
            "external_id": "spec-pdf-01",
            "payload": {
                "media_type": "file",
                "ref": {"blob_id": batch_blobs[2]["blob_id"]},
                "mime_type": "application/pdf",
                "title": "spec.pdf",
            },
        },
        {
            "kind": "document",
            "subtype": "doc",
            "external_id": "doc-wal-01",
            "source": {"origin": "notion"},
            "payload": {
                "title": "SQLite WAL 调优说明",
                "content": [{"type": "text", "format": "markdown", "text": "> `synchronous=NORMAL` 兼顾吞吐与安全。"}],
            },
        },
    ],
)

assert k.flush(timeout=60)
```

`k.add()` 返回逐条写入状态（`accepted` 新增 / `updated` 覆盖或续写 / `duplicate` 幂等无变化 / `rejected` 单条校验未过）：
```json
[
  {
    "external_id": "mtg-20261216-01",
    "status": "accepted",
    "item_id": "itm_0mxpz46jiqbyqqn2t3i",
    "version": 1,
    "visibility": "domain",
    "visibility_source": "declared"
  },
  {
    "external_id": "wk-20261216-run",
    "status": "accepted",
    "item_id": "itm_0mxpz46ji8t8ugcr8hs",
    "version": 1,
    "visibility": "app",
    "visibility_source": "declared"
  }
]
```

---

## 4. 纵切面一：原始信息检索（Item Layer）

### 使用场景
- **100% 原样进、原样出**：读取未经任何摘要损耗的原始报文（保留原始时区偏移字符串、任意嵌套 `payload`、内嵌 `json` 数据块、`metadata` 与多模态 `blob_id`）；
- **消费未切段的原始记录**：按 `kinds`、`subtypes`、`origins`、`time_range` 分页查询 `event/*`（运动、心率、定位、应用使用）、`document/*`（网页收藏、笔记）、`media/photo` 或 `custom/*` 数据；
- **大列表轻量浏览**：传 `include_payload=False` 时底层 SQL 不读大字段 `payload`，毫秒级返回元信息列表，选中后再调 `item()` 或 `get_items()`。

### 方法签名

```python
k.items(
    user_id: str,
    *,
    kinds: list[str] | None = None,
    subtypes: list[str] | None = None,          # 支持精确值或前缀，如 ["health.*"]
    owner_app_ids: list[str] | None = None,
    origins: list[str] | None = None,           # 如 ["apple_watch", "claude_code"]
    device_ids: list[str] | None = None,
    thread_ids: list[str] | None = None,
    external_ids: list[str] | None = None,
    time_range: Mapping[str, str] | None = None, # {"from": "2026-12-16T00:00:00+08:00", "to": "..."}
    include_payload: bool = True,
    order: str = "desc",                        # "desc" | "asc"（按真实物理时刻排序）
    page: int = 1,
    page_size: int = 20,                        # 1..100
    purpose: str | None = None,
) -> dict[str, Any]

k.get_items(user_id: str, item_ids: Sequence[str], *, purpose: str | None = None) -> dict[str, Any]
k.item(user_id: str, item_id: str, *, purpose: str | None = None) -> dict[str, Any]
```

### 真实入参与出参示例

```python
page_data = k.items(
    "u_alex",
    kinds=["event"],
    subtypes=["health.*"],
    origins=["apple_watch"],
    time_range={"from": "2026-12-16T00:00:00+08:00", "to": "2026-12-17T00:00:00+08:00"},
    include_payload=True,
    page=1,
    page_size=10,
)
```
```json
{
  "items": [
    {
      "item_id": "itm_0mxpz46ji8t8ugcr8hs",
      "owner_app_id": "glasses-app",
      "owner_app_name": "glasses-app",
      "version": 1,
      "schema_version": "1.0",
      "kind": "event",
      "kind_version": "1",
      "subtype": "health.workout",
      "external_id": "wk-20261216-run",
      "occurred_at": "2026-12-16T07:30:00+08:00",
      "payload": {
        "value": 5.2,
        "unit": "km",
        "attributes": { "sport": "running", "avg_hr": 148 }
      },
      "source": { "origin": "apple_watch", "device_id": "aw-ultra" },
      "metadata": { "sync_batch": "morning" },
      "visibility": "app",
      "visibility_source": "declared",
      "created_at": "2026-12-16T10:14:23+00:00",
      "updated_at": "2026-12-16T10:14:23+00:00",
      "thread_id": "auto:health.workout",
      "processing": { "segmenting": "skipped" },
      "attributions": []
    }
  ],
  "page": 1,
  "page_size": 10,
  "total": 1,
  "has_more": false,
  "complete": true,
  "withheld": []
}
```

---

## 5. 纵切面二：成段观察检索（Segment Layer）

### 使用场景
- **消费自包含多模态切片**：当记忆层的叙事过于概括、而原始 Item 过于零散或冗长时，直接检索 `Segment` 可获得带顺序号 `seq`、客观标题与摘要、实时替换成最新人名的纯文本表达 `text`，以及包含图文音视频内容块（含毫秒区间 `time_ms` 与 `description`）的 `entries`；
- **按人物查历史交集**：传 `person_ids=["p_xxx"]`（或 `["me"]`）直接拉取该人物参与说话的所有有效片段；
- **两步渐进式披露（省 Token）**：先用 `segments(..., include_entries=False)` 读轻摘要目录，Agent 挑出目标 `segment_id` 后再调 `get_segments()` 读详细多模态 `entries` 与 `text`；
- **未切段类型防误查保护**：第一期全部 **8 种公开标准类型**（`conversation/{transcript.ambient, agent.session}`、`document/{note, doc}`、`media/{image, audio, video, file}`）均已接入观察层清洗切段并产出 `Segment`；若传入尚未配置切段的类型（如 `event/*`、`custom/*` 或暂缓未开放的细分 `subtype`），会直接抛出 `KristalError`（`code == "segmenting_not_supported"`, `numeric == 42203`，`details` 含 `unsupported` 与 `supported_scopes`），引导调用方改用 `k.items(...)` 查询。

### 方法签名

```python
k.segments(
    user_id: str,
    *,
    kinds: list[str] | None = None,
    subtypes: list[str] | None = None,          # 如 ["audio", "transcript.*"]
    owner_app_ids: list[str] | None = None,
    thread_ids: list[str] | None = None,
    observation_ids: list[str] | None = None,
    person_ids: list[str] | None = None,        # 支持 "me" 或人物 ID（自动展开合并进该人物的历史代号）
    time_range: Mapping[str, str] | None = None,
    include_entries: bool = True,               # False 时省略多模态 entries 和 text
    order: str = "desc",
    page: int = 1,
    page_size: int = 20,
    purpose: str | None = None,
) -> dict[str, Any]

k.get_segments(user_id: str, segment_ids: Sequence[str], *, purpose: str | None = None) -> dict[str, Any]
```

### 真实入参与出参示例

```python
# 第一步：按出场人物“陈明”查询音频成段目录（轻模式，不拉逐句正文）
seg_dir = k.segments("u_alex", person_ids=["p_0mxpz46jcz9yqqqrnot"], include_entries=False)

# 第二步：按选中的 segment_id 批量读取完整多模态块与纯文本表达
seg_detail = k.get_segments("u_alex", [seg_dir["segments"][0]["segment_id"]])

# 注意：若对仅保存在 Item 层而未配置切段规则的类型（如 custom/*、event/*）调 segments()，将抛出 42203 错误引导改查 k.items()
try:
    k.segments("u_alex", kinds=["custom"])
except KristalError as err:
    # err.numeric == 42203, err.code == "segmenting_not_supported"
    # err.details == {"unsupported": ["custom/*"], "supported_scopes": [...]}
    custom_items = k.items("u_alex", kinds=["custom"])
```

`get_segments()` 输出（含段序号 `seq`、渲染后的人名，以及 `entries[].content` 内自包含的 `audio` 块与 `time_ms`）：
```json
{
  "segments": [
    {
      "segment_id": "seg_978b0e0239000823251e3dd2",
      "observation_id": "obs_d6be416e87d66e85786a903f",
      "seq": 0,
      "owner_app_id": "glasses-app",
      "owner_app_name": "glasses-app",
      "kind": "media",
      "subtype": "audio",
      "time_range": ["2026-12-16T02:00:05+00:00", "2026-12-16T02:00:23+00:00"],
      "utc_offset": "+08:00",
      "entries": [
        {
          "at": "2026-12-16T02:00:05+00:00",
          "end_at": "2026-12-16T02:00:14+00:00",
          "speaker": "陈明",
          "role": "participant",
          "content": [
            {
              "type": "audio",
              "ref": { "blob_id": "blob_0mxpz46jey6chqtyvfb" },
              "mime_type": "audio/mp4",
              "time_ms": [5000, 14000],
              "description": "下周把多端上下文同步压测跑完。"
            }
          ],
          "source": { "item_id": "itm_0mxpz46jiqbyqqn2t3i", "locator": { "time_ms": [5000, 14000] } }
        },
        {
          "at": "2026-12-16T02:00:15+00:00",
          "end_at": "2026-12-16T02:00:23+00:00",
          "speaker": "我",
          "role": "user",
          "content": [
            {
              "type": "audio",
              "ref": { "blob_id": "blob_0mxpz46jey6chqtyvfb" },
              "mime_type": "audio/mp4",
              "time_ms": [15000, 23000],
              "description": "好，我今天先把本地文件流式接口定下来。"
            }
          ],
          "source": { "item_id": "itm_0mxpz46jiqbyqqn2t3i", "locator": { "time_ms": [15000, 23000] } }
        }
      ],
      "text": "[10:00:05] 陈明：下周把多端上下文同步压测跑完。\n[10:00:15] 我：好，我今天先把本地文件流式接口定下来。",
      "title": "media/audio 10:00–10:00",
      "summary": "[10:00:05] 陈明：下周把多端上下文同步压测跑完。\n[10:00:15] 我：好，我今天先把本地文件流式接口定下来。",
      "source_context": { "roles": ["participant", "user"] },
      "points": ["陈明：下周把多端上下文同步压测跑完。", "我：好，我今天先把本地文件流式接口定下来。"],
      "tags": ["media/audio"],
      "mentions": [
        { "person_id": "p_0mxpz46jcz9yqqqrnot", "confirmed": true, "name": "陈明" },
        { "person_id": "p_c5ebc273033cc52619cf", "confirmed": true, "name": "我" }
      ],
      "sources": [
        {
          "item_id": "itm_0mxpz46jiqbyqqn2t3i",
          "item_version": 1,
          "owner_app_id": "glasses-app",
          "owner_app_name": "glasses-app",
          "locator": { "time_ms": [5000, 23000] }
        }
      ],
      "visibility": "domain",
      "created_at": "2026-12-16T10:14:25+00:00"
    }
  ],
  "not_found": [],
  "complete": true,
  "withheld": []
}
```

---

## 6. 纵切面三 & 横切面：记忆检索与上下文组装（Memory & Context Layer）

### 使用场景
- **`context()`（Agent 首选统一入口）**：给定自然语言问题 `query`（及可选当前对话上文 `conversation`、时间范围、指定的 `memory_types` 列表，如 `["life_timeline", "social_graph", "mem0"]`），并行召回各切面、执行 RRF 融合与跨引擎精排去重，一次性返回按切面分组的 `ContextPackage`；
- **`memories()`（人生叙事时间轴浏览）**：在日历/时间线视图按 `day` / `month` / `year` 层级拉取叙事章节；
- **`social_graph()` / `social_memories()`（社交图谱视图）**：渲染以用户为中心的人物关系拓扑图 `{nodes, edges}`，或按亲疏层级（`core` / `close` / `familiar` / `distant`）浏览人物记忆卡片。

### 方法签名

```python
k.context(
    user_id: str,
    query: str | None = None,
    *,
    conversation: Iterable[Mapping[str, str]] | None = None,
    recipe: str | None = None,
    memory_types: list[str] | None = None,
    time_range: Mapping[str, str] | None = None,
    include_segments: bool | None = None,
    purpose: str | None = None,
) -> dict[str, Any]

k.memories(
    user_id: str,
    *,
    levels: list[str] | None = None,            # ["day"] | ["month"] | ["year"]
    time_range: Mapping[str, str] | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    include_segments: bool = False,
) -> dict[str, Any]

k.social_graph(user_id: str, *, tie_strengths: list[str] | None = None) -> dict[str, Any]

k.social_memories(
    user_id: str,
    *,
    tie_strengths: list[str] | None = None,
    relation_query: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    include_segments: bool = False,
) -> dict[str, Any]
```

### 真实入参与出参示例

```python
pkg = k.context(
    "u_alex",
    "跟陈明定了什么压测和接口计划？",
    memory_types=["life_timeline", "social_graph"],
    purpose="回答用户关于本周计划的提问",
)
```
```json
{
  "recipe": "default",
  "generated_at": "2026-12-16T10:14:28+00:00",
  "sections": [
    {
      "memory_type": "life_timeline",
      "complete": true,
      "memories": [
        {
          "memory_id": "mem_b5eac819e8f86e0891b25c19",
          "memory_type": "life_timeline",
          "version": 1,
          "content": "你的这一天：上午与陈明同步进度，约定下周跑完多端上下文同步压测，今天先定下本地文件流式接口。",
          "data": {
            "level": "day",
            "period": "2026-12-16",
            "title": "敲定文件流式接口与压测排期",
            "heat": 0.42,
            "highlights": [{ "segment_id": "seg_978b0e0239000823251e3dd2", "title": "与陈明对齐压测与接口" }]
          },
          "time_range": ["2026-12-16T02:00:05+00:00", "2026-12-16T02:00:23+00:00"],
          "mentions": [
            { "person_id": "p_c5ebc273033cc52619cf", "confirmed": true, "name": "我" },
            { "person_id": "p_0mxpz46jcz9yqqqrnot", "confirmed": true, "name": "陈明" }
          ],
          "identity_confirmed": true,
          "sources": [
            {
              "segment_id": "seg_978b0e0239000823251e3dd2",
              "title": "与陈明对齐压测与接口",
              "time_range": ["2026-12-16T02:00:05+00:00", "2026-12-16T02:00:23+00:00"],
              "items": [
                {
                  "item_id": "itm_0mxpz46jiqbyqqn2t3i",
                  "item_version": 1,
                  "owner_app_id": "glasses-app",
                  "owner_app_name": "glasses-app",
                  "locator": { "time_ms": [5000, 23000] }
                }
              ]
            }
          ],
          "sources_total": 1,
          "visibility": "domain",
          "created_at": "2026-12-16T10:14:26+00:00",
          "updated_at": "2026-12-16T10:14:26+00:00",
          "score": 0.9124
        }
      ]
    },
    {
      "memory_type": "social_graph",
      "complete": true,
      "memories": []
    }
  ],
  "complete": true,
  "withheld": []
}
```

---

## 7. 自顶向下全链路溯源（Provenance Trace）

### 使用场景
- 用户在 UI 点击某条记忆的“查看证据出处”，或 Agent 需要核实某条提炼结论对应的原话与原始报文时，调用 `k.trace(user_id, memory_id)` 一步返回 `{memories, segments, items, complete, withheld}`。

### 方法签名与示例

```python
evidence = k.trace("u_alex", "mem_b5eac819e8f86e0891b25c19")
# evidence["memories"] -> 该条记忆详情
# evidence["segments"] -> 支撑该记忆的观察段列表（含 entries 与原声 time_ms / 页码 pages）
# evidence["items"]    -> 段背后的原始 Item 列表（含完整原始 payload）
```

---

## 8. 人物图谱、审计与用户注销（Graph, Audit & Erasure）

### 方法签名

```python
k.persons(user_id: str) -> dict[str, Any]
k.person(user_id: str, person_id: str = "me") -> dict[str, Any]      # person_id="me" 读取用户本人及本我画像
k.audit(user_id: str, *, limit: int = 50, cursor: str | None = None) -> dict[str, Any]
k.delete_user(user_id: str) -> dict[str, Any]                        # 仅库模式 Kristal 直接调用；彻底清除全量数据与外部框架命名空间
```

### 示例

```python
me_card = k.person("u_alex", "me")
audit_logs = k.audit("u_alex", limit=10)
```

---

## 9. 端到端实战配方（Cookbooks）

### 配方 A：纯本地桌面记忆可视化 App（全量数据落本地、多模态原声切片播放）

```python
from pathlib import Path
from kristal import Kristal

with Kristal(data_dir="~/.local_memory_studio", app="studio") as k:
    # 1. 流式导入本地长会议录音并写入转写
    blob = k.put_blob(Path("~/Recordings/standup.m4a"), user_id="me_local", mime_type="audio/mp4")
    k.add(
        user_id="me_local",
        items=[{
            "schema_version": "1.0", "kind": "media", "kind_version": "1",
            "subtype": "audio", "external_id": "standup-1216",
            "occurred_at": "2026-12-16T09:30:00+08:00",
            "payload": {
                "media_type": "audio",
                "ref": {"blob_id": blob["blob_id"]},
                "transcript": {"segments": [
                    {"time_ms": [12000, 28000], "role": "user", "text": "今天把纵切面 SDK 文档发布出去。"}
                ]},
            },
        }],
    )
    k.flush()

    # 2. 顶部概览栏：查看本地存有哪些数据类型
    overview = k.catalog("me_local")

    # 3. 时间轴视图（Memory 层）+ 点击展开音频切片（Segment 层）+ 本地文件定位播放（Blob 层）
    seg_page = k.segments("me_local", kinds=["media"], page=1, page_size=20)
    for seg in seg_page["segments"]:
        for entry in seg["entries"]:
            for block in entry["content"]:
                if block["type"] == "audio" and block.get("ref"):
                    local_file = k.blob("me_local", block["ref"]["blob_id"])["path"]
                    start_ms, end_ms = block.get("time_ms", [0, 0])
                    print(f"播放本地文件 {local_file} 区间 {start_ms}ms ~ {end_ms}ms：{seg['title']}")
```

### 配方 B：同一用户跨多应用写入与权限隔离消费

```python
from kristal import Kristal

with Kristal(app="assistant", llm_provider="mock") as k:
    # 运维应用写入 domain 级共享日志；笔记应用写入 app 级私有笔记
    k.app("ops").add(
        [{"role": "user", "content": "v2.1 灰度错误率 0.1%，符合放量条件。", "at": "2026-12-16T10:00:00+08:00"}],
        user_id="u_dev", visibility="domain",
    )
    k.app("notes").add(
        items=[{
            "schema_version": "1.0", "kind": "document", "kind_version": "1",
            "subtype": "note", "external_id": "note-1",
            "occurred_at": "2026-12-16T10:01:00+08:00", "visibility": "app",
            "payload": {"content": [{"type": "text", "text": "季度复盘草稿"}]},
        }],
        user_id="u_dev",
    )
    k.flush()

    # assistant 默认可读 ops 的 domain 共享数据，而 notes 的 app 私有数据自动进入 withheld 待用户授权
    items_res = k.items("u_dev")
    assert len(items_res["items"]) == 1 and items_res["items"][0]["owner_app_id"] == "ops"
    assert items_res["complete"] is False and items_res["withheld"][0]["owner_app_id"] == "notes"
```

### 配方 C：任意可解析文件（PDF / Office / 表格 / 代码）一键导入成段

```python
from pathlib import Path
from kristal import KristalClient

with KristalClient("https://kristal.example.com", ak="ak_...", sk="sk_...") as kc:
    # 一行流式上传多页图文 PDF、Word 方案与 Excel 报表（自动提取正文/表格、过滤碎图标并将有效插图存为派生 Blob 走视觉理解）
    kc.add(
        media=[Path("./sharding-spec.pdf"), Path("./dr-plan.docx"), Path("./budget.xlsx")],
        subtype="file",
        title="Q4 存储双活评审材料包",
        user_id="u_alex",
    )

    # media/file 写入即闭合（silence=0），直接查询结构化成段切片（保留页码 pages 与文件序号 file_index）
    file_segs = kc.segments("u_alex", subtypes=["file"], order="asc")["segments"]
    for s in file_segs:
        print(s["seq"], s["title"], s["sources"])
```
