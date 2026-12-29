<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/kristal-banner.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/kristal-banner-light.svg">
  <img alt="Kristal · 一段记忆，多个切面" src="docs/assets/kristal-banner-light.png" width="100%">
</picture>

<p align="center">
  <strong>Kristal 是一个开源 AI 上下文框架，支持跨应用、跨设备共享长期记忆。</strong><br>
  每个数据源只需接入一次。多个记忆内核共用一套 Context API、权限规则和审计机制。
</p>

<p align="center">
  <a href="#快速上手"><img src="https://img.shields.io/badge/%E5%BF%AB%E9%80%9F%E4%B8%8A%E6%89%8B-3776AB?style=flat-square&amp;logo=python&amp;logoColor=white&amp;labelColor=555" alt="快速上手"></a>
  <a href="#记忆切面"><img src="https://img.shields.io/badge/%E8%AE%B0%E5%BF%86%E5%88%87%E9%9D%A2-00896B?style=flat-square&amp;logo=databricks&amp;logoColor=white&amp;labelColor=555" alt="记忆切面"></a>
  <a href="#公开评测"><img src="https://img.shields.io/badge/%E5%85%AC%E5%BC%80%E8%AF%84%E6%B5%8B-7053BA?style=flat-square&amp;logo=speedtest&amp;logoColor=white&amp;labelColor=555" alt="公开评测"></a>
  <a href="docs/README.md"><img src="https://img.shields.io/badge/%E6%96%87%E6%A1%A3-2E79B5?style=flat-square&amp;logo=github&amp;logoColor=white&amp;labelColor=555" alt="文档"></a>
  <a href="contribution.md"><img src="https://img.shields.io/badge/%E5%8F%82%E4%B8%8E%E8%B4%A1%E7%8C%AE-C45132?style=flat-square&amp;logo=git&amp;logoColor=white&amp;labelColor=555" alt="参与贡献"></a>
  <a href="README.md"><img src="https://img.shields.io/badge/English-49525F?style=flat-square&amp;logo=googletranslate&amp;logoColor=white&amp;labelColor=555" alt="English"></a>
</p>

## 快速上手

Python 3.11 / 3.12 · MIT · Pre-alpha

```bash
pip install kristal

# 按需安装可选外部记忆内核或 HTTP 服务端
pip install "kristal[timem]"
pip install "kristal[server]"
```

智能体一次查询 `runbook` 的发布规则和 `ops` 的部署日志。使用本地 SQLite 和模拟模型，无需 API 密钥。

```python
from kristal import Kristal

records = {
    "runbook": [
        {"role": "user", "content": "灰度满 24 小时且错误率低于 0.5% 才能全量。"},
        {"role": "user", "content": "每天只有 10:00 和 16:00 两个全量发布窗口。"},
    ],
    "ops": [
        {"role": "user", "content": "周四 09:00，v2.0 开始灰度。"},
        {"role": "user", "content": "周四 15:00，部署修复版本，灰度重新计时。"},
        {"role": "user", "content": "周五 10:00，当前错误率为 0.2%。"},
    ],
}
query = "周五 10:00 能全量发布 v2.0 吗？如果错误率不变，最早能赶上哪个发布窗口？"

with Kristal(app="agent", llm_provider="mock") as k:
    for app, msgs in records.items():
        k.app(app).add(msgs, user_id="release", external_id="v2", visibility="domain")
    if not k.flush():
        raise TimeoutError("等待记忆生成超时")
    ctx = k.context("release", query, memory_types=["life_timeline"])
    for hit in ctx["sections"][0]["memories"]:
        for item in k.trace("release", hit["memory_id"])["items"]:
            for msg in item["payload"]["messages"]:
                print(item["owner_app_id"], msg["content"][0]["text"])
```

代码通过 `context()` 检索记忆，再用 `trace()` 打印 5 条原始消息及其来源。模拟模型不生成发布决策。

