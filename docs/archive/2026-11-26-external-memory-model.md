> 已归档（2026-11-26）：方案已接受并实现，现行内容见 [internals/external-memory.md](../internals/external-memory.md)。

# 外部记忆框架的接入：`ExternalMemoryModel`

- 状态：accepted
- 作者：Kristal
- 要解决的问题：让开源记忆框架（mem0 等）作为 Kristal 的一种记忆类型接入。存储和检索走它们自己的逻辑，
  权限、溯源、审计、注销由 Kristal 在外层统一保证。

## 1. 范围

**做**：`ExternalMemoryModel` 基类、内核的配套改动、一个内存版的假外部框架（测试用）。

**不做**：具体框架的适配器（mem0 在第 4 步）；多模态内容交给外部框架（附件已经在段里，适配器按需取用，第 4 步定）；评测。

## 2. 设计

### 2.1 和现有契约怎么对上

外部记忆类型是一个普通的 `MemoryModel`，T1–T4 的编排不变：

| 概念 | 外部记忆类型里是什么 |
|---|---|
| 工作单元（unit） | **命名空间**：`ns:<label_id>`，即"用户 × 配料表"。同一个配料表的段写进外部框架的同一个命名空间 |
| T3 `affected_units` | 段的变化落在哪个配料表，就标哪个命名空间；作废的段标它原来的配料表 |
| T4 `gather` | 读这个命名空间自上次同步以来的段变化，和账本比对，整理成变化列表 |
| T4 `generate` | 调子类的 `apply` 把变化写进外部框架，产出一条**账本记录**（`MemoryDraft`） |
| 账本记录 | 这个命名空间的 `MemoryRecord`：配料表就是这个命名空间的配料表（输入都是同一个配料表的段），所以读取时的权限判定原样适用。`data` 里是同步到的 revision 和每个单元的状态 |
| 读取 `recall` | 先列出调用方能读的账本记录，也就是能读的命名空间；再逐个调子类的 `search`；命中结果挂在候选上（`Candidate.hint`），候选指向账本记录 |
| 展示 | 用命中结果生成正文；溯源、审计、"需要授权"的提示都按账本记录走 |

**为什么用账本记录作为可读单元**：读取层的权限、审计、票据都以 `MemoryRecord` 为单位。账本记录的配料表正好等于命名空间的配料表，所以不用另外造一套权限。

### 2.2 基类和子类

模板方法：基类实现 `MemoryModel` 的编排钩子，子类只实现和外部框架打交道的部分。

```python
class ExternalMemoryModel(MemoryModel):
    config_model: ClassVar[type[BaseModel]]       # 子类声明自己的配置项，从 [memory_types.<名字>.options] 读
    default_enabled: ClassVar[bool] = False       # 外部框架默认不启用，部署方显式打开

    # ---- 子类必须实现 ----
    @abstractmethod
    def apply(self, namespace: str, changes: Sequence[ExternalChange], ledger: Ledger) -> dict[str, list[str]]:
        """把一批变化写进外部框架。返回 单元引用 → 这次产生或改动的外部记忆 ID（记进账本）。"""
    @abstractmethod
    def search(self, namespace: str, query: str, limit: int, *, time_range=None) -> list[ExternalHit]: ...
    @abstractmethod
    def drop(self, namespace: str) -> None: """清空一个命名空间（注销、退回重建时用）。"""

    # ---- 钩子，有默认实现 ----
    def to_messages(self, unit: ExternalUnit) -> list[dict]: """一个单元 → 外部框架的消息（默认：角色 + 说话人 + 时间 + 文字）"""
    def namespace_of(self, key: UserKey, label_id: str) -> str: """默认：哈希(账号域, 用户, label_id)"""
    def withdraw(self, namespace: str, change: ExternalChange, ledger: Ledger) -> None:
        """撤出（必须真正删掉）：默认按账本里的外部记忆 ID 调 delete_ids；子类不支持按 ID 删时退回重建命名空间"""
    def delete_ids(self, namespace: str, ids: Sequence[str]) -> bool: """默认 False：不支持按 ID 删"""
```

基类实现、子类一般不覆盖的：`affected_units`、`ready`（素材线还在进内容时先不同步）、`gather`、`generate`、`recall`、
`present_hit`、`chunks`（返回空：账本记录不进 Kristal 自己的向量索引）、`change`（不发 memory.* 变更）、`on_user_deleted`。

### 2.3 变化的分类

`gather` 读这个命名空间从账本记的 revision 之后的段变化：新增的段、作废的段，作废的段要读到原来的内容。
然后按**单元**比对，单元引用是"原文 ID + 原文里的位置"：

| 情况 | 分类 | 交给 `apply` |
|---|---|---|
| 新增段里有，账本里没有 | `added` | 新单元的消息 |
| 新旧都有、内容版本相同 | `recut`（只是段边界变了） | 不交，账本不变 |
| 新旧都有、内容版本不同 | `rewritten` | 新旧两版消息 + 旧版在账本里的外部记忆 ID |
| 作废段里有、当前有效段里没有（被删掉、移到别的配料表） | `withdrawn` | **不交给 `apply`**，走 `withdraw`：必须真正删掉 |

