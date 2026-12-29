# 业务日志与大模型调用日志

管两件事：业务日志（loguru，终端 + 文件，可选 JSON），大模型调用（可选上报 langfuse）；两边用同一个链路 ID `trace_id` 串起来。
默认记完整内容：排查记忆为什么写成这样，需要看到当时的原文、模型输入输出；生产环境按需调日志级别和保留时间。
代码：`infrastructure/telemetry/`（`trace.py` 链路 ID 和上下文、`logs.py` 业务日志、`langfuse.py` 大模型调用日志）、
`starter/log_setup.py`（sink、patcher）、`starter/web/middleware.py`（接口入参出参）、`application/pipeline/tasks.py`（任务）、
`infrastructure/llm/`（大模型调用）。

## 1. 链路 ID `trace_id`

| 场景 | 用哪个 ID |
|---|---|
| 接口请求 | 请求头 `trace_id` 合规（1–128 个字母、数字或 `_` `-` `.` `:`）就沿用；否则生成 32 位小写十六进制（uuid4）。响应头、响应体都返回（[api §1.2](../api.md#12-基本约定)） |
| 请求引发的后台任务 | 任务便签的 `trace` 字段带着发起它的 `trace_id`，T1 → T2 → T3 → T4 → 画像、向量索引一路沿用 |
| 巡检补投 | 每个分片的一次巡检生成一个新 ID，这次补投的任务都用它 |
| 启动、后台线程里不属于任何请求的日志 | 空 |

- ID 放在上下文变量里（`telemetry.trace.bind`）：中间件在请求入口绑定，分发器在执行任务前绑定；同一个请求里的每条日志都自动带上，业务代码不用传。
- 线程池不会自动带上下文变量：读路径的并行召回、超时调用（`application/memory/retrieval.py`）提交时用 `telemetry.trace.carry` 包一层。新加线程池也要这样做，否则那个线程里的日志没有 ID。
- 一个任务可能合并了多次请求的信号（去重、防抖）：同一个对象已有一张便签在途时，后来的请求不再投递，执行的那张沿用最早投出它的请求的 ID。
  去重标记的值就是在途便签的 trace_id，后来的请求合并时日志写明 `合并进去…后续处理请按 trace_id=<A> 查`（数据里的 `merged_into_trace`），
  按后来的请求 ID 查到这一行，再按 A 查后续。反过来（按 A 找合并进来的请求）不记，需要时按任务日志里的对象 ID（`observation_id`、单元、`memory_id`）查。

## 2. 业务日志

### 2.1 输出到哪

`starter/log_setup.py` 装 sink：终端（stderr），加 `{KRISTAL_LOG_DIR}/kristal.log`（10 MB 滚动，保留 14 天）；`KRISTAL_LOG_JSON=true` 时终端输出
JSON（每条带 `trace_id`），给日志平台采集。级别 `KRISTAL_LOG_LEVEL`（默认 INFO：记完整的请求、响应和模型输入输出；
生产环境调成 WARNING 可以省下整理日志的 CPU，单进程读吞吐约高一倍）。关掉的级别不做脱敏和序列化。
loguru 的全局 patcher 用上下文变量里的 ID 填 `trace_id`。库形态不改调用方的 loguru 配置，只把 Kristal 自己的日志写进
`{KRISTAL_DATA_DIR}/logs/kristal.log`（[README](../../README.md)）。

### 2.2 每条业务日志的格式

```
[<流程> · <环节>] <在做什么，白话一句> | <完整数据 JSON>
```

- **流程**：接口是“接口名（方法 路径）”，如 `上下文包（POST /v1/context:query）`；任务是任务的中文名，如 `T2 切段`、`T4 生成记忆`、`人物画像`（`application/pipeline/tasks.FLOWS`）。由入口绑定在上下文里，之后的日志自动带上。
- **环节**：这个流程里的第几步，如 `1 收新素材`、`6 理解`、`大模型调用`；写日志的地方给出。
- **在做什么**：给排查的人看的一句话，写清楚结论（“切成 2 段，1 段留在尾部等后续素材”），不只写“完成”。
- **数据**：这一步的输入、输出、中间结果，**完整、不截断**：原文、段的正文、模型的输入输出、记忆的正文、候选和分数都原样记。
  JSON 序列化：dataclass、Pydantic 模型、枚举、时间、集合都展开成普通 JSON。

一条日志的数据超过 `KRISTAL_LOG_LINE_MAX_CHARS`（默认 16000 字符 `【初值】`，按全中文约 48 KB，低于常见日志平台的单行上限）时**拆成多行**，
每行带 `第 i/n 行` 和同一个 `log=<6 位>`，按顺序拼起来就是完整的 JSON，不丢内容。

### 2.3 记哪些

| 哪里 | 记什么 |
|---|---|
| 每个接口（`middleware` 一个切面，controller 不用写） | **所有接口**（业务、管理、文件存储、healthz、文档页）：入参是方法、路径、查询参数、请求头、请求体；出参是状态码、耗时、app、用户、响应头、响应体。JSON 原样记，文件内容、HTML 页面只记大小和 sha256 |
| 每个任务（分发器） | 投递：任务便签、延迟；开始：便签、第几次；结束：耗时；跳过、锁忙、限速、失败（附异常栈）、反复失败 |
| 每个业务流程的每个环节 | 写入、T1–T4、向量索引、归事件、整理事件线、人物任务、上下文包、人生叙事读取、人物、授权等：每一步的输入、判断、输出 |
| 每次大模型调用（`infrastructure/llm`） | 请求体（system、user 消息全文，模型参数）、第几次、状态码、耗时、返回全文、token 数、`finish_reason`；输出不合格时的原因和原文；解析后的结果 |
| 向量、精排 | 向量化的全部文本、条数和维度（向量本身不记）；精排的问题、全部候选文本、每条分数 |

### 2.4 不记什么

| 什么 | 怎么处理 |
|---|---|
| 密钥、令牌、签名 | 键名是 `authorization`、`x-signature`、`x-admin-token`、`cookie`、`sk`、`secret`、`secret_key`、`password`、`api_key`、`token`、`access_token`、`refresh_token` 等的值写成 `***`；模型客户端的认证头不进日志 |
| 预签名 URL 的签名 | URL 里的 `X-Amz-Signature`、`X-Amz-Credential`、`X-Amz-Security-Token`、`Signature`、`OSSAccessKeyId` 等参数的值写成 `***`，地址、对象 key 和过期时间保留 |
| 文件内容、二进制 | 只记字节数和 sha256（本地文件存储的上传下载、非 JSON 的请求体和响应体） |
| 向量 | 只记条数和维度 |
| 用户正文与模型输入输出（开启 `KRISTAL_PRIVACY_MODE=redact` 时） | 当前链路用户不在 `KRISTAL_DEBUG_ALLOWLIST_USERS` 白名单时，所有非结构化元数据键的字符串值（请求/响应正文、分段与记忆文本、人物姓名/画像、模型输入输出）统一脱敏为 `[REDACTED len=N]`，保留对象 ID、耗时、状态码、阶段、Token 用量与结构层次供工程排障 |

## 3. 大模型调用日志（langfuse）

- **按功能成组**：一次请求、一个任务里的模型调用挂在同一个 span 下，span 的名字是接口名（如 `读取上下文包（POST /v1/context:query）`）或任务名加处理的对象（如 `T4 生成记忆 · day:2026-11-11`、`人物画像 · p_xxx`、`T2 切段 · obs_xxx`）。第一次调模型时才建，没调模型的请求、任务不留空组；同一个任务里并行的调用（线程池）共用这一组。
- 每次调用模型（一次 HTTP 请求，含它自己的网络重试）是一条 generation：名字是提示词的任务名（如 `life_timeline.day`、`person.profile.user`、`observation.understand`），输出不合格、带着原因重问的那次叫 `<任务名> · 重问 N`；向量化分 `embedding.query`（检索的问题）和 `embedding.document`（写索引），精排是 `rerank`。
  输入是请求的 messages（签名已去掉），输出是返回全文，带模型名、模型参数、token 用量、耗时；元数据里有阶段、模型配置名、
  `trace_id`、所在的流程、任务便签。失败的调用 level 为 ERROR，附状态码和原因。向量化是 embedding，精排是 span。
- **trace ID 由 `trace_id` 定**：本身是 32 位小写十六进制就直接用（服务生成的都是），否则用 `Langfuse.create_trace_id(seed=trace_id)` 算出一个固定的。
  所以一次请求和它引发的全部后台任务里的模型调用都在 langfuse 的同一个 trace 下；trace 的 user 是 `账号域:用户`。
- 不用 OTel 的“当前 span”：每条 generation 直接挂到 trace ID 上，不依赖线程上下文，线程池、消费线程里都不会串到别的请求。
- **标签**：每个 trace 打标签 `kristal`，元数据里带 `service: kristal`，和别的服务共用一个项目时按标签筛。
- 没装 `kristal[langfuse]` 或没配凭证（`KRISTAL_LANGFUSE_PUBLIC_KEY`、`KRISTAL_LANGFUSE_SECRET_KEY`）就关闭，所有调用都是空操作；
  上报失败只记一条 warning，不影响业务。进程退出时冲出缓冲。单测里强制关闭（`tests/conftest.py`）。

| 配置 | 说明 |
|---|---|
| `KRISTAL_LANGFUSE_PUBLIC_KEY`、`KRISTAL_LANGFUSE_SECRET_KEY` | 项目的公钥、私钥 |
| `KRISTAL_LANGFUSE_HOST` | 留空用 SDK 的默认地址（Langfuse Cloud）；自建的 langfuse 填它的地址 |
| `KRISTAL_LANGFUSE_ENVIRONMENT` | 环境名，默认 `local` |
| `KRISTAL_LANGFUSE_RELEASE` | 版本标，可空 |

## 4. 开发约定

- 业务代码写日志用 `telemetry.logs.step(环节, 在做什么, **数据)`，不直接拼 `logger.info`；数据给原对象，序列化、脱敏、拆行由它做。
- 新的流程（新任务、新接口）在入口绑定流程名：任务在 `tasks.FLOWS` 里登记中文名；接口的流程名取路由的 `summary`，不用另写。
- 新加的外部调用（新模型、新服务）在客户端里记完整的请求和返回，敏感头不进日志。
- 日志量：转写、叙事都按全文记，一次完整的录音 → 叙事链路会有几百 KB 日志；这是有意的取舍，不要为省日志量截断。
