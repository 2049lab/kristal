> 已归档（2026-12-03）：已合入现行文档与代码；现行内容见 [../api.md](../api.md)、[../data-model.md](../data-model.md)。

# 设计提案：运行时基础设施扩展点（SPI）与生产级闭环补齐（0.1.0 定版准备）

- **状态**：评审中（Draft）
- **日期**：2026-12-03
- **范围**：`kristal` 开源内核阶段一定版（`v0.1.0`）前的运行时插件化扩展接口、协议缺口补齐与生产级稳定性修复

---

## 1. 背景与要解决的问题

Kristal 的定位是“开箱即用的单核记忆框架”：本地开发与轻量部署零配置退回 SQLite / 进程内队列 / 本地文件，标准多副本部署使用公网通用组件（MySQL + Redis Streams + S3 + Milvus）；同时，当下游服务把 `kristal` 作为固定版本的 Python 依赖包嵌入自有基础设施（如托管消息队列、服务发现连接池、密钥管理系统、统一网关链路头）时，应当**只写薄适配层、零侵入复用完整内核**，无需分支拷贝（fork）任何业务、存储与流水线代码。

结合对当前代码库的全量走查与压测，梳理出需要在 `v0.1.0` 定版前收口的 **3 类现状问题**：

### 1.1 运行时基建扩展边界硬编码（SPI 缺口）
1. **任务队列绑定死 `RedisTaskQueue`**：
   - `starter/runtime.py` 的 `resolve_plan()` 与 `_pipeline()` 将集群模式队列写死为 `pipeline == "redis"`（`RedisTaskQueue`）；
   - `starter/worker.py` 的 `Worker.__init__` 强校验 `rt.plan.pipeline == "redis"`；
   - 若外部部署环境使用独立消息队列（如 Pulsar / Kafka / RocketMQ 实现了 `domain.ports.TaskQueue`）或通过自定义服务发现构造 `Redis` 连接池，目前无法通过公开入口注入 `create_app()` / `build_runtime()` / `Worker`。
2. **HTTP 链路追踪头与响应包字段名不可配置**：
   - `infrastructure/telemetry/trace.py`、`starter/web/middleware.py`、`starter/web/envelope.py` 硬编码请求/响应头 `X-Trace-Id` 与响应体字段 `trace_id`；
   - 当服务挂在已有统一网关与日志采集体系之后时，调用方与网关往往要求沿用既有链路标识名，缺少配置级透传能力。

### 1.2 协议已声明但代码未落地的缺口（协议与实现偏差）
逐项核对 `docs/api.md`、`docs/data-model.md` 与 `src/kristal/` 现有实现，存在两处协议缺口：
1. **委托账号注销接口与延迟复查闭环缺失**：
   - `docs/api.md` §6 已定义 `POST /v1/users:delete`（仅限 `strict` 签名模式下由白名单账号服务调用，删除 `X-User-Id` 名下全部数据并记审计 `users.delete`，支持不带 `X-User-Id` 查询 `GET /v1/data/deletions/{deletion_id}`），且 §13 明确规定“注销后 10 分钟内会再删一遍，清理注销瞬间仍在执行的异步任务写回的派生数据”；
   - 当前代码仅实现了管理端同步单次删除 `POST /admin/v1/users:delete`，缺少业务端 `POST /v1/users:delete`、`user_deletion_apps` 配置以及异步 `user.erase_recheck` 任务。
2. **人物样本批量查询分页与存储定位信息缺失**：
   - 转写服务在会话前调用 `POST /v1/person/samples:list` 拉取用户及周围人物声纹/人脸样本时，当前未支持按人物分页（`offset` / `page_size` → `total` / `next_offset`），人物较多时一次性签名全部样本 URL 开销随人数线性膨胀；
   - 当同桶受信服务直接按存储位置读取样本对象时，`SampleOut.download` 缺少对象所在的 `bucket` 与 `object_key`（`BlobStorage` 缺少统一的 `location(blob)` 方法）。

### 1.3 走查与全量压测发现的生产级 Bug
1. **Redis 连接池高并发耗尽（已在当前分支修复，需补回归单测）**：
   - `infrastructure/clients/redis.py` 原使用非阻塞 `ConnectionPool` 且硬编码 `max_connections=50`；当 4 条队列消费线程持有阻塞连接（`xreadgroup`），叠加分布式锁续期线程与大批量写入投递时，高并发下触发 `IndexError: pop from empty list (Too many connections)`。
