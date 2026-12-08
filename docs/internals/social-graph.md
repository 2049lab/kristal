# 社交图谱记忆 `social_graph`：内部设计

管什么：如何从观察层 Segment 中识别人物、消解同音错字与简称指代、维护角色表骨架与线索台账、生成每个人物的社交记忆卡片并对外提供图消费能力。对外规则见 [concepts §6.4.2](../concepts.md#642-社交图谱记忆-social_graph)，字段见 [SocialGraphData](../data-model.md#socialgraphdata)，接口见 [api §9.5](../api.md#95-社交图谱记忆)。

代码：`domain/memory/types/social_graph/`（`clues.py` 线索实体、仓储契约与消歧纯规则，`prompts.py` 提示词，`model.py` `SocialGraphModel`）；`application/memory/types/social_graph/`（`extract.py` 增量提取、`tidy.py` 跨角色合并整理、`read.py` 专属消费接口）；`infrastructure/storage/mysql/types/social_graph.py`、`infrastructure/memory/types/social_graph.py`。

---

## 1. 链路

```text
T2 段闭合
 └─ T3 (social_graph)：消费 revision 日志 → 延迟投递后续任务 social_graph.extract（按用户去重，heavy 池）
       social_graph.extract（用户锁 sg-extract:{域}:{用户}）：
       ├─ 作废段 remove：删除该段线索 → 清理无证据的 memory 人物/关系 → 碰到的 person:<id> 标脏
       ├─ 新段 add：读当前角色表全貌 + 本批新段 → 调模型做指代消解与三要素准入
       │            → 经 PersonService 建/补人物与关系（source=memory，不覆盖 user）
       │            → 同事务写 kristal_social_clues 与 extracted_rev
       └─ 推进 consumer_cursors(social_graph.extract) → 标脏 person:<id> 投 T4 → 按阈值投 social_graph.tidy
             │
             ▼
 T4 memory.build (unit = person:<person_id>)：
       ├─ gather：角色骨架 + 该角色全量线索 + 重点出处段原文（milestone / 高权重 / 近期优先）
       ├─ generate：输出自然语言正文 content_template + SocialGraphData
       └─ 条件写入 kristal_memories（配料表 = 线索出处段并集）+ 投 memory.index 写向量索引
```

**与人生叙事的顺序协同**：`MemoryModel` 通过通用游标查询等待上游消费者。当 `social_graph` 启用时，日叙事（`day:YYYY-MM-DD`）在 `ready()` 中一并等待 `social_graph.extract` 的游标追平当天段的最大 `revision`（受 `ready_max_wait_hours` 上限兜底），使日叙事落笔时直接拿到当天新识别的人物代号与关系卡片。

---

## 2. 存储表分工

| 表 | 一行代表什么 | 关键约束 |
|---|---|---|
| `kristal_persons` / `kristal_person_relations` | 图谱顶点（人物）与有向边（`me ↔ 他人`、`他人 ↔ 他人`） | `source = memory` 仅在满足「是谁 + 叫什么 + 和用户什么关系」三要素时创建；`source = user` 的字段和用户删过的关系永不被覆盖 |
| `kristal_social_clues` | 一段素材对一个人物的一条完整线索，主键 `(segment_id, person_id)` | 存全 `mode`、`summary`、`detail`（`attributes`、`relation_signal`、`quotes`、`co_persons`、`peer_relations`）、`weight`、`milestone`、`label_id`；段作废按 `segment_id` 整段删除 |
| `kristal_social_graph_state` | 每个用户的提取与整理进度，主键 `(account_domain, user_id)` | `extracted_rev` 与线索在同一事务更新，保证崩溃恢复重跑幂等；`tidied_ms` 控制整理频率 |
| `kristal_memories` | 每个人物的社交记忆卡片（`memory_type = social_graph`，`unit = person:<id>`） | `label_id` = 该人物全部有效线索出处段的配料表并集；无有效线索时返回空草稿自动删除记忆 |

---

## 3. 实体消歧、整理与联动

1. **提取与消歧（`social_graph.extract`）**：
   - 输入包含用户当前全部可见人物卡片（代号、姓名、拼音读音、`aliases`、`spoken_names`、`relation_to_user`、`description`）、已知角色间关系边（`known_peers_text`）及本批新段（含说话人代号、时间、正文与理解话题）。
   - 对齐已有角色：结合读音模糊匹配（`phonetic.sounds_like`，“张散 / 张伞” → “张三”）、关系唯一性与上下文语义（“傻逼老板” → 唯一老板 `p_张三`）。新出现的同音错字写入 `spoken_names`，稳定简称/称呼写入 `aliases`。
   - 角色间关系边唯一收敛与增量沉淀：提取模型对照已知角色间关系，无新信息不重复输出，有新事实或关系变化时只输出增量短句；落库按无向人物对 `{A, B}` 维护唯一一条 `source = memory` 边，增量说明去重追加（上限 5 条 / 300 字），具体关系标签不被笼统泛词降级。
   - 新建角色护栏：代码校验模型输出的 `name`（非泛称，`real_name` 通过）、`relation_to_user`、`identity` 三项均非空才创建 `source = memory` 人物；当 `me` 已登记姓名、别名或同音词时，花名册显式告知模型并在后置拦截把本人误抽成外部角色。
2. **跨角色查重合并与本人自然愈合（`social_graph.tidy`）**：
   - 触发入口有两路：① `social_graph.extract` 提取新线索达到阈值或间隔到期；② 外部通过 `POST /v1/person` 或 `PATCH /v1/person/{id}`（含 `PATCH /v1/person/me` 给用户本人赋名）赋名/改名且与同用户其他可见角色出现同名或同音碰撞时，防抖投递 `social_graph.tidy`（无需等待下一段录音）。
   - 候选挑选优先保送存在同名/同音碰撞的角色对（防止未携带 `last_seen_ms` 的纯声纹节点在超 40 人时被截断），并向模型提供用户本人 `{{me}}` 的姓名/别名与处境摘要、每个候选人的媒体样本数、是否为刚补标姓名的纯样本空壳节点、以及与其他候选人的**同场对话段/原文共现证据**。
   - 安全边界：两个原本各自具备独立关系/背景的 `source = user` 角色永不自动合并；允许 `memory / imported / inferred` 节点并入 `user` 节点，允许本人尚未填名时误建的同名/同音非 `user` 角色自然并回 `{{me}}`，也允许刚由未知样本簇补标姓名的纯样本空壳节点（无线索、无关系描述）与唯一无冲突同名角色合流。
   - 经 `PersonService.merge(..., by_service=True)` 合并后，同步迁移样本、说话人归属重定向与 `kristal_social_clues`（并回 `{{me}}` 时清理误建的外部线索与卡片并重刷引用段），清理被合并方旧记忆并标脏目标 `person:<id>` 重建。
3. **外部手动操作联动**：
   - 用户通过 `/v1/person/{id}:merge` 手动合并人物或 `DELETE /v1/person/{id}` 删除人物时，经回调同步迁移或清理线索台账并标脏对应 `person:<id>`；客户端在“未知声纹认领”交互中若让用户直接点选已有角色并调用 `:merge`，可实现零延迟确定性合流。

---

## 4. 消费与检索

- **上下文包 `context:query`**：
  - 不带问题：按最近线索时间与亲疏重要度返回活跃人物记忆；
  - 带问题：`plan`（`social_graph.plan`，快速超时降级）识别问题提及的人物/关系关键词 → 人物精确路（匹配姓名、别名、拼音、关系，并顺着 1-hop 图关系边带出强关联邻居候选）+ 向量语义路（检索人物记忆块）→ RRF 融合 → 跨记忆类型统一精排。
- **专属接口**：`:list`、`:get`、`:graph` 均经 `MemoryReadService` 统一做配料表权限判定、代号渲染、溯源组装与 `withheld` 票据签发。
