# 0002 记忆切面自声明关注边界，经 JEV 认知透镜按需消费段

- 日期：2026-12-28
- 状态：已采纳

## 决定

1. 每种记忆类型（`MemoryModel`）通过可选的 `FacetSpec` 声明自己是什么（`what`）、用途（`purpose`）、关注的基本维度（`focus`）、明确忽略的内容（`ignore`）以及三档关注标准；部署方可在 `[memory_types.<name>]` 中覆盖或设 `lens_enabled = false` 直通。
2. 切段（T2）与记忆消费（T3）之间设立独立的评估任务 `memory.assess`（游标 `consumer_cursors.consumer = "memory.assess"`）：对每条新闭合的段只调 1 次 JEV，基于段的客观背景与索引（不含长原文 `text`）并行判别全部启用切面的关注档位（`none` / `index` / `full`）与命中焦点，结果写入轻量的 `kristal_segment_attention` 表。
3. 所有记忆消费点（T3、前置提取/归属、T4 重建、外部记忆框架）统一经 `MemoryReader` 的公共认知切面投影方法读取段：
   - `none`：不标脏、不进入该记忆切面的输入与配料表；
   - `index`：只提供背景、标题、摘要、要点与阅读指引，`text` 原文置空；
   - `full`：在 `index` 基础上附上完整 `text` 原文；
   - 多条素材线并存时，下游输入按 `observation_id` 分组依次排列；同一素材线内若跳过了前序段，在组头自动补上符合密级的前情摘要与要点并计入血缘。
4. JEV 调用内置退避重试；若任务级连续重试仍失败，自动写入 `level = "index", degraded = 1` 并推进游标，确保记忆生产不断流且事后可重刷。

## 为什么

- 8 种标准素材都已进入观察层成段，仅靠 `kind/subtype` 静态白名单要么把代码细节、外部文档灌入人生叙事与社交图谱，要么漏掉 AI 会话和个人笔记里的关键生活事实。
- 段本身已经是无偏的结构化索引（`source_context + title + summary + points`），JEV 只需读几百字索引就能在 ~400ms 内完成全切面对比判别。
- 把分档查询、原文裁剪、按素材线分组与跳段补前情收口到 `MemoryReader` 公共切面，新增记忆类型无需重复编写过滤逻辑。

## 影响

- 新增表 `kristal_segment_attention`（只存档位、焦点键与声明哈希，不存原文）；存量表无结构变更。
- `life_timeline`、`social_graph` 与 `ExternalMemoryModel` 基类默认 `sources` 放宽为 `("*/*",)`，由 `sources` 保留部署级合规硬边界、JEV 负责内容级按需消费。
- `GET /v1/memories/types` 返回各启用切面的声明元数据（`title`、`what`、`purpose`、`focus`、`ignore`、`lens_enabled`）。