2. **用户注销时的对象存储删除顺序隐患（孤儿文件泄漏）**：
   - `application/platform/admin.py` 的 `delete_user` 当前先执行数据库 `DELETE`（`blobs.delete_user`、`people.delete_user`、`items.delete_user`），再循环调用对象存储 `blob_storage.remove` 与 `media.delete`；
   - 一旦对象存储在删除中途出现瞬时网络抖动报错，数据库元数据已被清空，调用方重试注销时再也找不到对象引用，导致对象存储永久残留孤儿文件。
3. **`PersonOut.source` 枚举遗漏 `"memory"`**：
   - 新增社交图谱记忆后，`kristal_persons.source` 会写入 `"memory"`（由社交图谱记忆自动准入的人物），但 `api/graph/persons.py` 中 `PersonOut.source` 的类型注解仍停留在 `Literal["user", "imported", "inferred"]`，漏掉了 `"memory"`。

---

## 2. 开发目标与非目标

### 2.1 目标
1. **零侵入外部扩展（Clean SPI）**：下游服务仅通过 `kristal` 公开的 `Settings`、`Infra`、`TaskQueue` 协议与 `create_app` / `build_runtime` / `Worker` 参数即可接入自定义消息队列、自定义 Redis 连接池、外部密钥注入与自定义链路头，无需修改或拷贝任何内部模块。
2. **协议 100% 闭环对齐**：完整落地 `POST /v1/users:delete` + `EraseRecheck` 延迟复查，以及 `POST /v1/person/samples:list` 按人分页 + 样本对象位置返回，确保对外契约无回退、向前兼容。
3. **生产级健壮性**：修复注销对象清理顺序、补齐 `PersonOut.source` 枚举、固化 Redis 连接池并发测试与全存储契约测试，达到发布并锁定 `kristal == 0.1.0` 的质量标准。

### 2.2 非目标
- **绝不引入任何私有或特定厂商依赖**：`kristal` 仓库内不出现任何私有 SDK、内部域名、特定平台环境变量或专有组件名；所有新增扩展点均为纯 Python 协议（`Protocol`）与通用配置项。
- **不破坏现有默认行为**：不传新增参数时，所有配置项默认值、HTTP 协议默认字段（`X-Trace-Id` / `trace_id`）、本地库模式（`Kristal()`）与 CLI（`kristal serve` / `kristal-worker`）行为 100% 保持不变。

---

## 3. 详细设计

### 3.1 运行时基础设施扩展点（SPI）

#### 3.1.1 自定义 `Infra` 与外部 `TaskQueue` 注入
1. **队列模式扩展（`pipeline="external"`）**：
   - `Settings.pipeline` 允许取值 `"auto" | "off" | "local" | "redis" | "external"`；
   - 当调用方向 `build_runtime(..., infra=custom_infra, task_queue=custom_queue)` 或 `create_app(settings, infra=custom_infra, task_queue=custom_queue)` 传入已实现 `domain.ports.TaskQueue` 的 `task_queue` 实例（且 `pipeline` 为 `"external"`，或在 `"auto"` 下自动识别外部队列）时：
     - `resolve_plan()` 判定为 `Plan(storage="mysql", pipeline="external", deployment="cluster")`，同样强校验必须具备共享 `mysql`、`redis`（用于去重/分布式锁/票据）与 `s3`；
     - `_pipeline()` 直接使用外部传入的 `task_queue` 装配 `Dispatcher`，不再创建 `RedisTaskQueue`。
2. **`Worker` 与车道选择解耦**：
   - `starter/worker.py` 的 `Worker` 支持 `rt.plan.pipeline in ("redis", "external")`；
   - `worker_lanes(s, available_lanes=None)` 支持外部队列声明当前已启用的队列名集合（例如只配了 `rt, bulk` 时默认只启动这两个车道的消费线程，未配 `heavy-*` 时由队列自身回退到同车道主队列）。
3. **Redis 客户端协议化**：
   - `Infra.redis` 接受任意满足最小鸭子类型协议的对象（提供 `.client`、`.key(*parts)`、`.ping()`、`.close()`），便于外部使用自定义服务发现连接池替换默认 `Redis.from_url`。

