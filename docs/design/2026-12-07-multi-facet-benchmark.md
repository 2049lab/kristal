# 设计提案：多切面外部记忆融合、双模式适配器扩展与开源评测体系

- **状态**：评审中（Draft）
- **日期**：2026-12-07
- **作者**：Kristal
- **范围**：外部记忆切面细粒度精排与证据融合、HTTP/库双模式开源框架适配器（Hindsight / Graphiti / Mem0 HTTP）、以及覆盖通用与多人会议场景的公开评测体系（`benchmarks/`）

---

## 1. 背景与要解决的问题

Kristal 的核心定位是**多切面（Multi-faceted）记忆外壳与统一 Context 编排框架**：多源原始输入经观察层（T1/T2）归一化为带说话人归属、时间戳与理解摘要的不可变 `Segment`，由多种可插拔记忆切面（原生 `MemoryModel` 或外部开源框架 `ExternalMemoryModel`）独立消费，最终在 `POST /v1/context:query` 汇聚为统一的 `ContextPackage`，并由外壳统一保障跨应用权限隔离、证据溯源、读取审计与合规擦除。

为了用客观可复现的公开实验证明 Kristal 框架的优越性——即**单一记忆建模无法在所有场景通吃，而 Kristal 通过「共享观察层底座 + 多互补切面正交组合 + 统一精排与原文下钻」可在通用长期记忆与多人会议转写专项上同时取得领先表现**——当前主干代码存在以下 3 个具体缺口：

1. **外部记忆切面在消费层的精排粒度过粗**：
   - 当前 `ExternalMemoryModel.recall`（`domain/memory/external.py`）将单个命名空间 `ns:<label_id>` 的全部检索命中打包为 1 条 `Candidate`，`rerank_text` 仅截取拼接文本的前 800 字参与 `ContextAppService._rerank`；
   - 当同时启用多个外部记忆切面（如原子事实 + 时序图谱 + 多路混合检索）时，无法在**单条命中（Hit）**粒度上通过统一精排模型竞争排序、过滤低分噪声，且 `include_segments=True` 会把未入选的低分命中所引用的 `Segment` 一并拉出，浪费上下文窗口。
2. **外部记忆框架缺少统一的「HTTP 服务模式 vs 本地库模式」双通道底座**：
   - 目前仅接入了本地库模式的 `mem0`（`mem0ai==2.2.1`）；
   - 以独立服务形态运行的开源记忆系统（如 `Hindsight`、远端部署的 `Mem0` 服务或自定义记忆服务）缺少共用的 HTTP 传输客户端（超时、重试、并发控制、鉴权与链路追踪）；以异步库 + 外部图数据库形态运行的时序图谱框架（如 `Graphiti`）尚未接入。
3. **公开评测集与多切面消融底座不完整**：
   - `benchmarks/` 目前仅有 `locomo/parity.py` 单框架等价性验证脚本，缺少支持断点续跑、速率控制、Token/延迟统计的通用评测运行器，以及覆盖**通用长程记忆（LoCoMo、LongMemEval-S）**、**多人会议转写专项（MeetingQA、GroupMemBench）**与**中文原生切面验证（PerLTQA）**的完整消融套件。

---

## 2. 设计原则与非目标（安全防线）

1. **按需引入、默认静默，零侵入现有线上业务**：
   - 新增库模式依赖仅作为 `pyproject.toml` 的独立可选依赖（如 `kristal[graphiti]`），**不加入核心 `dependencies`，也不加入现有的 `kristal[all]`**，确保现有生产部署升级版本时不拉取任何多余包；
   - 所有外部框架保持 `default_enabled = False`，仅在配置显式声明 `[memory_types.<name>]` 且启用时才延迟导入模块；未开启时，现有的 `life_timeline`、`social_graph`、存储表结构、任务队列与 API 行为 **100% 不变**。
2. **Kristal 进程内不托管外部记忆服务子进程**：
   - 服务形态的外部记忆框架（如 `Hindsight`）及外部存储（如 `FalkorDB` / `Neo4j`）均由部署方在外部独立启动管理，Kristal 仅通过配置 URL、端口与密钥环境变量经 HTTP/TCP 协议访问。
