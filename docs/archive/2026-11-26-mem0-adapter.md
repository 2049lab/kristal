> 已归档（2026-11-26）：方案已接受并实现，现行内容见 [internals/external-memory.md §7](../internals/external-memory.md#7-mem0memory_type-mem0)。

# mem0 适配器（试点）

- 状态：accepted
- 作者：Kristal
- 要解决的问题：把 mem0 接成 Kristal 的一种外部记忆类型（`ExternalMemoryModel` 的第一个子类），验证接入方式可行、效果不打折。

## 1. 依赖

| 项 | 选择 |
|---|---|
| 版本 | `mem0ai==2.2.1`（2026-09-25 发布，超过 7 天；钉死版本：适配器用到了它的内部对象，见 §3.3） |
| 协议 | Apache-2.0，兼容 MIT |
| 可选依赖 | `kristal[mem0] = ["mem0ai==2.2.1"]`。它会带上 `openai`、`qdrant-client`、`sqlalchemy`、`posthog` |
| 遥测 | mem0 默认会经 posthog 上报使用数据。适配器在导入 mem0 之前设置 `MEM0_TELEMETRY=False`，不往外发任何数据 |

## 2. mem0 2.x 的特性（核对过源码）

- `add(messages, user_id=…, metadata=…, infer=True)`：一次模型调用，从这批消息里抽取事实，**只新增，不改、不删已有记忆**（2.x 的 "additive extraction"），返回新增记忆的 ID。`infer=False` 时不调模型，每条消息原样存成一条记忆。
- `search(query, filters={"user_id": …}, top_k, threshold)`：向量检索，返回记忆的 ID、文字、分数、metadata。
- `delete(memory_id)`：按 ID 删；`delete_all(user_id=…)`：清空一个 user_id 下的全部记忆。
- 开源版不支持 `timestamp` 参数（传了直接报错）。但 metadata 里给了 `created_at` 时，它会用这个值作为记忆的创建时间。
- 它自己的模型调用只支持 base_url、api_key、model 这几项，**不支持自定义请求头**。

## 3. 设计

### 3.1 命名空间和写入粒度

- 命名空间就是 mem0 的 `user_id`，即基类的 `namespace_of(用户, 配料表)`。
- **按段批量写**：同一个段里新增的单元合成一次 `add` 调用。一段对话一起交给 mem0 抽取，它看得到上下文，也省模型调用。
- 这次 `add` 产生的记忆 ID，记到这批里的**每个单元**上（mem0 不告诉我们哪条事实来自哪条消息）。metadata 里写上 `kristal_refs`（这批单元的引用）、`kristal_segment`、`created_at`（这批第一条消息的时间），检索命中时据此溯源到段。
- 时间写进文本：消息带当地时间 `[2026-11-10 10:00]`（基类 `to_messages` 的默认做法），同时写进 `created_at`。

### 3.2 四类变化怎么映射

| 变化 | mem0 怎么做 | 原因 |
|---|---|---|
| `added` | 按段批量 `add` | — |
| `rewritten` | 先 `delete` 旧版的记忆 ID，再把新版连同同一批的其他单元重新 `add` | mem0 2.x 只新增不修改：写反例的话，旧事实还留着，检索时新旧事实会同时出现。它能精确按 ID 删，所以直接删掉重写最干净 |
| `recut` | 不做（基类已处理） | — |
| `withdrawn` | 按 ID `delete`（`delete_ids` 返回 True） | 权限底线 |

**同一批共享 ID 的问题**：一次 `add` 产生的记忆记在这批的所有单元上。删掉其中一个单元的记忆，同批其他单元的信息也一起没了。所以需要**基类补一条通用规则**：按 ID 删掉一批记忆后，仍然有效、又共享了被删 ID 的单元，作为 `added` 重新写一遍。也就是"宁可多删，删了再补写"。这条规则对所有"一次写入、多个单元共享结果"的外部框架都适用。为此 `gather` 要多读一些段：被删 ID 关联的那些同批单元所在的段。

### 3.3 模型和向量：和 Kristal 统一

mem0 自己的模型客户端不支持自定义请求头，日志、重试、限速、langfuse 也都在 Kristal 体系之外。所以适配器**替换掉 mem0 内部的模型对象**：

- `memory.llm` 换成一个桥接对象，它的 `generate_response(messages, response_format)` 转调 Kristal 的模型客户端。走一个新声明的模型阶段 `mem0.extract`，用 Kristal 的模型配置（没单独配时用 `stages.default`），所以请求头、重试、日志、langfuse 和别的阶段一样；
- `memory.embedding_model` 换成桥接对象，它的 `embed` / `embed_batch` 转调 Kristal 配置的 `embedding`；维度用 Kristal 的配置。

代价是依赖了 mem0 的两个内部属性名，所以钉死版本，升级 mem0 时由测试把关。也可以在 options 里写 `use_kristal_models = false`，改用 mem0 自己的模型配置（`options.llm`、`options.embedder`，原样交给 mem0）。

### 3.4 存储：默认降级到本地

| 组件 | 默认 | 可配 |
|---|---|---|
| 向量库 | 本地 qdrant 文件：`{KRISTAL_DATA_DIR}/mem0/qdrant`（qdrant-client 的本地模式，不用起服务） | `options.vector_store` 原样交给 mem0，如 qdrant 服务、pgvector |
| mem0 的历史库 | `{KRISTAL_DATA_DIR}/mem0/history.db`（SQLite） | `options.history_db_path` |

本地 qdrant 只能一个进程用，所以多实例部署必须配一个共享的向量库，否则启动报错。这和 Kristal 的部署档位规则一致。

### 3.5 配置

```toml
[memory_types.mem0]
enabled = true
sources = ["conversation/chat.*", "conversation/agent.session"]   # 默认值
[memory_types.mem0.options]
infer = true                 # false：不调模型、原样存（测试用）
search_threshold = 0.1
top_k = 20
use_kristal_models = true
# vector_store = { provider = "qdrant", config = { url = "http://…" } }
```

### 3.6 代码位置

- `infrastructure/memory_frameworks/mem0.py`：`Mem0Model(ExternalMemoryModel)`、`Mem0Options`、模型桥接。mem0 只在这个文件里导入，并且在启用时才导入。
- 注册：组合根在 `[memory_types.mem0]` 写了 `enabled = true` 时，把它加进 `extra_models`；mem0 没装时启动报错，并提示 `pip install "kristal[mem0]"`。

## 4. 测试

| 层 | 用例 | 依赖 |
|---|---|---|
| 单元 | 选项校验；消息格式和 metadata；四类变化映射成的 mem0 调用（mem0 用假对象代替） | 无 |
| 基类 | 共享 ID 的同批单元在删除后被补写 | 无（用第 3 步的假外部框架） |
| 集成 | **真实的 mem0 库**（本地 qdrant、SQLite 历史库），模型和向量走 Kristal 的 mock：`infer = false` 时完整链路——写入、续写、覆盖、密级收紧、检索、溯源、注销；`infer = true` 时，用 mock 模型返回固定的抽取结果，验证抽取路径 | 装了 `kristal[mem0]` 时才跑（`pytest.importorskip`） |
| 打包 | 不装 mem0 时，Kristal 照常启动；配了 `enabled = true` 但没装时，报错信息正确 | 无 |
| 真实模型（手动） | 用公司 MAAS 跑一小段对话：写入、检索、溯源 | 本地配置 |

CI 加一个装 `kristal[mem0]` 的任务跑集成测试。

## 5. 风险

- **依赖 mem0 内部属性**（`llm`、`embedding_model`）：钉版本 + 集成测试兜底。
- **mem0 的历史库**会按 `user_id` 存最近的消息，用来做抽取时的上下文。`delete_all` 删不删这部分要核对；删不掉的话，注销时适配器自己清理。
- **同批共享 ID 会导致多删再补写**：覆盖、撤出时多调几次 mem0 的模型，结果正确。