#### 3.1.2 可配置的链路追踪头与响应字段
- 在 `Settings` 新增两个配置项（环境变量 `KRISTAL_TRACE_HEADER`、`KRISTAL_TRACE_FIELD`）：
  - `trace_header: str = "X-Trace-Id"`（校验为非空合法 HTTP Header 名）
  - `trace_field: str = "trace_id"`（校验为合法标识符 `^[A-Za-z_][A-Za-z0-9_]*$`，防止破坏 JSON 结构）
- `setup_telemetry(s)` 启动时同步到 `infrastructure.telemetry.trace`（更新激活的 `HEADER` 与 `FIELD`）；
- `middleware.py`、`envelope.py`、`app.py`（`/healthz` 及 OpenAPI 文档描述）统一通过 `trace.HEADER` 与 `trace.FIELD` 读取，不再写死常量。

---

### 3.2 委托用户注销与异步复查闭环（`erasure`）

新增 `application/platform/erasure.py` 与 `starter/web/controllers/platform/users.py`：

1. **安全删除顺序（防孤儿文件泄漏）**：
   - `BlobRepo.delete_user(domain, user, remove_object=None)` 与 `PersonService.delete_user(domain, user, remove_sample=None)` 支持在删除数据库元数据行**之前**逐个执行外部对象删除回调；
   - `erase_user(ctx, domain, user)` 严格按「样本媒体对象 → 人物表 → Blob 对象文件 → Blob 表 → 原文 Item 表 → 授权/票据/令牌 → 全部派生层（含 `life_timeline`、`social_graph` 线索与状态、外部记忆框架 `on_user_deleted`、向量库）」顺序执行。若对象存储失败抛出异常，数据库记录仍在，重试可完整清理。
2. **委托注销接口 `POST /v1/users:delete`**：
   - `Settings` 新增 `user_deletion_apps: list[str] = []`（环境变量 `KRISTAL_USER_DELETION_APPS`）；
   - `auth.py` 新增 `user_deleter` 依赖：仅在 `auth_mode == "strict"` 下开放，强制校验完整 AK/SK 签名（拒绝 Bearer 令牌、拒绝非空请求体、要求 `X-User-Id` 非空且 `app_id in settings.user_deletion_apps`），且不触发 `touch_me`；
   - 删除记录写入 `_app_id` 与 `_domain`，写入审计 `users.delete`，返回 `202 {"deletion_id": "del_..."}`；发起方可通过 `GET /v1/data/deletions/{deletion_id}`（不带 `X-User-Id`）查询进度。
3. **10 分钟延迟复查任务 `EraseRecheck`（`user.erase_recheck`）**：
   - `Settings` 新增 `pipeline_erase_recheck_seconds: float = 600`（`PipelineConfig.erase_recheck_seconds`）；
   - 管理端 `/admin/v1/users:delete` 与业务端 `/v1/users:delete` 共用 `erase_user` + `schedule_recheck`；
   - 当生产链路启用时，向 `bulk` 车道投递延迟任务 `user.erase_recheck`（持锁 `erase:{domain}:{user}`）：执行时先检查 `reused()`（若注销后该用户又新写入了 `Item`、手动注册了 `source="user"` 人物或上传了 `anchor` 样本，视为新注册用户跳过）；否则再次调用 `erase_user` 清掉在途任务写回的残留派生数据。

---

### 3.3 人物样本分页与存储定位信息补齐

1. **`BlobStorage.location(blob) -> tuple[str, str]`**：
   - 在 `domain/capture/repositories.py` 的 `BlobStorage` 协议新增 `location(blob) -> tuple[str, str]`，返回 `(bucket, object_key)`：
     - `S3BlobStorage`：返回 `(s3.bucket_name, external_key or s3.object_key(blob_id))`；
     - `LocalBlobStorage`：返回 `("local", external_key or blob_id)`；
     - `MemoryBlobStorage`：返回 `("mock", external_key or blob_id)`。
2. **`SampleDownload` 与 `POST /v1/person/samples:list` 分页**：
   - `api/graph/persons.py` 新增 `SampleDownload(DownloadTarget)`，包含 `url`、`expires_at`、`bucket`、`object_key`，用于 `GET /v1/person/{person_id}/samples` 与 `POST /v1/person/samples:list`；
   - `SamplesListRequest` 新增可选字段 `offset: int = 0`（`>= 0`）、`page_size: int = 50`（`1..200`）；
   - `SamplesListResponse` 新增 `total: int`（有匹配样本的人物总数）与 `next_offset: int | None`（下一页偏移，到底为 `None`），仅对当页切片内的人物样本生成签名下载链接；
   - 同步更新 `docs/api.md` 与 `docs/data-model.md`。

