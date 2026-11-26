# 整体设计：子域、服务和扩展点（开发规范）

管服务按什么切成模块、模块之间怎么调用、加新能力时改哪里。新代码先对照这一页；分层规则见 [AGENTS.md §3](../../AGENTS.md)，
生产链路的细节见 [pipeline.md](pipeline.md)，画像见 [profile.md](profile.md)。`tests/test_boundary.py` 守护其中能自动检查的几条。

## 1. 数据怎么流

```
写入（capture）            观察层（observation）                 记忆层（memory）                 消费
Item ──T1──► 规则包选定 ──► 素材线 Observation ──T2──► 段 Segment ──revision 日志──T3──► 脏单元 ──T4──► 各记忆类型的记忆 ──► 上下文包 / 专属接口
 │            （ObservationProfile）  切段、渲染、理解                     （每种记忆一个消费者）        │
 │                                                                                              └─► 画像（graph）：记忆类型点名、供料
 │                                                                                                     └─► 解读（画像的第二层）：只读画像 + 记忆类型供的高层材料
 └──► 归属（graph，“谁说了哪句话”）──────────────► 切段时按归属填说话人
```

每一层只认上一层的产物，不认它是怎么来的：

| 层 | 产物 | 认谁 | 不认谁 |
|---|---|---|---|
| 写入 | Item（原文） | 协议（kind / subtype） | 观察层、记忆类型 |
| 观察层 | Observation、Segment、revision 日志 | Item + 规则包 | 有哪些记忆类型 |
| 记忆层 | 各类记忆 | Segment（或下一级记忆） | 规则包、原文的具体格式 |
| 画像 | 人物画像（信号 + 上层） | 记忆类型给的材料包 | 有哪些记忆类型、段和记忆怎么存 |
| 解读（画像的第二层） | 成长与变化、平行时空、人生来信 | 画像（当前、历史版本、信号）+ 记忆类型供的高层材料 | 有哪些记忆类型、段和原文；第一层也不认识它 |

## 2. 子域和它们对外的服务

一个子域 = 一组领域模型 + 规则（domain）+ 一个对外的服务（application）。**别的子域只调这个服务，不碰它的仓储，不导入它的内部模块。**

| 子域 | 服务（入口） | 对外提供 | 依赖谁 |
|---|---|---|---|
| capture 写入 | `ItemAppService`、仓储 `ItemRepo` | 写入、覆盖、删除、溯源；把写好的原文交给生产链路 | 人物服务（写入时归属）、生产链路的入口 |
| observation 观察层 | `PipelineRuntime` 的入口（`items_written`、`reprocess`、`visibility_changed`、`regenerate_items`）；T1 / T2 | 原文 → 段；revision 日志 | 规则包注册表；人物服务（说话人、人物卡片） |
| memory 记忆层 | `MemoryModel`（每种记忆一个）+ 通用的 T3 / T4、`MemoryReadService` | 各类记忆的生产、召回、读取；给画像供料 | 段（经 `MemoryReader`）、人物目录（经 `PersonDirectory`） |
| graph 人物 | `PersonService`（人物、归属、合并、订正、段的人物索引）；`PersonRecognition`（身份比对）；`PersonProfiles`（画像） | 人物卡片、按日期的画像、说话人、订正后的回刷请求 | 记忆类型的供料接口；生产链路的回刷入口（经回调注入） |
| access 权限 | 读取判定、票据、权限设置 | 读原文、读记忆时的放行和 withheld | 无（纯规则） |
| platform 平台 | app、Profile、类型、变更、审计 | 配置和观测 | 无 |

跨子域的依赖都是**接口或回调**，在组合根（`application/container.py`、`starter/runtime.py`）组装：

| 谁要用 | 要什么 | 接口 | 组装处 |
|---|---|---|---|
| 记忆类型 | 读段、读下一级记忆、人物卡片、画像快照、某人在场的段 | `MemoryReader`（`domain/memory/base.py`） | `RepoMemoryReader` |
| 观察层、记忆层 | 人物卡片、画像 | `PersonDirectory`（`domain/graph/directory.py`） | `PersonService` |
| 观察层 | 说话人归属、本人代号；写段的人物索引 | `PersonService.speakers_of`、`index_segments` | — |
| 人物服务 | 订正后让原文重新生成、段 → 原文 | 回调 `regenerate`、`segment_items` | `graph/support.attach_people` |
| 人物服务 | 合并后画像重新蒸馏 | 回调 `on_identity_changed` | `graph/support.attach_profiles` |
| 记忆层 T4 | 记忆写成后通知画像 | `PipelineRuntime.request_profiles` → `PersonProfiles.request` | 运行时 |
| 画像服务 | 材料包、读法 | `MemoryModel.profile_material` / `profile_guide` | 按任务里的记忆类型名从注册表取 |
| 生产链路 | 人物子域的异步任务 | `PipelineRuntime.register_handlers(graph.support.task_handlers(ctx))` | 组合根 |