3. **对外协议完全向前兼容**：
   - 不新增、不修改任何 SQL 表结构（`schema.sql` 不变）；
   - `POST /v1/context:query` 的请求与响应结构（`ContextPackage`）保持向前兼容。
4. **开源合规卫生**：
   - 所有评测代码统一位于顶层 `benchmarks/`（不打包进 wheel），数据集缓存与运行结果保持 gitignore；代码、文档、测试与提交记录中绝不包含任何私有域名、内部地址、密钥或真实用户数据。

---

## 3. 详细设计

### 3.1 阶段一：外部记忆切面的单条命中级精排（Hit-Level Rerank）与多人转写映射

#### 3.1.1 单条命中级精排与溯源收敛
- **设计目标**：在不改变命名空间账本表结构与对外 `Memory` JSON 结构的前提下，让多个外部框架召回的单条命中（Hit）共同进入同一次 `Reranker.score` 批量打分，按精排分重排、去重并收敛关联 `Segment`。
- **接口扩展**（模板方法模式，`domain/memory/base.py` 与 `domain/memory/external.py`）：
  1. 在 `MemoryModel` 新增两个带默认实现的消费钩子：
     - `rerank_items(self, record: MemoryRecord, render: Callable[[str], str], hint: str = "") -> list[str]`：返回该候选参与精排的文本列表。默认返回 `[self.rerank_text(record, render, hint)]`（原生记忆类型一条记录对应 1 个精排项，行为完全不变）；
     - `apply_rerank(self, record: MemoryRecord, hint: str, scores: Sequence[float], limit: int) -> tuple[MemoryRecord, float]`：根据该候选各精排项的得分更新记录并返回代表分。默认直接返回 `(record, scores[0] if scores else 0.0)`。
  2. `ExternalMemoryModel` 覆盖上述两个钩子：
     - `rerank_items`：解析 `hint` 中的命中列表，返回每条命中的文本 `[h["text"] for h in hits]`（单条上限 800 字）；
     - `apply_rerank`：将精排分赋给每条命中，按精排分降序排列，对文本完全重复的命中去重后截断至 `limit` 条，重新组装 `content_template`、`data.hits` 及仅属于保留命中的 `sources`（`segment_id` 列表），并以最高命中精排分作为该记录的排序分。
  3. `ContextAppService._rerank`（`application/memory/context.py`）：
     - 收集所有切面候选展开后的 `rerank_items`，仍通过**单次** `reranker.score(query, docs)` 批量完成打分（不增加额外网络往返，保护 RPM 配额），再将对应切片分数交回 `model.apply_rerank` 更新 `recs[memory_id]` 与 `scores[memory_id]`。
- **收益**：
  - 多个外部框架 + 原生记忆在同一精排标尺下逐条公平打分；
  - `include_segments=True` 时，只会加载精排胜出的高相关命中对应的 `Segment` 原文，显著提升信噪比并降低上下文 Token 开销。

#### 3.1.2 多人转写素材到外部框架的消息映射优化
- **代码位置**：`domain/memory/external.py`（`ExternalMemoryModel.to_messages`）。
- **设计**：
  - 保持现有单人用户消息（未命名时省略前缀）与 `assistant` 消息格式完全不变（现有单测 `test_external_memory.py` 与 `test_mem0.py` 零改动通过）；
  - 当 `unit.role == "participant"`（多人会议转写中的参会者，含未知说话人 `"其他人"` 或实名说话人）时，始终显式保留说话人标识前缀（如 `[2026-11-10 10:00] 其他人：...`），避免外部框架将参会他人的发言误归为用户本人。

### 3.2 阶段二：外部框架双模式适配器（HTTP 服务模式 + 本地库模式）

#### 3.2.1 通用外部服务 HTTP 客户端（`infrastructure/memory_frameworks/http.py`）
- 封装 `HttpEndpointConfig` 与 `FrameworkHttpClient`（复用核心依赖 `httpx`）：
  - 支持 `base_url`、`api_key_env`、`auth_header`（`bearer` / `api-key` / 自定义头名）、`extra_headers`；
  - 读写独立超时（`write_timeout_seconds` 默认 120s、`search_timeout_seconds` 默认 5s）、进程内 `BoundedSemaphore` 并发控制；
  - 429 映射为 `RateLimited`（触发流水线任务延迟重投），网络异常与 5xx 有界指数退避重试，4xx 立即失败；
  - 请求日志经 `telemetry.logs.step` 记录且自动脱敏密钥头，透传当前 `trace_id`。

