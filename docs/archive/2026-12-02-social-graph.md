> 已归档（2026-12-02）：方案已定稿实现并合入现行文档；现行内容见 [../concepts.md](../concepts.md)、[../data-model.md](../data-model.md)、[../api.md](../api.md) 与 [../internals/social-graph.md](../internals/social-graph.md)。

# 社交图谱记忆 `social_graph` 设计与开发计划

- **状态**：已定稿并归档
- **日期**：2026-12-02
- **分支**：`feat/character`
- **要解决的问题**：
  1. 早期 T2 段内认人因多人语音分离不可靠而停用，改为人物仅由外部接口手动维护，导致用户在日常对话、录音、助手会话中自然披露的人际关系（如“我老板张三…”“我好朋友小美…”）无法自动沉淀为结构化的社交图谱。
  2. 现有画像模块（`PersonProfiles`）同时对用户本人和满足 300 字亲口发言门槛的配角生成 12 维深度心理学画像：既无法覆盖大量“仅在用户口述中被提及”的重要人物（朋友、上级、家人），又在配角侧与人际关系记忆产生职责重叠与高昂模型调用开销。
  3. 记忆类型之间缺乏通用的生产先后依赖编排机制（例如日叙事希望等当天的段先完成社交图谱人物识别与归档，以便在叙事中使用最新人物表）。

---

## 1. 核心设计定稿

### 1.1 职责划分（人物骨架 × 社交图谱记忆 × 本人深度画像）

| 模块 | 管谁 | 存哪 | 职责边界 |
|---|---|---|---|
| **人物骨架服务**（`graph` 子域：`PersonService`） | `user`（本人）、`human`（他人）、`agent` | `kristal_persons`、`kristal_person_relations`（同账号域共享，无配料表） | 维护统一且永久不变的人物代号 `p_xxx`、基础身份属性（姓名、别名 `aliases`、同音错字库 `spoken_names`、基础关系 `relation_to_user`、客观身份一句话 `description`）及人物间关系边。来源扩充为 `user \| imported \| memory \| inferred`，严格遵守 **`user` 最高优先级，永不被 `memory` 覆盖或自动拆合**。 |
| **社交图谱记忆**（`memory` 子域：`memory_type = "social_graph"`） | 用户认识的所有他人（`person_type == "human"`） | 线索台账：`kristal_social_clues` + `kristal_social_graph_state`<br>记忆消费：`kristal_memories`（单元 `person:<person_id>`，带配料表权限） | 从各数据源 `Segment` 中自动发现并对齐人物、维护角色表骨架（`source="memory"`），按人物汇总全部线索生成对外好消费的社交记忆卡片（身份与特点、和用户的关系状态与演变、共同经历与近期互动），经 `MemoryReadService` 对外提供带权限管控、`withheld` 票据、溯源、向量检索与精排的消费能力。 |
| **人物深度画像与解读**（`graph` 子域：`PersonProfiles` + `Interpretation`） | **仅用户本人 `me`**（`person_type == "user"`） | `kristal_persons.profile`、`kristal_person_profiles`、`kristal_person_interpretations` | 专注刻画用户本人的 McAdams 深度心理画像（处境、性格、情绪压力、追求、内核、自我剖析、弱点盲区、张力、关系模式、弧光、MBTI、人生经历、正在经历的事）及第二层解读（成长变化、平行时空、人生来信）。下线配角侧的深度心理画像、`with_user` 维度与 `life_timeline_shared` 分支。 |

### 1.2 准入标准、防重消歧与删改回退

1. **严格注册准入（防误建）**：
   - 只有从素材中同时明确了基础三要素——**「是谁（明确身份/定位）+ 叫什么（明确姓名或稳定专属称谓）+ 和用户什么关系」**——才允许新建 `source="memory"` 的角色节点。
   - 路人（“打车师傅”“外卖员”）、泛称群体（“几个朋友”“同事们”）、尚未明确指向的单次代称一律不新建角色。