**最早可在周五 16:00 全量发布。** 周五 10:00 的错误率已达标，但距上次重启只有 19 小时。灰度在 15:00 满 24 小时，下一次发布窗口是 16:00。

<details>
<summary>SDK 接口与模型配置</summary>

两个应用设置了 `visibility="domain"`，同一账号域内具备相应读取权限的应用可以访问这些记录。

| SDK 接口 | 功能 |
| --- | --- |
| `add()` | 保存原始记录，异步生成记忆 |
| `flush()` | 等待后台生成可检索的记忆 |
| `context()` | 并行检索指定切面，返回一份上下文包 |
| `trace()` | 追溯内置记忆的来源片段和原始记录 |

默认数据目录为 `~/.kristal`。接入真实模型时，移除 `llm_provider="mock"`，设置 `OPENAI_API_KEY` 或通过 [`kristal.toml`](kristal.toml.template) 配置模型。

</details>

## 记忆切面

Kristal 支持 8 类标准多模态输入（`conversation/transcript.ambient`、`conversation/agent.session`、`document/note`、`document/doc`、`media/image`、`media/audio`、`media/video` 以及支持 PDF/Office/HTML/EPUB/代码的 `media/file`），统一清洗切分为中立、可溯源的观察段 **Segment**（含来源语境 `source_context`、标题、摘要、事件级独立要点 `points` 与原文 `entries`/`text`）。

在记忆消费前，公共 **JEV 认知透镜** 会根据每个已启用记忆切面声明的关注维度自动判定每段素材的消费深度：
- `none` —— 与该切面无关（如纯外部参考文档或对社交图谱无意义的纯代码调试），直接跳过，零下游模型开销；
- `index` —— 仅消费轻量级 `points`、`summary` 与来源背景（自动滤除冗长代码或噪音原文）；
- `full` —— 同时消费完整一手原话与结构化要点指引。

读取时，应用按任务选择切面，通过一次查询获取跨来源、跨内核的上下文。

<picture>
  <source media="(prefers-color-scheme: dark)" type="image/svg+xml" srcset="docs/assets/kristal-flow.svg">
  <source media="(prefers-color-scheme: light)" type="image/svg+xml" srcset="docs/assets/kristal-flow-light.svg">
  <img alt="不同来源的数据经分段后由多个记忆内核独立建模，应用按权限查询并获取上下文包。" src="docs/assets/kristal-flow-light.gif" width="100%">
</picture>

### 上下文组装