## 3. 扩展点：加新能力改哪里

| 要加的 | 做什么 | 不用改 |
|---|---|---|
| 一种新的素材（新的 kind / subtype 进观察层） | 写一个 `ObservationProfile`（素材线怎么归组、单元怎么展开、怎么切段、渲染、理解、摘要，`domain/observation/strategies.py` 的几个策略），注册进 `ProfileRegistry` | T1 / T2 编排、记忆层 |
| 接入一个开源记忆框架 | 写一个 `ExternalMemoryModel` 子类：`apply`、`search`、`drop`，按需 `delete_ids`、`to_messages`、`config_model`（[external-memory.md](external-memory.md)）；默认不启用，部署方在 `[memory_types.<名字>]` 里打开 | T1–T4、读取、权限、审计 |
| 一种新的记忆类型 | 写一个 `MemoryModel` 子类：读哪些素材（`sources`）、受影响的单元、收集输入、生成、上卷、召回、对外字段；注册进 `MemoryModelRegistry`。需要专属接口就在 `api/memory/types/`、`application/memory/types/`、`controllers/memory/types/` 同名加一组 | T3 / T4、上下文包、观察层 |
| 让一种记忆给画像供料 | 在它的 `MemoryModel` 里实现 `profile_requests`、`profile_material`、`profile_guide` | 画像服务、画像提示词、表结构 |
| 画像加一项上层 | `domain/graph/profile.py` 的 `PROFILE_DIMENSIONS` 加一条 | 表结构、协议的形状 |
| 画像的第二层加一项解读 | 写一个 `InterpretationPiece` 子类（`domain/graph/interpretation/`：实现 `brief` 取材排版、`spec` 提示词，按需覆盖 `due`、`finish`），登记进 `registry.PIECES` | 编排、表结构、接口 |
| 让一种记忆给解读供料 | 在它的 `MemoryModel` 里实现 `interpretation_material`（材料种类见 `INTERPRETATION_KINDS`） | 解读服务、提示词 |
| 换一种认人的方法（声纹、人脸向量） | 实现 `Identifier` | 身份比对的编排、接口 |
| 一个新的模型阶段 | 在 `PromptSpec.stage` 里声明，模型配置的 `[stages]` 配模型（或用 `default`） | 调用方代码 |

## 4. 规则

1. **子域之间只调服务**：不导入别的子域的 application 模块（组合根除外），不碰别的子域的仓储。`pipeline`、`memory` 不导入 `application.graph`、不用 `people.repo`（`test_boundary.py` 守护）。
2. **上游不认识下游**：观察层不知道有哪些记忆类型；画像服务不知道有哪些记忆类型（`test_boundary.py` 守护）；记忆类型不依赖具体的规则包。
3. **下游从上游拿的是产物，不是做法**：记忆类型读的是 Segment，不读原文的具体格式；画像读的是材料包，不读段和叙事。
4. **由谁的数据，谁决定怎么用**：要不要给画像供料、供什么、什么时候触发，由记忆类型定；画像只定义“一个人是什么样的”。
5. **跨子域的通知走回调或任务**：在组合根注入，被通知的一方不知道是谁通知的。异步的一律经消息队列，任务体只带 ID，执行时读最新状态。
6. **一个事实只存一处**：“谁说了哪句话”只看归属表；人物的名字只在人物表，别处存代号；画像只在人物表和快照表。

## 5. 已知的妥协

- 人生叙事的专属接口在组合根（`container.py`）和路由注册（`starter/web/app.py`）里写死：每种记忆类型的专属接口协议各不相同，所以按类型显式注册。
- `application/graph/tasks.py` 里兼容升级前投进队列的旧画像任务，写死了 `life_timeline`；旧任务消费完就删。
- 观察层只接入了音频转写和纯转写对话（[pipeline.md §6](pipeline.md#6-观察层语音线的实现)）。