2. **多重关系消歧（应对错别字、同音字、简称与指代）**：
   - 提取任务 `social_graph.extract` 按用户加锁串行（`sg-extract:{domain}:{user}`），每次携带用户当前角色表全貌（代号、姓名、拼音提示、`aliases`、`spoken_names`、关系、客观描述、近期线索摘要）与本批新段一起交由模型判断：
     - **对齐已有角色**：综合读音（如“张三 / 张散 / 张伞”）、关系槽位与上下文语义（如角色表中唯一的直属老板是张三，后文吐槽“傻逼老板”直接归入 `p_张三`），将同音错字记入 `spoken_names`、稳定称呼记入 `aliases`，文字对话中的准确写法可修正此前语音转写的同音错字主名（仅限 `source != "user"`）；
     - **低频整理 `social_graph.tidy`**：当新建角色或新增线索达到阈值时，检查多个 `source="memory"` 角色实为同一人的情况并经 `PersonService.merge(..., by_service=True)` 自动合并，线索台账与记忆随之归并。
3. **线索全量留存与删改原文自动回退**：
   - `kristal_social_clues` 按 `(segment_id, person_id)` 存全每次披露的结构化细节：`mode`（`direct` 当面互动 / `together` 共同经历 / `mentioned` 对话提及）、`summary`（完整事实提炼）、`detail`（`attributes` 身份性格喜好外貌细节、`relation_signal` 关系远近与态度信号、`quotes` 关键原话摘录、`co_persons` 同场人物、`peer_relations` 与他人关系）、`weight`（0–1）、`milestone`（是否关键节点）、`label_id`。
   - 当原文被覆盖或删除导致旧段 `remove` 作废时：删除该 `segment_id` 在 `kristal_social_clues` 中的记录，重算对应 `person:<id>` 脏单元；若某个 `source="memory"` 人物线索归零且无其他归属引用，自动软删除该人物及其记忆，不触发其他记忆类型连锁重算。
   - 当用户在 `/v1/person/*` 手动合并或删除人物时，同步迁移或清理 `kristal_social_clues` 并标脏对应 `person:<id>` 重建社交记忆。

### 1.3 记忆生产与消费链路（含通用消费者依赖顺序）

```text
Segment 提交 ─► T3 (social_graph) ─► 投递后续任务 social_graph.extract（按用户串行，heavy 池）
                                        ├─ 1. 处理作废段 remove：删线索、撤孤立 memory 人物/关系
                                        ├─ 2. 处理新段 add：对齐已有角色 / 三要素准入建新角色 → 写 kristal_social_clues（同事务推进 extracted_rev）
                                        ├─ 3. 推进 consumer_cursors(social_graph.extract) → 标脏 person:<id> → 投标准 T4
                                        └─ 4. 达阈值时投 social_graph.tidy
                                                │
                                                ▼
                                     T4 memory.build (unit = person:<id>)
                                        ├─ gather：角色骨架 + 该角色全量线索 + 重点段原文（milestone/高权重/近期优先）
                                        ├─ generate：生成自然语言正文 content_template + 结构化 SocialGraphPersonData
                                        └─ 写入 kristal_memories（配料表 = 输入线索段并集）+ 投 memory.index 写向量
```

- **通用记忆依赖顺序（`MemoryModel.wait_for_consumers`）**：
  - 在 `MemoryModel` 基类提供通用的消费者游标等待能力，替代原先 `MemoryReader.assign_lag` 的写死特判：`MemoryReader.consumer_cursor(key, consumer)` 查询任意消费者的当前游标。
  - `life_timeline` 的日叙事在 `ready()` 中除等待自身的 `life_timeline.assign` 外，若当前部署启用了 `social_graph`，同时等待 `social_graph.extract` 的游标追平当天段的最大 `revision`（受全局 `ready_max_wait_hours` 3 小时上限保护，绝不死锁）。这样日叙事落笔时可直接用上当天新识别的人物代号与角色卡片。
- **消费能力**：
  1. **通用上下文包 `POST /v1/context:query`**：
     - 不带 `query`：按最近互动时间 / 关系重要度返回活跃人物的社交记忆卡；
     - 带 `query`：人物名/别名/读音/关系匹配精确路 + 向量语义检索路，经 RRF 融合后与 `life_timeline` 等其他记忆类型统一精排，进 `sections` 返回（无权限的自动进 `withheld` 走票据授权）。
  2. **专属接口（`/v1/memories/social-graph:*`）**：
     - `POST /v1/memories/social-graph:list`：分页列出用户的社交图谱人物记忆（支持按关系类别、亲疏状态、活跃时间排序筛选，带 `withheld`）；
     - `POST /v1/memories/social-graph:get`：按 `person_ids` 或 `memory_ids` 批量读取人物社交记忆详情（可选带线索明细与关联段）；
     - `POST /v1/memories/social-graph:graph`：返回完整的有向属性图结构 `{nodes, edges}`（以用户 `me` 为中心节点，涵盖 `me ↔ 他人` 及 `他人 ↔ 他人` 的全部可见边与关系状态，屏蔽底层多表细节）；带问题检索（`recall`）时亦支持按命中节点的 1-hop 关系边补充关联人物上下文。

