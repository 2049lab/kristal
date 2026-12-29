# 外部记忆框架：`ExternalMemoryModel`

把开源记忆框架（mem0 等）接成 Kristal 的一种记忆类型：存储和检索走外部框架自己的逻辑，权限、溯源、审计、注销由 Kristal
在外层统一保证。代码：`domain/memory/external.py`（基类）；测试：`tests/test_external_memory.py`（内存版的假外部框架）。

## 1. 和记忆类型契约的对应

外部记忆类型是一个普通的 `MemoryModel`，T1–T4 的编排不变。

| 概念 | 外部记忆类型里是什么 |
|---|---|
| 工作单元 | **命名空间** `ns:<label_id>`：用户 × 配料表。同一个配料表的段写进外部框架的同一个命名空间（`namespace_of`，默认 `kristal_<哈希>`），密级不同的内容不会被外部框架合并 |
| T3 | revision 日志里每条变化带着段的配料表（`label_id`），变化落在哪个配料表就标哪个命名空间 |
| T4 `gather` | 从账本记的 revision 往后读段变化（只看这个配料表、并且路由允许的），按单元和账本比对（§2） |
| T4 `generate` | 调子类的 `apply` 写进外部框架，撤出的内容按 §3 删掉，产出这个命名空间的**账本记录** |
| 账本记录 | 一条 `MemoryRecord`（`level: namespace`，正文为空）：配料表就是命名空间的配料表，所以读取层的权限判定、审计、"需要授权"的提示原样适用。不进 Kristal 自己的向量索引（`chunks` 为空），不发 `memory.*` 变更（`change` 返回 `None`） |
| 读取 `recall` | 只在带问题时检索：列出调用方能读的账本记录（就是能读的命名空间，最多 `[initial]` 50 个），逐个调子类的 `search`；命中结果挂在候选上 |
| 精排与挑选 | 各命名空间的命中按单条展开进入统一精排池（`rerank_documents`），单次批量打分后按分数跨命名空间重排、去重并按组合规则的 `limit` 截断（`select_candidates`）；未配精排时按外部框架自身分数截断到 `limit` |
| 展示 `materialize` | 用保留下来的命中生成要展示的记忆：正文是命中的文字，`data.hits` 是每条命中（文字、分数、外部 ID、框架特有字段、来自哪些段），`sources` 只收敛到保留命中的段（`include_segments` 只取这些段），所以能精确溯源到原文 |
| 注销 `on_user_deleted` | 清空这个用户全部配料表对应的命名空间 |

外部记忆类型默认不启用（`default_enabled = False`），在 `[memory_types.<名字>]` 里写 `enabled = true` 才注册；
`[memory_types.<名字>.options]` 由子类的 `config_model` 校验，错了启动失败。

## 2. 变化的分类

单元是段的一条 `entries`（对话的一条消息、录音的一句话）或无说话人静态切片本身，单元引用 = 原文 ID + 原文里的位置；内容版本是这条的内容、说话人、
角色、起止时间（`at` / `end_at`）及来源标识（`origin`）的摘要。`gather` 按 revision 顺序回放这个命名空间的段变化（add 让单元出现，remove 让它所在的段的单元消失），再和账本比对：

| 回放后 | 账本里 | 分类 | 处理 |
|---|---|---|---|
| 有 | 没有 | `added` | 交给 `apply` |
| 有 | 有、内容版本相同 | `recut`（只是段边界变了） | 不交给子类，只更新账本里它所在的段 |
| 有 | 有、内容版本不同 | `rewritten` | 交给 `apply`：新旧两版 + 旧版在外部框架里的记忆 ID。写反例还是调框架的更新接口，由子类决定 |
| 没有 | 有 | `withdrawn`（被删掉，或者段换了配料表、移到别的命名空间） | 不交给 `apply`，按 §3 真正删掉 |
| 来了又走 | 没有 | — | 不交给子类 |

素材线还没闭合时，尾部的单元还没进入任何段，所以不用等素材线闭合：已经写过的单元重切时是 `recut`，不会重复写。
录音转写按说话人合并成一条 `entries`，重切可能改变合并方式，这时按 `withdrawn` + `added` 处理：结果正确，只是多一次删除和写入。

## 3. 撤出：权限底线

`withdrawn` 意味着这部分内容从这个命名空间里不能再被读到（密级收紧、内容被覆盖删掉）。基类保证一定删掉：

- 撤出的每个单元都记着外部记忆 ID、子类的 `delete_ids` 也支持时，按 ID 删；
- 否则清空这个命名空间（`drop`），用仍然有效的单元重写一遍。