应用通过 `context()` 或 [`POST /v1/context:query`](docs/api.md#post-v1contextquery) 指定查询内容、时间范围和记忆切面。常用的切面组合、返回条数和检索参数可以保存为应用级[上下文配方](docs/data-model.md#contextrecipe)。

Kristal 按调用方权限并行检索各切面，按需对检索结果重排和去重。返回的 [`ContextPackage`](docs/data-model.md#contextpackage) 按记忆类型分组，在读取时生成，不单独存储。

<details>
<summary>检索、去重与冲突处理</summary>

- `memory_types` 指定本次查询的切面及返回顺序，优先于配方中的默认选择。
- `include_segments` 附带应用有权读取的原文片段和多模态附件引用。
- `dedup` 在带查询文本的请求中合并外部内核的相似结果，保留数值不同或语义相反的记录。
- `conflict_segments` 与 `dedup` 配合使用。若不同内核对同一片段的提取结果存在冲突，应用可取回有权读取的原文进行核对。

</details>

### 可插拔记忆内核

各内核保留自己的存储和检索逻辑。新增或替换内核时，应用侧的查询接口、权限校验和审计流程保持一致。

| 内核 | 建模能力 | 接入方式 |
| --- | --- | --- |
| Life Timeline | 事件与多粒度时间线 | 内置 |
| Social Graph | 人物、关系与共同经历 | 内置 |
| [TiMem](https://github.com/2049lab/timem) | 多模态时序演化片段与版本化证据 | Python 库（`kristal[timem]`，按命名空间独立 SQLite） |
| Mem0 | 独立事实与偏好 | Python 库（`kristal[mem0]`）或 HTTP |
| Graphiti | 实体关系及其有效时间 | Python 库（`kristal[graphiti]`），连接 FalkorDB 或 Neo4j |
| Hindsight | 归纳结果及其支持证据 | HTTP |
| 自定义 | 领域模型与检索策略 | 实现并注册 [`MemoryModel`](src/kristal/domain/memory/base.py) |

任何支持写入、检索和按命名空间清理数据的开源记忆框架，都可通过 [`ExternalMemoryModel`](docs/internals/external-memory.md) 接入。

<details>
<summary>自定义数据源与内核配置</summary>

`kind` 定义数据形态，`subtype` 区分业务类型。应用按 `x.<app_id>.<name>` 格式命名自定义子类型，通过[类型注册接口](docs/api.md#put-v1typeskindsubtype) 声明数据结构、字段含义和参与建模的字段（`memory_fields`）。

`source.origin` 和 `source.device_id` 分别标识来源系统和设备。自定义清洗与分段策略通过 [`ObservationProfile`](src/kristal/domain/observation/profiles.py) 注册。

本地接入时，按需运行 `pip install "kristal[timem]"`、`pip install "kristal[mem0]"` 或 `pip install "kristal[graphiti]"`。HTTP 适配器无需安装对应框架的客户端。

在 `kristal.toml` 的 `[memory_types.<name>]` 下可配置 `enabled`、认知透镜声明覆盖（`lens_enabled`、`what`、`focus`、`ignore`）、输入范围（`sources`，默认全放开 `["*/*"]`）和专属参数 `options`。外部内核默认关闭，启用后自动获得默认原子事实与偏好过滤。自定义适配器实现 `apply`、`search`、`drop` 后注册到 `MemoryModelRegistry`。

</details>

### 跨应用共享与访问控制

同一账号域内，多个应用和设备可以共享用户的长期记忆、人物名录和画像。Kristal 根据应用的读取范围、原始数据的可见性和用户授权逐条校验访问权限。上下文配方不能扩大读取权限。

所有通过 Kristal 发起的读写操作都记入[审计日志](docs/api.md#get-v1audit)。注销用户时，系统也会清理该用户在外部内核中的命名空间。

<details>
<summary>应用身份与授权票据</summary>

Python SDK 通过 `app()` 切换应用身份。HTTP 客户端使用应用密钥签名。跨应用读取受 `read_scopes`、`visibility` 和显式授权约束。

需要用户确认的内容暂不返回。应用可从 `withheld` 获取授权票据，待用户批准后凭票据读取对应记录。详见[权限与授权](docs/concepts.md#51-资格read_scopes-和-trust)。

</details>

## 公开评测

| 数据集 | 题数 | 最佳成绩 |
| --- | ---: | ---: |
| [LoCoMo-10](benchmarks/README.md#3-running-evaluations) | 1,540 | **95.19%** |
| [LongMemEval-S](benchmarks/README.md#4-reproducing-longmemeval-s-500-questions-iclr-2025) | 500 | **95.80%** |
| [MeetingQA](benchmarks/README.md#5-reproducing-meetingqa-295-questions-iclr-2026) | 295 | **96.61%** |
| [PerLTQA (ZH)](benchmarks/README.md#6-reproducing-perltqa-zh-8593-questions-acl-sighan-2024) | 8,593 | **95.40%** |

## 部署与配置

Python 库和 HTTP 服务共用同一套运行时。单机默认使用 SQLite、本地文件和进程内队列。多副本部署使用 MySQL、Redis Streams 和兼容 S3 的对象存储，由 `kristal worker` 独立处理后台任务。

<details>
<summary>HTTP 服务与客户端</summary>

```bash
pip install "kristal[server]"
kristal serve --host 127.0.0.1 --port 8000
```

服务沿用 SDK 的模型配置。设置 `KRISTAL_ADMIN_TOKEN` 后可通过 [`POST /admin/v1/apps`](docs/api.md#post-adminv1apps) 注册应用并签发 AK/SK。SK 只在创建时返回，请保存在应用后端。

`KristalClient(base_url, ak, sk)` 使用 HMAC-SHA256 签名。服务提供健康检查 `/healthz`、只读工作台 `/workbench` 和交互式 API 文档 `/docs`。

</details>

<details>
<summary>模型路由、字段加密与可选依赖包一览</summary>

真实环境在 `kristal.toml` 中配置 6 大模型模块：`[models.<name>]` + `[stages]`（文本生成与阶段路由）、`[multimodal]`（图像/视频多模态理解）、`[asr]`（语音转写与说话人分离）、`[jev]`（TypeSafe `/v1/systemone` 或兼容网关的快速结构化认知路由）、`[embedding]` 与 `[rerank]`；本地离线运行可设 `llm_provider = "mock"`（或单模块设 `provider = "mock"`）。配置优先级从高到低为：构造参数、环境变量、TOML 文件、默认值。

裸装 `pip install kristal` 仅保留最精简核心依赖（默认使用 SQLite 与本地文件即可开箱运行）；其余能力通过可选依赖组（extras）按需组合安装（如 `pip install "kristal[server,mysql,redis,crypto]"`）：

| 可选依赖组 | 安装命令 | 用途与包含组件 |
| --- | --- | --- |
| `server` | `pip install "kristal[server]"` | FastAPI + Uvicorn HTTP 服务端（`kristal serve`） |
| `mysql` | `pip install "kristal[mysql]"` | 多副本共享 MySQL 关系存储（`SQLAlchemy`、`PyMySQL`） |
| `redis` | `pip install "kristal[redis]"` | 分布式锁、防重放 Nonce、短期令牌/票据及 Redis Streams 队列（`redis`） |
| `s3` | `pip install "kristal[s3]"` | S3 兼容对象存储，存放原始音视频与文档附件（`boto3`） |
| `milvus` | `pip install "kristal[milvus]"` | Milvus 向量检索索引（`pymilvus`） |
| `langfuse` | `pip install "kristal[langfuse]"` | Langfuse 大模型与检索链路追踪上报（`langfuse`、`openai`） |
| `zh` | `pip install "kristal[zh]"` | 中文人名同音/拼音匹配与农历节气辅助（`pypinyin`、`lunar_python`） |
| `crypto` | `pip install "kristal[crypto]"` | 存储层一户一密 `AES-256-GCM` 字段级信封加密（支持 `KRISTAL_ENCRYPTION_KEY` 本地密钥或实现 `MasterKeyPort` 对接外部 KMS）与注销密码学擦除（`cryptography`） |
| `timem` / `mem0` / `graphiti` | `pip install "kristal[timem]"` | 本地库模式的外部记忆引擎扩展（按需单独安装） |
| `all` | `pip install "kristal[all]"` | 常用生产合集：一次性安装 `server,mysql,redis,s3,milvus,langfuse,zh,crypto,mem0` |

开启 `KRISTAL_PRIVACY_MODE=redact`（可配合 `KRISTAL_DEBUG_ALLOWLIST_USERS` 测试白名单）后，日志与 Langfuse 追踪会自动掩码用户自然语言与模型输入输出，仅保留排查所需的机器 ID、状态枚举、字符长度与耗时。

</details>

## 文档与贡献

Kristal 采用 GitHub Flow。从最新的 `main` 创建短期分支，完成后向 `main` 提交 PR。
分支命名、本地检查和合并要求见[贡献指南](contribution.md)。

[文档](docs/README.md) · [Python SDK](docs/sdk.md) · [HTTP API](docs/api.md) · [模型配置](examples/config/) · [配置模板](kristal.toml.template) ·
[环境变量](.env.template) · [开发规范](AGENTS.md) · [MIT 许可](LICENSE)
