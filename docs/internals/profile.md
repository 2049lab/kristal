# 人物画像：结构、生产、记忆类型怎么供料

管画像怎么从材料里写出来、记忆类型怎么接进来。规则见 [concepts §8.7](../concepts.md#87-人物画像)，字段见 [PersonProfile](../data-model.md#personprofile)。
代码：`domain/graph/profile.py`（结构和信号的规则）、`domain/graph/profile_prompts.py`（基础提示词）、`application/graph/profiles.py`（生产）、
`domain/memory/base.py`（记忆类型一侧的契约）、`domain/memory/types/life_timeline/model.py`（人生叙事的供料）。
画像的第二层（解读，§7）：`domain/graph/interpretation/`（抽象、人生来信和提示词）、`application/graph/interpretation/`（取材、编排）。

## 1. 分工

```
原文 Item → Segment / Observation（材料基建）
      │
      ├─► 各记忆类型（MemoryModel 子类）── 自己触发、自己出材料包 ──┐
      │                                                            ▼
      └─► 人物服务（PersonService：人物、归属、合并）◄── 画像服务（PersonProfiles：挑信号、蒸馏、写入、快照）
```

| 谁 | 管什么 | 不管什么 |
|---|---|---|
| 画像服务 | 一个人是什么样的：两层结构、基础提示词（三层读法、五类信号、三道检验、弧光）、写入和快照、用户锁定 | 不知道有哪些记忆类型，不自己读段和记忆 |
| 记忆类型 | 要不要给画像供料、什么时候触发、这个单元里和某人有关的材料是什么、这种材料该怎么读 | 不知道画像有哪几项、怎么蒸馏 |
| 人物服务 | 人物、代号、合并、订正；合并后让画像重新蒸馏 | 不碰画像的内容 |

## 2. 记忆类型一侧的契约（`MemoryModel`）：模板方法的四个钩子

一次更新是画像服务里写死的流程（拿上一版当底稿 → 要材料 → 定要写的项 → 调一次模型 → 代码算的节 → 合成 → 和上一版比，没变就不写），
记忆类型只实现钩子。

| 成员 | 作用 | 默认 |
|---|---|---|
| `profile_requests(unit, record) -> [ProfileRequest(codes, unit)]` | 触发：这个单元的记忆写成后要更新谁。T4 只在单元**素材收完**（`ready`）的那一版调：到了等待上限强制写的中间版不调；收完后内容没变也调（中间版没触发过） | 空：不供料 |
| `profile_material(key, unit, subject, reader) -> ProfileMaterial \| None` | 材料包：这个单元里和这个人有关的材料（`day`、`title`、若干 `(小标题, 正文)`）。没有或太少返回 `None` | `None` |
| `profile_guide` | 这种材料怎么读：里面有什么、哪部分可靠、容易在哪看错。接在基础提示词的“这次的材料怎么读”一节 | 空 |
| `profile_sections(subject) -> [ProfileSection]` | 人生快照里这种记忆类型负责的几节：`key`、标题、`by`（`model` 在那次调用里由模型写，带写法 `guide`；`code` 由 `compute(key, unit, subject, reader, as_of)` 从自己的数据里算，只用 as_of 当天为止的数据）。键存成 `<记忆类型>_<key>`（如 `life_timeline_experience`，不用点：模型会把点当路径、调用方取字段也容易出错）；只有声明它的记忆类型触发时才写，别的记忆类型触发时只读 | 空：只更新基础部分 |

`ProfileSubject` 给出这个人的全部代号（含合并进来的；本人另有 `me`）。`reader` 是记忆类型平时收集输入用的 `MemoryReader`，
另有 `person_segments(codes, lo, hi)` 按段的人物索引取他在场的段。

**加一种给画像供料的记忆类型**：在它的 `MemoryModel` 子类里实现上面三样，注册进 `MemoryModelRegistry`。画像服务、提示词、表结构都不用改。
不实现就是不供料。`tests/test_profiles.py::test_another_memory_type_feeds_profiles_without_touching_the_profile_service` 是一个最小的例子。

## 3. 一次更新（任务 `person.profile`）

任务体：`{person_id, source, unit}`。`source` 是记忆类型，`unit` 是它的单元；两者为空表示只重新蒸馏（合并之后）。
去重键 `profile:{域}:{用户}:{人}:{source}:{unit}`，延迟 `profile_delay_seconds`（10 分钟 `【初值】`）；同一人串行（锁 `profile:{域}:{用户}:{人}`）。

1. 向 `source` 这种记忆类型要 `profile_material(unit, 这个人)` 和 `profile_guide`。
2. 有材料：调一次模型——要写的项 = 基础部分（本人 7 项，别人多“和用户之间”）+ 这种记忆类型 `by=model` 的节，去掉用户锁定的；
   输入是这些项的上一版、别的记忆类型的节（只读）、以前的全部信号、这包材料；输出是这包材料的信号和**要改的项**（不改的不给，照旧保留）。
   这包材料的信号记在 `(source, unit)` 名下，整体替换这一组旧的。然后算 `by=code` 的节，合成一版；什么都没变（模型没改、信号没变、
   代码算的节没变）就不写新的一版。写入时记下这一版的来路 `_meta = {trigger, changed}`。
3. 没有材料：这一组有旧信号就删掉，用剩下的信号重写上层（没有新材料的一次调用）；一条都不剩就把服务写的内容清空，用户锁定的留着；
   这一组本来就没有信号，什么都不做。
4. 条件更新写回人物表（`profile_version`），存快照（规则见 [storage.md](storage.md)）。

投任务时除了记忆类型点名的人，还会加上“这个单元名下已经记过信号的人”：他可能已经不在这个单元里了（话被订正给了别人），要走第 3 步把那一组清掉。

## 4. 人生叙事怎么供料

- 触发：日叙事收完后的那一版写成（之后订正、补传重写的照样触发），仅给**用户本人 `me`** 更新（身边其他角色的刻画与共同经历由 [`social_graph`](social-graph.md) 负责）。素材线一直开着时每 3 小时强制写的中间版不触发；月、年叙事是上卷、事件梗概和事件叙事是同一批事实的转述，都不触发。
- 材料：这一天的叙事、这一天涉及的事（事件线，前情到昨天为止 + 今天的进展；只是额外的结构化材料）、全天段的原话。
- 材料包：这一天的叙事全文 + 全天段的完整现场记录（超过 8 万字 `【初值】` 时按预算截断）。
- 读法：叙事是转述、只取事实；现场记录最可靠但会有错字、会把话记到别人名下；谈话里说起的旧事不算这一天的事。

- 人生叙事负责的节：本人“人生经历”（模型写；素材另加这一生的章节目录、重要程度 ≥ 0.7 的重大事件清单）和“正在经历的事”
  （代码从事件线算：那天还没结束的事件，按重要程度、最近活跃排，最多 5 件，每件标题、状态、开始日期、那天为止最近一条进展）。

## 5. 调用量

模拟 12 小时连续录音（144 个文件，假时钟，mock 模型）：日叙事写 4 次（素材线一直开着时每 3 小时强行写一版，录音停后写最终版），
本人和一位配角的画像各 4 次，段的理解 47 次，全部模型调用 91 次。一次订正：话被改走的人和接收的人各一次。合并：保留的人一次。
触发已经收成每人每天一次（2026-11-17，life-events.md）。

## 6. 已知的不足

- 说话人归属错了（转写把整场会记在一个人名下），画像跟着错，靠用户订正后回刷。
- 模型偶尔把对方说的话记到这一页主人头上（快模型更常见）。
- 上层每次整体重写，措辞会有出入；信号有总数上限，很早的会被挤掉。

## 7. 画像的第二层：解读

规则见 [concepts §8.8](../concepts.md#88-画像的第二层解读)，字段见 [PersonInterpretation](../data-model.md#personinterpretation)，取舍见 。

### 7.1 职责和边界

```
第一层 PersonProfiles 写成新的一版（写完快照）──回调 on_written──► PersonInterpretations.profile_written
                                                                     └─ 投 person.interpret（去重 interpret:{域}:{用户}:{人}，延迟 30 分钟）
worker：读最新一份快照 ─► 按 after 分层，同一层并行：hold → brief → due → 调模型 → finish → 去 AI 味改句 ─► 写 mem_person_interpretations
```

- 第一层只调回调，不认识第二层；第二层的结果存在单独的表里，画像 JSON 里没有，第一层蒸馏、叙事取画像当背景时都读不到（`tests/test_boundary.py`、`tests/test_interpretation.py` 守护）。
- 第二层不认识记忆类型、不读段：取材只经 `Sources`（`application/graph/interpretation/sources.py`），记忆类型的材料经 `MemoryModel.interpretation_material`。
- 和画像共用锁 `profile:{域}:{用户}:{人}`：同一人的两层写入串行（锁在执行期间续期）。

### 7.2 一项解读的契约（`InterpretationPiece`）

| 成员 | 作用 | 默认 |
|---|---|---|
| `key`、`label`、`stage` | 存储和对外的键、中文名、模型阶段 | — |
| `after` | 这一轮先等哪几项写完（它们的结果从 `done` 传进来） | 无 |
| `every` | 最短间隔 | 无：有新东西就跑 |
| `users_only` | 只给本人写 | 是（第一期） |
| `hold(last, first_seen, as_of, now) -> str` | 频控：这次先不写的原因，空串可以写。在取材之前判断，只用任务已经读到的本人记录和最近一次的结果，不增加查询 | 不限制 |
| `brief(src, done) -> Brief \| None` | 取材并排版；`None` 是证据不足，不调模型，这一项留空。`Brief` 带素材指纹（可以只拿在意的部分算）和分指纹 `marks`（变了就不受 `every` 限制） | 必须实现 |
| `spec() -> PromptSpec` | 提示词：方法论、写法、输出格式 | 必须实现 |
| `due(brief, last, now)` | 指纹没变不跑；变了且过了 `every`（或某个分指纹变了）才跑 | 见左 |
| `finish(out, brief)` | 模型输出 → (正文, 记一笔)；空串是证据不足 | 取 `text` |

`Sources` 给：`profile(keys)` 当前一版、`versions(keys, months)` 每月抽一版加 7 天前和当前、`recent(keys, days)`、`signs(kinds)`、
`material(kind)`（问所有记忆类型）、`history(key, n)` 这一项往期的结果。输入统一成 `{now, as_of, persons, blocks: [[小标题, 正文]]}`，
人物用短代号（同第一层的人物表），输出的代号还原，指本人的一律写“你”。
`now` 是【此刻】：调模型那一刻、用户所在时区（最近一段素材的时区，`PipelineRuntime.user_offset`）的日期、星期、农历、时段，前后最近的中国节日、西方节日、节气和间隔（过去的只提 30 天以内，7 天以内的都提 `【初值】`），由代码算好（`interpretation/moment.py`，农历和节气用 lunar_python），模型不自己推算。
有 `outline` 的项（来信）把大纲存进这一项（`PieceState.outline`，不对外），连同 `note`、正文开头给之后几次看，避免重复。

### 7.3 取材和节奏

| 项 | 取材 | 不取 | 证据不足 | 节奏 |
|---|---|---|---|---|
| 人生来信 `letter` | 最近 7 天内至多 3 个活跃日的真实生活现场节点与小确幸瞬间（`recent_days`）；近期互动的身边人与具体往来（`recent_people`）；处境、情绪与压力、压力指数、正在经历的事；内核、张力、弱点；MBTI（类型和四个字母）；最近 14 封信的大纲、引文和开头 60 字（不给往期全文） | 信号、历史版本 | 没有内核或处境 | 第一层出了新的一版就写（每天至多留一封）；`KRISTAL_LETTER_FIRST_MIN_HOURS` 首封门槛（从本人记录的 `created_at` 算）、`KRISTAL_LETTER_MIN_INTERVAL_HOURS` 最短间隔（从上一封的 `updated_at` 算，且同一天的画像只写一封），默认 0 不限制；指纹不算往期的信 |

人生叙事供的材料（只给本人，只到 as_of 为止）：`recent_days` 近 7 天内最近 3 个活跃日叙事的标题、情绪、场景节点与生活瞬间。社交图谱供 `recent_people`（近 7 天互动过的至多 6 位人物、关系现状与最近一次互动摘要）。数字都是 `【初值】`。

### 7.4 写入和清理

- 写在依据的快照那一天（每人每天至多一份），只放这一天写出内容的项，同一天后写的覆盖先写的；没写出新内容（模型给空串、证据不足、没到该写的时候）不覆盖已有的，不把以前的内容抄进今天，一项都没写出就没有这一行。调了模型却没写出的项，只在它最近一次有内容的那一行上更新 `run_at`、`fingerprint`（素材没变就不再重复调模型）。当前的解读按项各查一次最近一行有正文的（`latest_interpretation_items`，主键倒序）。写出新内容时发 `person.updated`。
- 某一项模型失败：别的项照常写入，然后抛出交给任务重试；写过的项指纹没变，重试时跳过。
- 第一层的信号清空（订正把话都改走了）→ 删掉这个人的解读；人物删除、被合并 → 删掉；注销随用户删。
- `scripts/rebuild_profiles.py` 重建画像：删掉旧的解读，重放期间不通知第二层，重放完给本人写一次。

### 7.5 调用量

只给本人写。没配频控时，画像每更新一版写一次来信（30 分钟内的多次更新合成一次），同一天可能重写；配了最短间隔就按间隔来。输入约 1–1.3 万字。