---

### 3.4 生产级 Bug 修复清单

| 编号 | 位置 | 问题 | 修复方式 |
|---|---|---|---|
| B1 | `infrastructure/clients/redis.py`、`starter/infra.py` | 固定 `max_connections=50` + 非阻塞连接池，多车道阻塞消费叠加并发锁续期时耗尽报错 | 使用 `BlockingConnectionPool(timeout=10)`，并按 `max(128, workers * 3 + 64)` 动态计算连接池大小 |
| B2 | `api/graph/persons.py` | `PersonOut.source` 缺少 `"memory"` 字面量 | 补齐为 `Literal["user", "imported", "memory", "inferred"]`，并与 `domain/models.py` 保持枚举同步测试 |
| B3 | `application/platform/admin.py`、`capture.py`、`graph.py` | 注销先删库再删对象存储，存储故障重试后留下孤儿文件 | 先经回调删除对象存储文件，全部成功后再删元数据表 |
| B4 | `domain/graph/profile_prompts.py` | 章节标记 `【思考流程】` 与下方 `[1.找信号]` 括号体例不一致 | 统一为 `[思考流程]` |

---

## 4. 变更文件与拆分计划

为保证历史清晰、易于 Review，阶段一分 **3 个独立步骤**在 `kristal` 完成：

1. **Step 1：收尾并合入 `feat/workbench`**
   - 包含记忆工作台全套前后端、文档（`docs/api.md` §14）、打包配置以及 B1（Redis `BlockingConnectionPool` + 动态连接池大小修复与单测），合入 `main`。
2. **Step 2：新拉分支 `feat/runtime-spi` 实现本提案全部内容**
   - 更新协议与配置模板：`docs/api.md`、`docs/data-model.md`、`.env.template`、`kristal.toml.template`；
   - 落地 SPI：`starter/config.py`、`starter/infra.py`、`starter/runtime.py`、`starter/worker.py`、`starter/web/{app,middleware,envelope}.py`、`infrastructure/telemetry/trace.py`；
   - 落地注销与样本分页：`application/platform/{erasure,admin}.py`、`starter/web/{auth.py,controllers/platform/users.py}`、`api/graph/persons.py`、`application/graph/{persons,service}.py`、`domain/capture/repositories.py`、`infrastructure/{memory/capture.py,storage/local_blobs.py,storage/s3_blobs.py,storage/mysql/capture.py,storage/mysql/graph.py}`；
   - 归档本提案至 `docs/archive/2026-12-03-runtime-spi-and-parity.md`。
3. **Step 3：全量回归、定版 `0.1.0` 并打 Git Tag**
   - 通过 `pyflakes`、内存全量 `pytest`、`KRISTAL_TEST_STORAGE=sqlite pytest`、`scripts/flow_check.py`；
   - 更新 `pyproject.toml` 与 `src/kristal/__init__.py` 版本号为 `0.1.0`，构建 wheel 校验（`python -m build`），合入 `main` 并打 `v0.1.0` Tag。

---

## 5. 测试验证方案

1. **自定义 SPI 注入单测（`tests/test_runtime_spi.py`）**：
   - 构造自定义 `TaskQueue`（内存模拟外部 MQ）与自定义 Redis 包装器注入 `create_app` + `Worker`，跑通写入 → T1–T4 → 读取闭环；
   - 配置自定义 `trace_header` 与 `trace_field`，验证正常响应（`EnvelopeRoute`）、错误响应（400/401/404/500）及 `/healthz` 均返回配置的键名与响应头。
2. **委托注销与故障恢复单测（`tests/test_erasure.py`）**：
   - 验证 `POST /v1/users:delete` 严格签名校验、白名单拦截、空请求体约束、审计记录、`GET /v1/data/deletions/{id}` 归属隔离；
   - 模拟对象存储抛 `OSError`，验证元数据保留且恢复后重试可彻底清理；
   - 模拟注销瞬间在途任务写回派生数据（含 `social_graph` 线索与记忆），推进时钟触发 `EraseRecheck`，验证残留清零；以及注销后用户重新写入数据时 `EraseRecheck` 不误删新数据。
3. **样本分页与对象定位单测**：
   - 验证 `POST /v1/person/samples:list` 的 `offset` / `page_size` 翻页不重不漏，以及 `download.bucket` / `download.object_key` 在 Memory、Local、S3 三种后端下均正确返回。