#### 3.2.2 `HindsightModel`（`memory_type = "hindsight"`，HTTP 服务模式）
- **代码位置**：`src/kristal/infrastructure/memory_frameworks/hindsight.py`；零新增第三方包依赖。
- **映射关系**：
  - 命名空间 → Hindsight 的 `bank_id`（`namespace_of(key, label_id)`）；
  - `apply`：按段聚合新增/改写单元，使用确定性 `document_id = f"{namespace}:{segment_id}"` 调用 Hindsight retain 接口写入带时间戳与说话人的对话文本及 `metadata`（`kristal_refs`、`kristal_segment`、`created_at`）；Hindsight 对相同 `document_id` 原生支持幂等替换；
  - `search`：调用 recall 接口（支持语义+BM25+图+时间四路混合检索），将返回条目映射为 `ExternalHit` 并通过 `document_id` / `metadata` 还原 `refs` 实现段级溯源；
  - `delete_ids` / `drop`：按 `document_id` 删除单段文档 / 清空指定 `bank_id`（满足撤出与用户注销 1 级干净删除要求）。

#### 3.2.3 `GraphitiModel`（`memory_type = "graphiti"`，库模式 + 外部图数据库）
- **代码位置**：`src/kristal/infrastructure/memory_frameworks/graphiti.py`；可选依赖 `kristal[graphiti] = ["graphiti-core==0.32.1", "falkordb>=1.1.2,<2.0.0"]`（不加入 `kristal[all]`）。
- **映射关系**：
  - 存储连接：通过 `[memory_types.graphiti.options]` 配置外部 `FalkorDB`（`provider = "falkordb"`, `host`, `port`, `username`, `password_env`）或 `Neo4j`（`provider = "neo4j"`, `uri`, `user`, `password_env`）；启动时禁用 `GRAPHITI_TELEMETRY_ENABLED=false`；
  - 异步桥接：适配器内部维护一个守护线程与专用 `asyncio` 事件循环，将 `ExternalMemoryModel` 的同步契约安全桥接到 `Graphiti` 协程方法，`close()` 时优雅关闭驱动与事件循环；
  - 模型与向量桥接（`use_kristal_models = True`）：实现轻量 `LLMClient` 与 `EmbedderClient` 子类，抽取走模型阶段 `graphiti.extract`（复用 Kristal 的限流、重试、额外请求头与日志），向量化走 Kristal `Embedder`；
  - 命名空间与增删改查：命名空间映射为 `group_id`；`apply` 按段调用 `add_episode`（传入段的 `reference_time = cs[0].new.at` 以激活双时态边有效时间计算！返回 `episode.uuid` 记入账本）；`rewrite_replaces = True`，改写与撤出调用 `remove_episode(uuid)` 精确删除旧 episode 及孤立边；`drop` 按 `group_id` 清理该命名空间全部节点与边。

#### 3.2.4 `Mem0Model` 可选 HTTP 远端模式扩展
- 在 `Mem0Options` 增加 `mode: Literal["local", "http"] = "local"` 及可选 `base_url`、`api_key_env`、`extra_headers`：
  - 默认 `"local"` 与现有行为 100% 一致；
  - `"http"` 模式下经 `FrameworkHttpClient` 调用远端自建 Mem0 REST 服务或 SaaS 接口，无需本机安装 `mem0ai` 或持有本地 Qdrant 文件锁。

---

### 3.3 阶段三：开源可复现评测工程（`benchmarks/`）

目录结构（全部位于仓库顶层 `benchmarks/`，不进入发行包）：