`added`、`rewritten` 怎么写由子类决定：可以写反例让外部框架自己消化冲突，也可以按 ID 调它的 update。
`withdrawn` 是权限底线：密级收紧后，旧命名空间里的内容不能再被读到。所以基类保证一定会删掉：能按 ID 删就按 ID 删，删不了就清空这个命名空间，用账本里仍然有效的单元重写一遍。

### 2.4 账本（`MemoryRecord.data`）

```json
{ "namespace": "…", "revision": 128,
  "units": { "<item_id>#<locator>": { "rev": "<内容版本>", "ids": ["<外部记忆 ID>", …] } } }
```

- **不用新表**：存在现有的记忆表里，T4 的条件写入（`built_revision` 只增不减）保证旧结果不覆盖新结果。
- **重试**：`apply` 成功但账本没写成（进程崩溃）时，重试会把同一批变化再交一次。外部框架的写入一般不幂等，所以基类交给 `apply` 的 `ledger` 里带着"已经写过的单元"，子类可以据此跳过；仍然可能有少量重复，由外部框架自己的去重消化。这一点写进文档。
- **大小**：单元多时账本会变大。`[initial]` 一个命名空间最多 5 万个单元，超过后按时间分成多个命名空间（`ns:<label_id>:<序号>`），本步先只做上限检查和告警。

### 2.5 配置

```toml
[memory_types.mem0]
enabled = true
sources = ["conversation/chat.*", "conversation/agent.session"]
[memory_types.mem0.options]        # 子类的 config_model 校验
vector_store = "qdrant"
```

- `MemoryTypeConfig` 加一个 `options` 字段；启动时用子类的 `config_model` 校验，错了启动失败。
- 外部记忆类型默认不启用（`default_enabled = False`），配了 `enabled = true` 才注册。启用时才导入它的可选依赖；没装就启动报错，并提示 `pip install "kristal[mem0]"`。

## 3. 内核改动

| 改动 | 位置 | 说明 |
|---|---|---|
| revision 日志加 `label_id` 列 | `schema.sql`、`SegmentChange`、三个仓储 | T3 要知道变化落在哪个配料表，不读段就能定出命名空间。和上一步加的 `owner_app_id` 一样，空值表示未知（旧数据），这时读段补全 |
| 读段变化的接口 | `MemoryReader.segment_changes(key, after_revision, label_id)` | 读 revision 日志（仓储里已有 `log_after`），再按 ID 批量读段，包括已作废的段 |
| 候选带命中结果展示 | 读取服务：展示候选时，把 `Candidate.hint` 传给 `MemoryModel.present_hit(record, render, hint)`（默认调 `present`） | 自建记忆类型不受影响 |
| 不发变更、不进向量索引 | `change()` 允许返回 `None` 表示不发；`chunks()` 返回空时不建索引（核对现有实现） | 账本更新不是"记忆变了" |
| 注销钩子 | `PipelineRuntime.delete_user`：删记忆前调每个类型的 `on_user_deleted(key, records)` | 外部类型据此清空它的命名空间 |
| 默认不启用、可选配置 | `MemoryModelRegistry.configured`、`MemoryTypeConfig.options` | 见 §2.5 |

## 4. 测试

用一个内存版的假外部框架 `FakeExternalModel`（tests 里）：命名空间是一个字典，`search` 用关键词匹配，`delete_ids` 可以开关。

| 层 | 用例 |
|---|---|
| domain | 变化分类：`added`、`recut`、`rewritten`、`withdrawn`，覆盖边界（同一单元先改后删、跨配料表移动） |
| 应用（假时钟） | 写入 → 同步进命名空间；续写只追加新单元；重切不重复写；覆盖产生 `rewritten`；密级收紧产生 `withdrawn`，旧命名空间里真的删掉了（按 ID 删、退回重建两条路都测）；重试不重复写入已记账的单元；注销后命名空间被清空 |
| 读取 | 只查调用方能读的命名空间；不能读的配料表只出现在"需要授权"里；审计记下读了哪些；命中结果能溯源到段 |
| 路由 | 和上一步的部署级、app 级路由一起生效；外部类型默认不启用 |
| 存储 | 内存、SQLite 各跑一遍 |
| 回归 | 全量测试 + flow_check |

## 5. 风险

- **撤出时退回重建的成本**：只在外部框架不支持按 ID 删时才会发生，而且只在密级收紧、删内容时发生。mem0 支持按 ID 删。
- **崩溃重试的少量重复写入**：见 §2.4。
- **命中结果的展示格式**：不同框架返回的内容差别大（事实句、摘要、图谱三元组）。基类统一成"文字 + 分数 + 来源单元"，框架特有的字段放在 `data` 里。