密级变严时（concepts §6.7）：段的配料表立即并入新的组，账本记录的配料表也立即收紧（`units_of_labels` 找到它），
不多给任何人；同时 revision 日志记一对 remove（旧配料表）+ add（新配料表），T3、T4 随后把内容从旧命名空间移到新的。

外部框架会把多个单元的信息合并成一条记忆（如 mem0 的 UPDATE）。子类应当把一个单元写入时产生**或改动**的外部记忆 ID 都记到
这个单元上，按 ID 删时宁可多删，不能少删。

## 4. 账本

`MemoryRecord.data`：`{namespace, revision, units: {单元引用: {rev, ids, seg, at}}}`。存在现有的记忆表里，T4 的条件写入
（`built_revision` 只增不减）保证旧结果不覆盖新结果；重复投递、巡检补投时账本已是最新，不会重复写。

`apply` 成功、账本还没写成时进程崩溃，重试会把同一批变化再交一次，外部框架里可能有少量重复，由框架自己的去重消化。
一个命名空间 `[initial]` 最多 5 万个单元，超过后以后按时间拆分（现在只做上限检查）。

## 5. 子类要写什么

```python
class Mem0Model(ExternalMemoryModel):
    memory_type = "mem0"
    sources = ("conversation/agent.session",)
    config_model = Mem0Options                     # [memory_types.mem0.options]

    def apply(self, namespace, changes, ledger): ...   # 必须：写入，返回 单元引用 → 外部记忆 ID
    def search(self, namespace, query, limit, *, time_range=(None, None)): ...   # 必须
    def drop(self, namespace): ...                 # 必须
    def delete_ids(self, namespace, ids): ...      # 支持按 ID 删时实现，返回 True
    def to_messages(self, unit): ...               # 可选：默认是带当地时间、说话人名字的消息
```

`ExternalUnit` 同时携带原样的内容块（`content`、`files`）、精确结束时间（`end_at` / `end`）以及所属观察上下文（`observation_id`、`seq`、`kind`、`subtype`、`owner_app_id`、`origin`、`source_context`），多模态或时序框架可直接用于分流、跨段串联与区间定位。

## 6. 已知的限制

- 票据批准后按 ID 取回时，没有问题可检索，外部记忆类型返回的是命名空间这一级的记录，不带命中结果。
- revision 日志里没有 `label_id` 的旧变化（加列之前写的）不会同步给外部记忆类型。

## 7. mem0（`memory_type: mem0`）

代码：`infrastructure/memory_frameworks/mem0.py`；可选依赖 `kristal[mem0]`（`mem0ai==2.2.1`，版本钉死）；测试：`tests/test_mem0.py`
（真实的 mem0 库，模型和向量走 Kristal 的 mock）。

| 项 | 做法 |
|---|---|
| 命名空间 | mem0 的 `user_id` |
| 写入 | 同一个段里新增的单元合成一次 `add`；产生的记忆 ID 记在这一批的每个单元上；metadata 写 `kristal_refs`、`kristal_segment`、`created_at`（这批第一条消息的时间） |
| 时间 | 开源版不支持 `timestamp`：时间写进消息文本（`[2026-11-10 10:00]`），同时写进 `created_at`；mem0 抽取时按"今天"换算相对时间，所以每次 `add` 都附一条说明（`prompt`）：这批消息发生在哪天，"下周三"这类说法按那天换算成具体日期 |
| 语言 | 默认（`same_language`）要求按消息的语言记录：mem0 默认用英文记 |
| 改写 | mem0 2.x 只新增、不修改：`rewrite_replaces`，基类先按 ID 删旧版，同批没变的单元补写 |
| 撤出、注销 | 按 ID 删 / `delete_all`；mem0 历史库里被删记忆的原文、按 `user_id` 存的最近消息一并删掉 |
| 模型、向量 | 默认（`use_kristal_models`）换掉 mem0 内部的 `llm`、`embedding_model`：抽取走模型阶段 `mem0.extract`（没单独配时用 `stages.default`），向量用 Kristal 的 `embedding` |
| 存储 | 默认本地 qdrant 文件 + SQLite 历史库，在 `{KRISTAL_DATA_DIR}/mem0/`；多实例部署必须在 `options.vector_store` 配共享的向量库 |
| 遥测 | 模块导入时设 `MEM0_TELEMETRY=False`；mem0 的配置目录放在数据目录下（`MEM0_DIR`），不写 `~/.mem0` |
| `flush()` | 库形态默认的 `flush()` 也等 mem0 同步完（`ns:` 单元） |

