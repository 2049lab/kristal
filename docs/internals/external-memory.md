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
| 展示 `materialize` | 用命中结果生成要展示的记忆：正文是命中的文字，`data.hits` 是每条命中（文字、分数、外部 ID、框架特有字段、来自哪些段），`sources` 是命中的段，所以能溯源到原文 |
| 注销 `on_user_deleted` | 清空这个用户全部配料表对应的命名空间 |

外部记忆类型默认不启用（`default_enabled = False`），在 `[memory_types.<名字>]` 里写 `enabled = true` 才注册；
`[memory_types.<名字>.options]` 由子类的 `config_model` 校验，错了启动失败。

## 2. 变化的分类

单元是段的一条 `entries`（对话的一条消息、录音的一句话），单元引用 = 原文 ID + 原文里的位置；内容版本是这条的内容、说话人、
角色、时间的摘要。`gather` 按 revision 顺序回放这个命名空间的段变化（add 让单元出现，remove 让它所在的段的单元消失），再和账本比对：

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
    sources = ("conversation/chat.*", "conversation/agent.session")
    config_model = Mem0Options                     # [memory_types.mem0.options]

    def apply(self, namespace, changes, ledger): ...   # 必须：写入，返回 单元引用 → 外部记忆 ID
    def search(self, namespace, query, limit, *, time_range=(None, None)): ...   # 必须
    def drop(self, namespace): ...                 # 必须
    def delete_ids(self, namespace, ids): ...      # 支持按 ID 删时实现，返回 True
    def to_messages(self, unit): ...               # 可选：默认是带当地时间、说话人名字的消息
```

`ExternalUnit` 带着原样的内容块（`content`、`files`），多模态框架可以自己取用图片、文件。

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
sources = ["conversation/chat.*", "conversation/agent.session"]   # 默认值
[memory_types.mem0.options]
infer = true                  # false：不调模型、原样存
search_threshold = 0.1
top_k = 20
same_language = true          # 按消息的语言记录
custom_instructions = ""      # 交给 mem0 的抽取说明，附加在 Kristal 默认的说明（消息日期、语言）之后
# vector_store = { provider = "qdrant", config = { url = "http://…", collection_name = "kristal_mem0" } }
```

实测（公司 MAAS，`mem0.extract` 用 deepseek-v4.1-flash）：一段 3 条消息的助手会话，`flush()` 54 秒（含人生叙事）；按问题检索命中
"去杭州出差""酒店预算""不吃香菜"，都能溯源到段；覆盖原文后旧事实（预算 600）被删掉，新事实写入。实测发现的两个问题（mem0 默认用英文记录；把"下周三"这类相对时间按当天日期换算）已经由每次写入附带的说明解决。