---

## 2. 改动文件范围清单

### 2.1 文档与表结构（协议先行）
- `src/kristal/infrastructure/storage/mysql/schema.sql`：唯一建表文件（扩充 `source` 注释，新增 `kristal_social_clues`、`kristal_social_graph_state`，共 43 张表）。
- `docs/concepts.md`：更新 §6.1/§6.3（新增 `social_graph` 记忆类型）、§8.3（人物来源新增 `memory` 及三要素准入规则）、§8.7（深度画像聚焦用户本人 `me`，配角关系与共同经历归入 `social_graph`）。
- `docs/data-model.md`：新增 `SocialGraphData`（`Memory.data` 的 `social_graph` 结构）、更新 `Person.source` / `Relation.source` 枚举（加入 `memory`）及 `PersonProfile` 说明。
- `docs/api.md`：更新 `memory_type` 枚举，在 §9 新增 `social_graph` 专属接口（`:list`、`:get`、`:graph`）。
- `docs/internals/social-graph.md`（新建）：记录 `social_graph` 内部链路、线索表、消歧与整理、提示词阶段。
- `docs/internals/pipeline.md`、`docs/internals/profile.md`、`docs/internals/llm.md`、`docs/README.md`：同步任务表、模型阶段、画像只针对 `me`、清理已删的分段认人说明。

### 2.2 清理已停用的 T2 分段认人遗留代码
- 删除 `src/kristal/domain/observation/identities.py`。
- 修改 `src/kristal/domain/observation/strategies.py`、`profiles.py`、`kinds/common.py`、`kinds/conversation.py`：移除 `IdentityResolver`、`IdentityVerdict`、`IdentityContext`、`LlmIdentityResolver` 及 `ObservationProfile.identities`。
- 修改 `src/kristal/application/pipeline/segmentation.py`：移除 `profile.identities` 调用分支。
- 修改 `src/kristal/application/graph/service.py`：移除只给分段认人用的 `unresolved`、`known_people`、`apply_identities`；新增供 `social_graph` 调用的受控方法（按 `source="memory"` 创建/更新人物、补充 `aliases`/`spoken_names`、维护 `memory` 关系边、软删无证据的 `memory` 人物）。
- 修改 `tests/test_persons.py`：移除针对死代码 `LlmIdentityResolver` / `apply_identities` 的旧单测。

### 2.3 画像收敛为仅用户本人 + 通用消费者依赖顺序
- `src/kristal/domain/graph/profile.py`、`src/kristal/domain/graph/profile_prompts.py`、`src/kristal/application/graph/profiles.py`：画像仅面向 `person_type == "user"`（本人 `me`），移除 `others_only`（`with_user`）及配角画像分支。
- `src/kristal/domain/memory/types/life_timeline.py`：`profile_requests` 只请求 `me`，`profile_sections` 移除配角 `shared` 分支；日叙事 `ready()` / `wait_reason()` 改用通用 `reader.consumer_lag(...)`，在 `social_graph` 启用时一并等待 `social_graph.extract` 追平当天段。
- `src/kristal/domain/memory/base.py`、`src/kristal/application/memory/reader.py`：把写死的 `assign_lag` 升级为通用的消费者游标查询接口，并支持在 `MemoryReader` 中为日叙事提供丰富的角色背景。