```toml
[memory_types.mem0]
enabled = true
sources = ["conversation/agent.session"]   # 默认值
[memory_types.mem0.options]
infer = true                  # false：不调模型、原样存
search_threshold = 0.1
top_k = 20
same_language = true          # 按消息的语言记录
custom_instructions = ""      # 交给 mem0 的抽取说明，附加在 Kristal 默认的说明（消息日期、语言）之后
# vector_store = { provider = "qdrant", config = { url = "http://…", collection_name = "kristal_mem0" } }
```

实测验证：一段 3 条消息的助手会话，按问题检索命中"去杭州出差""酒店预算""不吃香菜"，均能溯源到段；覆盖原文后旧事实（预算 600）被删掉，新事实写入。实测发现的两个问题（mem0 默认用英文记录；把"下周三"这类相对时间按当天日期换算）已经由每次写入附带的说明解决。

`mem0` 同时支持远端 HTTP 服务模式（`mode = "http"`，`api_style = "oss" | "platform"`），连接自建 Mem0 REST 服务或云端服务时无需本机安装 `mem0ai`。

## 8. 接入与扩展规范（面向新增外部记忆框架）

任何记忆框架只要能**写入（`apply`）**、**检索（`search`）**、**清空一个命名空间（`drop`）**，就能接成 Kristal 的一种记忆类型。横向扩展新框架时必须遵守以下四个维度的规范：

### 8.1 按需加载与生产隔离（硬性红线）

- **默认不启用**：`default_enabled = False`，未在 `[memory_types.<名字>]` 显式写 `enabled = true` 时不注册、不消费任何段、不增加模型阶段要求。
- **按需延迟导入**：`starter/runtime.py` 的 `extra_models()` 只在配置中声明了该类型时才导入对应适配器模块；适配器内部只在 `configure()` / 首次构建时导入第三方库（由 `tests/test_packaging.py` 自动守护）。
- **可选依赖独立**：库形态的第三方包在 `pyproject.toml` 声明为独立 extra `kristal[<名字>]`（钉死经过验证的稳定版本，协议必须兼容 MIT），**不放入核心 `dependencies`，也不自动并入现有的 `kristal[all]`**，确保现有生产环境升级版本零副作用。

### 8.2 运行形态：本地库模式 vs 远端 HTTP 服务模式

| 形态 | 例子 | 适配器怎么调 | 模型与基础设施 |
|---|---|---|---|
| **库（进程内）** | `mem0`（`mode="local"`）、`graphiti` | 直接调 Python 库方法；仅在启用时导入，可选依赖 `kristal[<名字>]`；需要外部数据库时由部署方独立运行 | 默认（`use_kristal_models = true`）替换其内部模型与向量对象，桥接到 Kristal 的模型阶段（如 `<name>.extract`）与 `embedding` |
| **服务（独立进程 / SaaS）** | `hindsight`、`mem0`（`mode="http"`）、OpenViking、EverOS、自研记忆服务 | 共用 `infrastructure/memory_frameworks/http.py`（`FrameworkHttpClient`）调 HTTP 接口；**Kristal 进程内绝不拉起或托管外部记忆守护进程** | 部署方负责外部服务的启停、扩容与模型配置；Kristal 只配 `base_url`、`api_key_env`、超时与并发上限 |

服务形态共用 `FrameworkHttpClient` 的标准职责：
- 鉴权头组装（`bearer` / `api-key` / `token` / 自定义头名）与 `extra_headers`；
- 读写分离超时、进程内 `BoundedSemaphore` 并发控制；
- 网络错误与 5xx 有界指数退避重试，429 / 503 转为 `RateLimited` 交由流水线延迟重投，其他 4xx 立即报错不重试；
- 自动透传 `trace_id` 请求头，结构化日志脱敏凭证。

### 8.3 同步与异步桥接：在适配器内部消化

`ExternalMemoryModel` 基类契约是同步的（`apply`、`search`、`delete_ids`、`drop` 在 T4 worker 线程与读取线程池中被同步调用）：

| 框架类型 | 适配器做法 |
|---|---|
| 同步库 / 同步 HTTP 服务 | 直接调用 |
| 异步库（`async def`，如 `Graphiti`） | 适配器内部维护专用的后台守护线程与独立 `asyncio` 事件循环，通过 `run_coroutine_threadsafe` 同步等待结果，`close()` 时优雅停机 |
| 后台异步抽取的服务 | `apply` 提交后轮询状态直至抽取完成（带超时上限，超时抛可重试错误） |

### 8.4 改写与撤出删除分级（权限底线）