```text
benchmarks/
├── README.md                  # 评测协议、模型与限速说明、复现命令、消融对比矩阵
├── common.py                  # 统一作答/评分阶段、断点续跑 JSONL、并发与限速控制、Token/延迟汇总
├── configs/                   # 脱敏公开配置模板（仅引用环境变量名，无内部地址或密钥）
│   ├── single_mem0.toml
│   ├── single_hindsight.toml
│   ├── single_graphiti.toml
│   ├── kristal_fusion.toml    # 多外部切面融合 + 统一 Rerank + 原文段按需回溯
│   └── kristal_full_zh.toml   # 中文全切面：life_timeline + social_graph + 外部切面 + 画像
├── locomo/                    # 通用基准 1：LoCoMo（双人长程多会话 QA，含 parity 与消融 runner）
├── longmemeval/               # 通用基准 2：LongMemEval-S（官方分题型 Judge：知识更新/时间/多会话/拒答）
├── meetingqa/                 # 会议专项 1：MeetingQA（跨 50 场多人历史会议转写 QA，走 transcript.meeting）
├── groupmembench/             # 会议专项 2：GroupMemBench（多人角色协作决策演进、状态更新与拒答）
└── perltqa/                   # 中文专项：PerLTQA（中文人物档案、社交关系、事件与对话融合 QA）
```

**统一评测规范**：
1. **严格防数据泄露**：只向记忆系统写入对话/会议正文与公开时间锚点，绝不写入数据集自带的人设底稿、剧情大纲或证据标注；
2. **断点续跑与配额友好**：每完成一道题立即追加写入 `predictions.jsonl` 并持久化已摄取的数据目录（可通过 `--skip-ingest` 复用同一份已构建记忆库测试不同检索/精排/原文下钻配方，大幅节省模型调用配额）；默认低并发适配 120 RPM / 600K TPM 限制；
3. **统一对比维度**：同一套作答模型、评委模型与 Embedding/Rerank 下，输出准确率（Judge Accuracy / F1）、平均输入 Context Tokens、检索延迟 P50/P95，以及按题型的细粒度拆解表；
4. **离线自检能力**：所有评测入口均支持 `--mock --max-questions N` 模式，无需外部密钥即可在几秒内验证数据解析、写入、检索、组装与报表生成全链路。

---

## 4. 测试与回归验证计划

| 层级 | 测试文件 / 命令 | 验证内容 |
|---|---|---|
| 领域与架构边界 | `tests/test_boundary.py`、`tests/test_no_dotted_fields.py`、`pyflakes` | 确保 `domain` 不依赖外层、导入规范、字段无点号、零静态语法警告 |
| 外部记忆细粒度精排单测 | `tests/test_external_memory.py`（新增用例） | 多外部框架联合召回、单次批量 Rerank 逐条重排、Top-K 截断后 `include_segments` 精准收敛、无 Reranker 时兼容回退 |
| 新适配器契约单测 | `tests/test_hindsight.py`、`tests/test_graphiti.py`、`tests/test_mem0.py` | 默认不启用、配置校验、增量写入、改写替换、密级收紧跨命名空间擦除、注销清理；未装可选依赖时优雅报错/跳过 |
| 全量存储与端到端回归 | `pytest`（`memory` + `KRISTAL_TEST_STORAGE=sqlite`）+ `scripts/flow_check.py` | 现有 630+ 用例与内置 `life_timeline` / `social_graph` 全链路零回归 |
| 评测脚本冒烟 | `python -m benchmarks.<suite>.run --mock --max-questions 5` | 5 个数据集的加载、切段摄取、多切面检索、评分与汇总报告生成 |

---

## 5. 风险与缓解

1. **API 速率限制（120 RPM / 600K TPM）**：
   - 快阶段（抽取、切段理解、规划、作答、评分）统一在配置中显式关闭思考模式（`thinking = { type = "disabled" }`），避免思考 Token 挤占 TPM 并防止短 `max_tokens` 截断；
   - 客户端 `concurrency` 与评测并发池严格受控（默认 2–3 路并发），429 自动退避重投；支持摄取阶段与问答阶段解耦复用。
2. **外部服务跨机网络连通**：
   - 远端开发机部署 `Hindsight` 与 `FalkorDB` 时，数据目录统一挂载在持久化盘，通过本地端口转发映射为本地回环端口供 Kristal 连接，启动探活失败立即给出清晰诊断信息。