### 2.4 新增 `social_graph` 记忆类型全栈实现
- **领域层（`domain/`）**：
  - `src/kristal/domain/models.py`：`MemoryType` 增加 `SOCIAL_GRAPH = "social_graph"`；任务名枚举增加 `SOCIAL_EXTRACT`、`SOCIAL_TIDY`。
  - `src/kristal/domain/memory/types/social_graph_clues.py`：线索实体 `SocialClue`、状态实体、仓储协议 `SocialGraphRepo`、消歧对齐与回退纯规则。
  - `src/kristal/domain/memory/types/social_graph_prompts.py`：三个模型阶段的 `PromptSpec`（`social_graph.extract` 线索提取与角色消歧、`social_graph.write` 人物社交记忆卡生成、`social_graph.tidy` 跨角色查重合并、`social_graph.plan` 带问题检索规划，均带确定性 `mock`）。
  - `src/kristal/domain/memory/types/social_graph.py`：`SocialGraphModel(MemoryModel)` 实现（`affected_units`、`gather`、`generate`、`recall`、`routes`、`plan`、`chunks`、`rerank_text`、`order`、`present`）。
- **基础设施层（`infrastructure/`）**：
  - `src/kristal/infrastructure/memory/social_graph.py`：`MemorySocialGraphRepo`（内存实现，供单测和本地免基建运行）。
  - `src/kristal/infrastructure/storage/mysql/social_graph.py`：`MySQLSocialGraphRepo`（SQL 实现，同时兼容 MySQL 与 SQLite）。
- **应用层与接口层（`application/`、`api/`、`starter/`）**：
  - `src/kristal/application/memory/types/social_graph/{extract,tidy,read}.py`：增量提取任务、跨角色整理任务、专属读取服务 `SocialGraphAppService`。
  - `src/kristal/api/memory/types/social_graph.py`：请求/响应 Pydantic 模型与服务协议。
  - `src/kristal/starter/web/controllers/memory/types/social_graph.py`：FastAPI 路由控制器。
  - `src/kristal/application/container.py`、`src/kristal/starter/runtime.py`、`src/kristal/starter/web/app.py`、`src/kristal/starter/client.py`、`src/kristal/starter/sdk.py`：注册 `SocialGraphModel`、仓储、任务处理器、路由与 SDK 方法。

### 2.5 测试与真机验证
- 单元测试与契约测试：`tests/test_social_graph.py`（覆盖三要素准入、同音错字/简称消歧、`user` 优先防覆盖、删改原文自动回退、手动合并联动、权限 `withheld` 拦截与票据释放、`context:query` 联合召回、日叙事等待顺序、SQLite/MySQL 仓储契约），并确保现有全套 `pytest`、`pyflakes`、`test_boundary.py`、`test_no_dotted_fields.py` 全部通过。
- SIT 真实基建端到端验证：连接 SIT MySQL（`kristal` 库）+ 本地开源 Redis 8.8 + SIT Milvus + SIT ROS + 公司 MAAS 真实大模型，跑通你提出的完整业务场景（老板张三/张散/傻逼老板防重、Day1 小美闹别扭 → Day3 过生日关系缓和与日叙事联动、私密数据权限隔离、删原文回退），核验库表与向量数据后清理测试脏数据。

---

## 3. 分步执行计划

1. **Step 1：更新现行协议与内部设计文档**（`docs/concepts.md`、`data-model.md`、`api.md`、`internals/`）。
2. **Step 2：清理分段认人遗留代码 + 收敛画像为仅用户本人 + 升级通用消费者游标等待机制**，跑通存量单测确认零回归。
3. **Step 3：实现 `social_graph` 存储层与领域模型**（内存仓储 + MySQL/SQLite 仓储 + 纯规则与提示词 + 仓储契约测试）。
4. **Step 4：实现 `social_graph` 应用编排、消费召回与专属 API 接口**（`extract`、`tidy`、T4 `person:<id>`、`context:query` 联动、`:list`/`:get`/`:graph`），跑通全套单测、`pyflakes` 与 `flow_check`（提示词阶段 a：先以清晰直白的工程版跑通全链路功能与测试）。
5. **Step 5：SIT 真实基建 + 真实大模型全链路端到端实测与数据核验**。
6. **Step 6：提示词专项重构（阶段 b）**——对齐现有 `life_timeline` / `profile` 的提示词风格（平实直白 + 扎实的社会网络与人际关系理论支撑，如强弱连带、社交圈层、关系阶段与贴着人物写的白描原则），单独打磨全部 `social_graph` 提示词并复测，完成后将本设计提案归档至 `docs/archive/`。