**改写**（原文内容更新，仅涉及新旧事实替换）：
1. **精确替换（优先）**：设 `rewrite_replaces = True`，基类先按 `delete_ids` 删除旧版产生的外部 ID，再将新版与同批受影响单元交给 `apply`（`mem0`、`hindsight`、`graphiti` 均采用此级）；
2. **增量消解**：设 `rewrite_replaces = False`，旧版与新版一并随 `REWRITTEN` 交给 `apply`，由框架自身冲突消解；
3. **重建兜底**：清空命名空间并用当前有效单元重写。

**撤出与注销**（原文删除、密级收紧、用户注销——必须保证无权限方绝不可读、注销无残留）：
1. **按 ID 精确删除**：实现 `delete_ids(namespace, ids) -> True`，连同外部框架内部的历史缓存表一并清理；
2. **清空命名空间重建（基类自动兜底）**：不支持 `delete_ids` 或删除失败时，基类自动调 `drop(namespace)` 并重写剩余有效单元；用户注销统一调 `drop(namespace)`。

### 8.5 已接入的另外两种适配器细则

#### Hindsight（`memory_type: hindsight`，HTTP 服务形态）
- 代码：`infrastructure/memory_frameworks/hindsight.py`（零新增第三方包）。
- 命名空间映射为 `bank_id`；按段写入 `POST /v1/{tenant}/banks/{bank_id}/memories`（`document_id = seg_<segment_id>`，metadata 存字符串化的 `kristal_refs`）。
- 检索调 `POST /v1/{tenant}/banks/{bank_id}/memories/recall`（语义 + BM25 + 实体图 + 时间四路混合）；凭 `metadata.kristal_refs` 与账本 `document_id` 还原来源 `Segment`（兼容归纳型 `observation` 记忆）。
- 改写/撤出调 `DELETE .../documents/{document_id}` 级联清理；注销调 `DELETE .../banks/{bank_id}`。

#### Graphiti（`memory_type: graphiti`，库形态 + 外部图数据库）
- 代码：`infrastructure/memory_frameworks/graphiti.py`；可选依赖 `kristal[graphiti]`（`graphiti-core==0.32.1`，连接外部 FalkorDB 或 Neo4j）。
- 命名空间映射为 `group_id`；按段调 `add_episode`（传入段发生时间 `reference_time` 计算双时态边 `valid_at` / `invalid_at`），检索时自动标注生效窗口与替代状态，凭 `edge.episodes` 对照账本 `episode.uuid` 还原来源 `Segment`。
- 改写/撤出调 `remove_episode` 精确移除对应事件及孤立图边；注销按 `group_id` 清理全部节点与边。

#### TiMem（`memory_type: timem`，轻量库形态 + 命名空间独立 SQLite）
- 代码：`infrastructure/memory_frameworks/timem.py`；独立可选依赖 `kristal[timem]`（`timem-core==0.6.1`，纯 Python + SQLite 零必选第三方包，MIT 协议）；测试：`tests/test_timem.py`。
- **物理分库隔离**：每个权限命名空间对应独立 SQLite 文件 `{KRISTAL_DATA_DIR}/timem/{namespace}.db`，与 Kristal 主库完全解耦；`drop(namespace)`（密级收紧重建或用户注销）直接物理删除对应的 `.db / -wal / -shm` 文件，确保零历史版本残留。
- **原生角色、标准流分流与观察元数据透传**：8 种标准 `kind/subtype` 直接映射为同名 TiMem `stream`（`document/doc` 与 `media/file` 自动启用 TiMem `REFERENCES` 隔离保护，其余自定义子类型按 `kind` 归入基础模态流）；完整保留 `user` / `participant` / `assistant` 原生角色与 `speaker` / `person_id`（不将参会者强转为 `user`），透传精确 `[at, end]` 时段与 `observation_id`、`segment_id`、`kind`、`subtype`、`origin`、`owner_app_id`、`time_ms`、`blob_id`。
- **JEV 认知透镜与演化召回**：启用后默认挂载通用原子事实与计划切面（`none` 垃圾段零入库，`index` 静态段写入无角色精炼要点，`conversation/*` 与 `media/audio` 保留轮次归属）；检索调 `Memory.recall` 按时间演化轴摘录并返回 `kristal_ref` 精确溯源。支持按需开启 `use_kristal_similarity`（复用 Kristal 向量模型余弦重打分）与 `use_kristal_model`（复用阶段 `timem.link`，切换开关时自动重建命名空间索引策略）。

### 8.6 组合规则里的按需过滤（`min_score`）

同时启用多种外部记忆框架并配置精排模型（`[rerank]`）时，可在 `ContextRecipe` 的类型参数中设置 `params = { min_score = 0.2 }`：统一精排得分低于 `min_score` 的无关命中自动丢弃；若某框架对当前问题无达标命中则本轮返回空列表，避免噪音挤占上下文或带出无关 `Segment`。
