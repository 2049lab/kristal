# 记忆生产与消费：内部设计

管什么：Item → Segment / Observation → 各类记忆 → 上下文包这条链路在服务内部怎么做：技术架构选型、任务编排、并发与扩展、领域模型与扩展点、观察层（语音线）、记忆模型、上下文包的召回与排序、存储、代码结构。对外行为以 [concepts §6](../concepts.md#6-观察与记忆) 为准，本文不重复规则。

代码位置（目标结构，实现中）：见 §10。

---

## 1. 技术架构选型

### 1.1 我们的负载长什么样

| 特点 | 对架构的要求 |
|---|---|
| 写入是突发的：一段 2 小时录音拆成 20 个文件几秒内到达；存量导入一次几千条 | **合并**：20 个文件只该触发一次分段，不是 20 次；**削峰**：存量不能挤占实时 |
| 处理顺序有局部要求：同一条素材线的段要串行生成（下一段参考上一段之后的摘要）；同一用户的 revision 要按提交顺序；同一个记忆单元不能被两个实例同时重建 | **按对象串行、对象之间并行**；没有全局顺序 |
| 下游粒度和上游不同：分段按素材线，叙事按“用户 × 天”，一天的叙事由多条素材线的段共同决定 | 层与层之间要能**按下游自己的粒度重新聚合** |
| 有“等一会儿再做”的需求：最后一段要静默 10 分钟才闭合；同一天短时间多次变化只重建一次 | **延迟任务**，且不能依赖某个实例内存里的定时器 |
| 模型调用慢（秒级）、有配额 | **限流和背压**；读请求路径上不能有长耗时 |
| 以后会不断加 kind 和记忆类型 | 加一种 kind 或记忆**不改编排**，只多一组策略或一个消费者（§5） |

### 1.2 三种做法对比

| 做法 | 怎么做 | 对我们的问题 |
|---|---|---|
| A. 纯事件驱动（每个事件处理一次） | 写入、段提交等事件发到总线，各阶段订阅后逐条处理，事件里带数据 | 逐条处理没法合并：20 个文件触发 20 次分段，每来一段叙事重写一次；事件丢失、乱序、重复都要额外补偿；事件里带的数据可能和库里不一致 |
| B. 按会话的任务队列 | 每个会话一个 Redis 列表，dispatcher 取会话逐条消费，游标 + processing 列表保证不丢 | 队列以会话为单位，叙事这种跨素材线、按天聚合的下游放不进去；dispatcher 的在途去重在进程内，多副本下要另外加锁兜底；队列本身是一份状态（24 小时 TTL），和业务状态是两份事实 |
| **C. 事件触发 + 状态驱动的任务（采用）** | **状态只放在 MySQL**（原文的处理进度、Segment 的 revision 日志、记忆的脏标记）；消息队列只传“某个对象有新状态了，去看看”的信号，按对象去重；处理时读库里的最新状态，**一次把这个对象的待办全部追平** | 需要每个处理都写成幂等的“追平”操作；需要低频巡检兜底信号丢失（§3.4） |

C 本质上是 Kubernetes 控制器的“读当前状态 → 调谐到期望状态”模式，加上一个只追加的 revision 日志做层间解耦：

- **层与层之间是事件驱动的**：观察层提交 Segment 时写入 revision 日志（只追加，按用户递增），这就是领域事件 `SegmentCommitted` 的持久化形式；每种记忆是这个日志的一个**独立消费者**，各自记游标。加一种记忆 = 注册一个新消费者，观察层不用改，也不用知道它的存在。
- **执行是任务队列**：任务队列（单机是进程内队列，多实例是 Redis Streams）只负责“唤醒某个对象的处理”和“过一会儿再唤醒”，任务体只有对象 ID。
- **消息丢了、重复了都不影响正确性**：任务不携带要处理的数据，处理时去读库里还没处理的部分。重复投递 → 发现没有待办，直接结束；丢了 → 下一次信号或巡检会把它追平。

## 2. 任务

| 任务 | 处理对象 | 触发 | 去重键 / 锁 | 追平什么 |
|---|---|---|---|---|
| T1 `item.process` | 一条 Item 的一个版本 | 写入、覆盖、改密级、`reprocess`；已删除（墓碑）的版本只由巡检补发 | 去重 `item:{item_id}:{version}`；比对说话人映射时加素材线锁 | 判定密级、比对说话人映射（身份变了回填）、归入 Observation；墓碑只唤醒它所在素材线的 T2 |
| T2 `observation.segment` | 一条 Observation | T1 完成；删除已入素材线的原文；尾部静默检查（延迟投递） | 去重和锁都是 `obs:{observation_id}` | 把这条素材线上还没进段的素材全部切段、生成、提交；墓碑的段作废重切，提交时物理删除墓碑 |
| T3 `memory.consume` | 用户 × 记忆类型 | T2 提交了新段 | `consume:{domain}:{user}:{memory_type}` | 读 revision > 游标 的段，交给记忆模型算出受影响的工作单元，标脏 |
| T4 `memory.build` | 用户 × 记忆类型 × 工作单元（如“某一天”） | T3 标脏（防抖延迟）；下一级重建完成 | `build:{domain}:{user}:{memory_type}:{unit}` | 按脏标记重建这个单元的记忆，再标脏上一级 |
| `person.identify` | 一张比对单 | `:identify` 提交 | 锁 `identify:{domain}:{user}`（同一用户的比对串行，避免同一个陌生人被两次比对各建一个）| 截片段 → 比对 → 建人物 / 留观察样本 → 写结果 |
| `person.describe` | 一个人物 | 这个人新增了样本（延迟 10 分钟 `【初值】` 合并）| 锁 `describe:{person_id}` | 从样本写外貌、声音特点（用户写过的不覆盖）|
| `person.profile` | 一个人物 × 一天 | 日叙事写成（延迟，合并同一天的多次重写）；合并后只用已有的信号重新蒸馏 | 锁 `profile:{domain}:{user}:{person_id}`（同一人的画像串行，快照链不乱）| 补写 / 校准这个人的画像，写一份当天的快照 |
| `user.erase_recheck` | 一次注销 | 用户注销（延迟 `KRISTAL_PIPELINE_ERASE_RECHECK_SECONDS`，默认 10 分钟 `【初值】`）| 去重 `erase:{deletion_id}`；锁 `erase:{domain}:{user}` | 注销和在途任务之间没有互斥，注销那一刻正在执行的任务会把本人、归属、段等写回来：到点再删一遍。这期间调用方又写了原文、注册了人物或样本的，当成新用户，不删（`application/platform/erasure.py`）|

- 前四个任务的处理代码对所有 kind、所有记忆类型通用，具体做什么由策略和记忆模型决定（§5）。
- **车道**：看 Item **最新内容**的发生时间，距今超过 `KRISTAL_PIPELINE_BULK_AFTER_HOURS`（默认 24 小时）`【初值】` 的（存量导入、补传）走批量车道 `task-bulk`，其余走实时车道 `task-rt`；后续任务继承车道，巡检补发和重新生成固定走批量车道。“最新内容的发生时间”按 kind 取（`domain/capture/timing.py`）：会话取最后一条消息的 `at`，音视频取 `occurred_at` + `duration_ms`，持续型事件取 `ended_at`，其他取 `occurred_at`。这样几个月前的会话今天接着聊，新消息仍走实时车道。两条车道是独立的消费组，各自配并发。
- **池**：按任务的耗时分两个池。`main` 放 T1、T3、`memory.index` 这类秒级任务；`heavy` 放要调大模型、一次几十秒到几分钟的任务：T2 切段理解（`observation.segment`）、全部的 T4（所有记忆类型、日 / 月 / 年、不论谁触发）、归事件与整理（`life_timeline.assign` / `tidy`）、社交图谱提取与整理（`social_graph.extract` / `tidy`），
以及人物的四个任务（`person.identify`、`person.describe`、`person.profile`、`person.interpret`）。池由任务的处理器声明（`TaskHandler.pool`），投递时 `Dispatcher` 盖到任务上，业务代码不用管。池 × 车道 = 四个队列：`rt`、`bulk`、`heavy-rt`、`heavy-bulk`，各一个 topic 和消费组，由不同的 kristal worker 组消费（§4.1）。T2 / T4 整个任务进 heavy，不把“调模型”一步拆出去：锁从头持有到写完、消息做完才确认，进程崩溃时消息队列会重投。没配置 heavy 的 topic 时，heavy 的任务退回同车道的 `rt` / `bulk`，行为和不分池一样。
- 任务体只有任务名、对象 ID、车道，不放用户内容（[infrastructure.md · 消息队列](infrastructure.md#消息队列events--pulsar)）。

### 2.1 一次完整的流程

| 步 | 在哪 | 处理对象 | 做什么 | 串行 / 并行 |
|---|---|---|---|---|
| ⓪ 写入 | web，同步 | 一批原文 | 验签 → 校验 → 原文存库（`segmenting = pending`）→ 每条原文贴一张 T1 → 返回。不挂素材线、不做任何慢操作 | — |
| T1 | worker | 一条原文的一个版本 | 查版本（过期就作废）→ 选清洗规则包（没有匹配或音频没转写 → `skipped`）→ 判定密级 → 挂到素材线（upsert）→ `running` → 贴 T2（按素材线去重）。**只改原文的状态字段，不改内容、不复制**。以后 ASR、图片描述这类单文件的重活也放这里，结果按“原文 + 版本”另存 | 按原文并行 |
| T2 | worker（heavy） | 一条素材线 | 收新素材 + 尾部缓冲 → 铺时间轴 → 切段 → 逐段清洗、认人（规则包配了才做，现在都不配，§6.4）、理解、提交（每段一个 revision）→ 更新素材线摘要 → 贴 T3；尾部非空时贴延迟 T2（§6.3） | 同一素材线串行 |
| T3 | worker | 用户 × 记忆类型 | 读 revision > 游标 的段 → 去掉这种记忆不读的素材（`sources`）→ 记忆模型判断影响了哪些工作单元（人生叙事：哪几天）→ 标脏 → 推进游标 → 贴延迟 T4（防抖） | 同一用户 × 类型串行 |
| T4 | worker | 用户 × 记忆类型 × 工作单元 | 用这个单元的**全部**输入从头重写（不是追加），条件写入 → 发 `memory.*` → 标脏上一级（日 → 月 → 年，只往上，不往后） | 同一单元串行 |
| 归事件 `life_timeline.assign` | worker（heavy） | 用户 | 人生叙事声明的后续任务（`MemoryModel.followups`）：T3 消费完投递，延迟 30 分钟 `【初值】`、按用户去重。读自己的游标（`consumer_cursors.consumer = life_timeline.assign`）之后的变化，一次最多 8 段新段：作废段的记录、候补、它发现的关系删掉；已归过的段跳过（重跑幂等）；新段的话题清单 + 候选事件（最近 60 天活跃的 + 向量最像的 10 个）调一次模型 → 一个事务写记录、新事件、状态、关系、候补 → 推进游标 → 标脏 `event:<id>`；读满了立即再投；跑完检查要不要整理。巡检只补发“落后的段闭合超过 30 分钟延迟 + 10 分钟宽限还没被归”的（等待期间游标落后是正常的，不提前跑） | 同一用户串行（锁 `lt-assign:{域}:{用户}`） |
| 整理 `life_timeline.tidy` | worker（heavy） | 用户 | 不是定时任务：归事件跑完顺带检查，满 7 天且期间有新东西，或新建 10 个事件 / 攒了 50 条候补就投 `【初值】`。先想后改：不持锁读快照、调一次模型（合并、退回、升格、关系、改类别）+ 规则（沉寂、降级）；持归事件的锁应用，事件 version 变了的跳过；护栏：只能退回重要程度 < 0.5、影响度 < 0.7 的，合并要求同类别 | 同一用户串行 |
| 读取 | web，同步 | 一次请求 | 定类型 → 算权限 → 各类型并行召回、RRF、精排 → 按类型分组返回（§8） | — |

- **同一天为什么会反复重写**：同一天的素材会分几次到达（多个来源、尾部晚闭合、离线补传、存量导入），已有素材也会变化（覆盖、密级变化、涉及用户本人的人物合并）。每次都用当天全部段从头写，结果和到达顺序无关；防抖保证短时间内只写一次。
- **事件和日历无关**：归事件跟着段走（约 30 分钟一批），日叙事跟着“这一天收完”走，画像跟着日叙事收完后的那一版走；日叙事的 `ready` 多一条“这一天的段都归过事件了”（[life-timeline.md §5](life-timeline.md#5-输入怎么组织)）。
- **为什么月由日写、年由月写**：一个月可能有上千段，逐层概括让每一层的输入量可控，粒度越大越概括。

## 3. 并发、一致性与可靠性

### 3.1 去重和锁

| 机制 | 做法 |
|---|---|
| 投递去重 | 投递前 `SET NX task:{去重键}`（TTL 10 分钟 `【初值】`）；**worker 开始执行时先删去重键**，执行期间新来的信号会再排一次，不会丢更新 |
| 对象锁 | Redis 锁：值是随机 token，TTL 5 分钟 `【初值】`，长任务分段续期，释放时比对 token（Lua）只删自己的；拿不到锁 → 延迟 5 秒重投，不阻塞 worker |
| 没有全局锁 | 锁的粒度只有素材线、用户 × 记忆类型、工作单元三种 |

**任务的完成标记**（`Dispatcher.handle`、`TaskHandler.fingerprint`）：投递是“至少一次”（消息重投、巡检补投、崩溃重跑），
每个任务必须重复执行也不出错、不重复花钱。任务可以声明自己这次输入的指纹（只算输入，不算它自己会写的东西）：
分发器拿到锁后先查 `done:{任务名}:{去重键}:{指纹}`，有就直接结束（消息确认、不再重投、不调模型）；成功执行完才记下（7 天 `【初值】`），
执行失败不记。指纹变了说明输入变了，照常执行；标记丢了最多多跑一次。不声明指纹的任务（自己能判断有没有新东西的，
如 T1 按版本、T3 和归事件按游标、T4 按 `built_revision`）照旧。

| 任务 | 指纹 |
|---|---|
| 快照更新 | 记忆类型的钩子 `profile_input_version`：人生叙事是那一天日叙事的 ID、`built_revision`、版本（只重新蒸馏的不查） |
| 整理事件线 | 上次整理的时间 + 之后新增的记录数 |
| 外貌、声音描述 | 这个人（含合并进来的）的样本、名字、关系、描述 |
| 向量同步 | 记忆的版本号和配料表；删了是 `deleted` |

### 3.2 写入的幂等和顺序

| 地方 | 做法 |
|---|---|
| Segment 提交 | 一个事务：`UPDATE user_revisions SET revision = revision + 1`（行锁）→ 读出 revision → `INSERT IGNORE segments`（唯一键 `segment_key` = 来源的哈希）→ 写 `segment_sources`、`segment_persons` → 被替代的段 `superseded = 1` → 更新 Observation。后一个分配者要等前一个提交才拿到行锁，所以**提交顺序 = revision 顺序**，消费者不会越过还没提交的小号 |
| 消费者游标 | `UPDATE consumer_cursors SET revision = 新值 WHERE ... AND revision = 旧值`（条件更新），只前进不后退 |
| 脏标记 | `INSERT … ON DUPLICATE KEY UPDATE revision = GREATEST(revision, 新值)` |
| 记忆重建 | 写记忆时条件更新 `built_revision < 本次 revision`，旧结果不会覆盖新结果；删脏标记时只删 `revision` 仍等于本次的那条 |
| 至少一次投递 | 所有任务按“重复执行结果不变”写 |

### 3.3 失败和重试

- 任务内部失败（模型超时、数据库抖动）→ 抛出，消息队列按订阅配置重试 3 次，之后进死信。状态还在库里，死信只用于告警和人工排查，**不需要重放死信也能恢复**（巡检会追平）。
- 单个对象反复失败（毒数据）：在对象上记失败次数和最近错误，超过 5 次 `【初值】` 标记为 `failed`，跳过并告警，不堵后面的数据。Item 的 `processing.segmenting = failed` 对外可见。

### 3.4 兜底巡检

信号可能丢（投递失败、进程在提交后投递前崩溃）。兜底不用全局扫描：

- 用户按哈希分成 N 个分片（256 `【初值】`）；每个 kristal worker 的主进程每 60 秒走一遍分片，抢到分片租约（Redis 锁，60 秒 `【初值】`）才巡检它。**查完不释放租约，等它到期**：每个分片全集群一个周期只查一次，实例越多，每个实例分到的分片越少；查失败时立即让出。没有任何一个实例是必需的。
- 巡检条件都走索引：`segmenting` 为 `pending` / `running` 且超过 15 分钟 `【初值】` 没动静的 Item（→ T1）、游标落后于最新 revision 的用户（→ T3；归事件的游标另有门槛：落后的段闭合超过延迟 + 10 分钟 `【初值】` 才补发）、存在超过 15 分钟的脏标记（→ T4）。命中就补发对应的信号。

**巡检分不清“信号丢了”和“信号还在排队”**（积压时两者在库里都是“很久没动静”），所以误判的代价必须有上界，否则越堵越补、越补越堵：

| 做法 | 作用 |
|---|---|
| 补发用和正常投递相同的去重键（T1 是 `item:{item_id}:{version}`，不加时间） | 还在排队的不再补一张；失败次数记在同一个键上，反复失败的能凑满次数标成 `failed` |
| 补发 T1 后批量刷新这批 Item 的 `touched_ms` | 同一条最多每 15 分钟补一次；每轮每个分片 200 条 `【初值】` 的名额会轮到后面的 |
| 补发的任务固定走批量车道（T4 是 `heavy-bulk`） | 不和新写入抢实时车道 |
| 四个任务对重复的信号都是“查库、没有待办就结束”（T1 见 §6.1） | 重复多少次结果都不变 |

## 4. 池化、削峰与横向扩展

### 4.1 进程和池

| 资源 | 做法 |
|---|---|
| 进程形态 | **一个服务一个进程**：`kristal` 对外提供接口；`PIPELINE=mq` 时同一个进程里还起消费线程和巡检线程（`starter/worker.py` 的 `Worker`，`KRISTAL_WORKER_ENABLED` 默认开），和接口共用一套运行时和连接池。每台机器部署的都一样，扩容就是加实例。`kristal worker` 命令只起干活的部分，需要单独扩容干活的实例时才用。本地开发可以用进程内队列（`PIPELINE=local`） |
| 消息消费 | 每个并发一个消费线程（`tasks/redis.py`：消费组读、处理完确认，超过认领时间没确认的由别的实例认领重投）；handler 是 I/O 密集的，线程足够，必须线程安全。一个实例消费哪些队列（`KRISTAL_WORKER_LANES`：`rt`、`bulk`、`heavy-rt`、`heavy-bulk` 任选，留空 = 全部）、每个队列的并发（`KRISTAL_WORKER_CONCURRENCY_RT` 默认 4、`_BULK` 2、`_HEAVY_RT` 16、`_HEAVY_BULK` 4 `【初值】`）都是配置项 |
| 两组 worker（可选） | 默认不分组：每个实例消费全部四个队列。需要分开扩容时，同一份程序靠环境变量分组：**main 组** `KRISTAL_WORKER_LANES=rt,bulk`；**heavy 组** `KRISTAL_WORKER_LANES=heavy-rt,heavy-bulk`，并发开到每进程 16–32（主要在等模型，不占 CPU），两组各自扩缩容：叙事积压只加 heavy 组；heavy 组的上限是模型配额，不是 worker 数。heavy 队列每次只拉 1 条，做完再拉下一条：一批里不会有任务排在几分钟的 T4 后面空等。认领超时（`KRISTAL_QUEUE_CLAIM_IDLE_SECONDS`）要大于最长的 T4，否则执行中的 T4 会被别的实例认领重投：锁挡住并发写、重投的那张查不到待重写登记就空转结束，结果不错，只是白绕几轮 |
| 上线顺序 | 先上 heavy 组，再上 web 和 main 组：过渡期旧 web 把 T4 投到 `rt`，main 组照样执行（处理器不看池），不丢任务；只部署一组 worker 时把 `WORKER_LANES` 留空，四个队列都消费 |
| 数据库连接 | 每个进程一个连接池（默认 20 + 溢出 20 `【初值】`），接口和消费线程共用；**总连接数 = 每进程池大小 × 副本数**，按共享 MySQL 的上限倒推 |
| 模型调用 | 进程内信号量限制并发；每个模型的并发上限在模型配置里；超时 + 指数退避；被限速时**延迟重投任务**，不占着 worker 等 |

### 4.2 削峰和背压

**批量投递**：逐条发送一次一个往返，批量发送快一两个数量级。延迟任务（尾部闭合、防抖、锁忙重投）数量少，逐条发。

**长任务**：对象锁在执行期间每 60 秒续一次（TTL 5 分钟），模型调用慢时不会锁过期、被别的实例并发处理；一次 T2 最多生成 20 段 `【初值】`，存量导入时其余的单元放回尾部、立即再排一次，单个任务的时长有上界。尾部是否静默只看已经过去的时间：未来时间的数据（调用方时钟偏差）按到达时间算。

压测方法和结果见 [testing.md §4](testing.md#4-读写并发压测scriptsload_testpy)。


- 写入接口只做校验和保存原文，立即返回；后面全部异步。
- 存量走批量车道，配较低的并发；实时车道永远有独立的消费能力。
- 合并本身就是削峰：同一素材线 20 个文件 → 1 次分段；同一天 30 个段 → 防抖后 1 次重建。
- 模型限速饱和时任务延迟重投，积压留在消息队列里，不会压垮 worker 或数据库。

**写入背压**（规则见 [concepts §6.9](../concepts.md#69-什么时候生成)）：`items:batch` 开头按 `(账号域, user)` 每分钟计数，Redis 键 `count:write:{账号域}:{user}:{分钟}`（`INCRBY` 本批条数，TTL 120 秒），先计数再校验，被拒绝的请求也算（重试风暴同样受限）。

| 累计（含本批） | 处理 |
|---|---|
| ≤ `KRISTAL_WRITE_SOFT_PER_MINUTE`（200 `【初值】`） | 照常：T1 按原文时间选车道 |
| > 软上限 | 照常保存，这批的 T1 固定走批量车道；后续 T2–T4 继承车道，一个用户刷量不挤占别人的实时车道 |
| > `KRISTAL_WRITE_HARD_PER_MINUTE`（5000 `【初值】`） | 抛 `rate_limited`，整批不保存，`Retry-After` = 到下一分钟的秒数 |

- 键按用户打散，没有热 key；分钟按 `PipelineRuntime.clock` 取，各实例时钟差几秒只影响窗口边界。
- 只限单个用户的写入速率，不看全局积压：全部用户都正常、但总量超过消费能力时靠积压告警和扩容，不让所有用户一起被拒。
- 没有生产链路（`KRISTAL_PIPELINE=off`）时不计数。上限设成 0 表示不启用这一档。

### 4.3 读路径

- `context:query` 在 web 进程里同步执行。**不带 `query` 不调模型**；带 `query` 时调规划模型（`life_timeline.plan`）、向量模型、精排模型，各自带超时、独立降级（§8），不设总截止。web 进程因此也要装上模型配置和密钥。
- 各记忆类型的专属接口（如人生叙事 `:list` / `:get` / `:status`）同步执行、不调模型；每个请求的查询次数固定（不随条数增长）：权限 1 次、记忆 1–2 次、来源段 1 次，`:status` 是记忆、待重写登记、素材线各 1 次。
- 多种记忆类型并行（`retrieval.parallel`，每进程一个线程池）；等模型、等向量库用另一个池（`retrieval.within`），超时在调用线程放弃等待。
- 权限判定每个请求只做一次：几十个权限组判一遍，得到可读、需要确认的配料表 ID 集合，下推到每一路的查询里。

### 4.4 横向扩展

- web、worker 都无状态，加实例就加吞吐；消息队列用共享订阅，消费者数不受分区数限制。
- 所有查询都以 `(account_domain, user_id)` 开头并命中索引；以后数据量大了按用户哈希分库分表，链路不用改。向量库按用户做分区键。
- 没有单点：没有 leader、没有 dispatcher、没有实例内定时器；巡检按分片租约分摊；锁和热 key 都按对象打散。

## 5. 领域模型与扩展点（DDD）

原则：**编排是通用的，变化的部分都是策略**。四个任务的处理代码只依赖领域里定义的抽象，从来不出现“如果是音频就……”这样的分支；要支持一种新数据、换一种分段方式、加一种记忆，都是**写一个实现类 + 注册**，不改编排、不改其他层。

### 5.1 限界上下文

| 上下文 | 层 | 管什么 | 和别人的关系 |
|---|---|---|---|
| 采集 capture | ODS | Item、Blob、写入校验 | 上游；写入后发 `ItemAccepted` |
| 观察 observation | DWD | Observation、Segment、各 kind 的清洗策略 | 消费 Item；发布 `SegmentCommitted`（revision 日志） |
| 记忆 memory | DWS + ADS | 记忆模型、记忆记录、上下文包的组合与召回 | 消费 revision 日志；对外提供上下文包 |
| 权限 access | 横切 | 权限组、配料表、读取判定 | 被观察、记忆两层调用，规则只写一份 |
| 社交图谱 graph | 横切 | 人物、归属、样本、身份比对、画像、代号渲染、合并 | 合并、订正后让受影响的原文重新生成；日叙事写成后更新出场人物的画像 |
| 生产编排 pipeline | — | T1–T4 的进程管理，只调用上面各上下文的接口 | 不含业务规则 |

### 5.2 聚合、值对象、领域事件

| 类型 | 有哪些 | 不变量（聚合自己保证） |
|---|---|---|
| 聚合根 | `Observation` | 一个写入方、一个 kind/subtype、`thread_id` 不变；尾部缓冲只存 Unit 引用；分档摘要只吸收不比该档更严的段 |
| 聚合根 | `Segment` | 生成后不可变；重新生成是新的 Segment 并标记替代关系；`revision` 写入后不改 |
| 聚合根 | `MemoryRecord` | 同一（类型, 工作单元）唯一；`built_revision` 只增不减；配料表 = 输入的组的并集 |
| 值对象 | `Unit`、`SegmentDraft`、`SegmentSource`、`Attachment`、`Understanding`、`WorkUnit`、`TimeRange`、`PermissionGroup`、`Label`（配料表）、`PersonCode` | 不可变（frozen dataclass） |
| 领域事件 | `ItemAccepted`、`SegmentCommitted`、`SegmentSuperseded`、`MemoryChanged`、`VisibilityTightened`、`PersonsMerged` | 先写库再发信号；`SegmentCommitted` 的持久化形式就是 revision 日志 |
| 仓储（接口在 domain，实现在 infrastructure） | `ObservationRepo`、`SegmentRepo`、`MemoryRepo`、`DirtyRepo`、`CursorRepo`、`LabelRepo` | 每个方法都带 `(account_domain, user_id)` |
| 端口（接口在 domain，实现在 infrastructure） | `Clock`、`Generator`（大模型）、`Embedder`、`Reranker`、`VectorIndex`、`TaskQueue`、`Locker` | 外部依赖全部走端口，mock 实现保留 |

接口放在 domain 是为了让 infrastructure 能显式实现它们（分层守护允许 infrastructure → domain，不允许 → application）；domain 里只有纯 Python 的抽象类和协议，不依赖框架和存储。

### 5.3 扩展点一览

| 想做什么 | 实现哪个抽象 | 在哪注册 | 不用改 |
|---|---|---|---|
| 让一种新数据进入观察层（如对话） | 一组观察策略，组成 `ObservationProfile` | `ProfileRegistry`，按 `kind/subtype` 选择器 | 编排、记忆层、接口 |
| 换某类数据的分段方式（如录音按话题切） | `SegmentationPolicy` | 在 Profile 里替换这一项 | 其余策略 |
| 换 Item 展开成单元的方式 | `UnitExtractor` | 同上 | 同上 |
| 换清洗、附件的生成方式 | `SegmentRenderer` | 同上 | 同上 |
| 换段的理解（模型、prompt） | `SegmentUnderstander` | 同上 | 同上 |
| 要不要按上下文认人、怎么认（现在所有规则包都不配） | `IdentityResolver`（可选，不配就不做） | 同上 | 同上；落到人物上由人物服务做 |
| 换 Segment → Observation 的构建方式（进度线、摘要怎么维护） | `ObservationBuilder` | 同上 | 同上 |
| 换默认归组 | `ThreadResolver` | 同上 | 同上 |
| 加一种记忆（客体记忆、键值记忆……） | `MemoryModel`（调模型的步骤在 `stages` 里声明） | `MemoryModelRegistry`；每个阶段在模型配置里配模型（[llm.md §2](llm.md#2-配置)） | 观察层、编排、`context:query` |
| 换某个阶段用的模型、思考强度 | — | 模型配置（`kristal.toml` 的 `[stages]`） | 代码 |
| 给某种记忆加一路召回（关键词、图……） | `RecallRoute` | 在该模型的 `routes()` 里返回（默认的 `recall` 各路 RRF 融合）；要整体换召回方式（如先用模型把问题拆成参数）就覆盖 `recall` | 其他记忆、上下文包 |
| 给某种记忆加专属接口 | — | `api/`、`application/`、`starter/web/controllers/` 下的 `memory/types/<类型>.py`，读取经 `MemoryReadService` | 权限、withheld、票据 |
| 换融合、精排 | `Fusion`、`Reranker` | 组合根配置 | 记忆模型 |
| 换存储、队列、模型供应商 | 对应的仓储或端口 | 组合根 `container.py` | domain、application |

### 5.4 观察层的策略（Item → Segment → Observation）

```python
class ThreadResolver(ABC):
    """没传 thread_id 时的默认归组。"""
    @abstractmethod
    def default_thread(self, item: ItemRecord) -> str: ...

class UnitExtractor(ABC):
    """Item → 时间轴上的最小单元（音频是一句转写，对话是一条消息）。"""
    @abstractmethod
    def extract(self, item: ItemRecord) -> list[Unit]: ...

class SegmentationPolicy(ABC):
    """在一条素材线的时间轴上切段：哪些单元组成闭合的段，哪些留在尾部等后续素材。"""
    @abstractmethod
    def plan(self, units: Sequence[Unit], tail: TailState, now: datetime) -> SegmentPlan: ...

    def affected(self, closed: Sequence[Segment], new_units: Sequence[Unit]) -> list[Segment]:
        """新单元会让哪些已闭合的段需要重切。默认：时间重叠或间隔小于 gap 的段。"""

class SegmentRenderer(ABC):
    """段草稿 → 通用的清洗结果：条目 entries（人物用代号）、纯文本 text、专属数据 data、多模态附件。确定性，不调模型。"""
    @abstractmethod
    def render(self, draft: SegmentDraft) -> RenderedSegment: ...

class SegmentUnderstander(ABC):
    """理解一段：标题、摘要、标签、场景、话题清单、情绪，客观描述，不针对任何记忆类型。通常调模型，经 Generator 端口。"""
    @abstractmethod
    def understand(self, seg: RenderedSegment, ctx: UnderstandContext) -> Understanding: ...

class IdentityResolver(ABC):
    """段内认人（可选）：这一段里身份没定的人，按上下文判断是已认识的谁、素材里怎么称呼他。只给判断。"""
    @abstractmethod
    def resolve(self, seg: RenderedSegment, ctx: IdentityContext) -> list[IdentityVerdict]: ...

class ObservationBuilder(ABC):
    """Segment → Observation：维护素材线的进度线和分档摘要，并给生成下一段提供上下文。"""
    @abstractmethod
    def absorb(self, state: ObservationState, seg: Segment) -> ObservationState: ...
    @abstractmethod
    def context_for(self, state: ObservationState, visibility: Visibility) -> str: ...

    def rebuild(self, segments: Sequence[Segment]) -> ObservationState:
        """从头重建（密级变严、段被替代时用）。默认逐段 absorb。"""

@dataclass(frozen=True)
class ObservationProfile:
    """一类数据的清洗规则包：这类数据从 Item 到 Observation 的全部策略。"""
    selector: str                      # 'media/recording.*'；可再按 source.origin 细分
    threads: ThreadResolver
    units: UnitExtractor
    segmentation: SegmentationPolicy
    renderer: SegmentRenderer
    understander: SegmentUnderstander
    builder: ObservationBuilder
    identities: IdentityResolver | None = None   # 不认人的素材（人机对话）不配
```

- **选择顺序**：subtype 专属 → 前缀 → kind 默认（concepts §4），直接复用 `domain/scopes.py` 的 `scope_matches`、`scope_specificity` 取最具体的一个；没有匹配的 Profile → 这类数据 `segmenting = skipped`。
- **派生**：Profile 是不可变的值对象，换一项用 `dataclasses.replace`。例：会议录音按话题切 = `replace(AUDIO, selector="media/recording.meeting", segmentation=TopicSegmentation())`。
- **编排只认 Profile**：T1 用 `threads`；T2 依次调 `units → segmentation → renderer →（identities）→ understander → builder`，提交、加锁、revision、事件都由编排做，策略里没有这些。

### 5.5 记忆层的抽象（Segment → 记忆 → 召回）

```python
class MemoryModel(ABC):
    """一种记忆类型（DWS）：revision 日志的一个消费者 + 一组召回路。只写这一类记忆特有的部分。"""

    memory_type: ClassVar[MemoryType]
    partition: ClassVar[Partition] = Partition.FULL      # 生产分区策略（concepts §6.5）
    params_model: ClassVar[type[BaseModel]]              # 组合规则里 params 的结构
    sources: ClassVar[tuple[str, ...]] = ("*/*",)        # 读哪些素材（kind/subtype 模式）：T3 只为这些段的变化标脏，gather 也按它过滤

    # ---- 生产 ----
    @abstractmethod
    def affected_units(self, changes: Sequence[SegmentChange]) -> set[WorkUnit]:
        """新增 / 作废的 Segment → 受影响的工作单元。纯计算，不调模型。"""
    @abstractmethod
    def gather(self, key: UserKey, unit: WorkUnit, repo: MemoryReadRepo) -> BuildInput:
        """读这个单元的全部输入。配料表按它算，所以模型看到的必须都在这里。"""
    @abstractmethod
    def generate(self, inp: BuildInput, gen: Generator) -> list[MemoryDraft]:
        """生成记忆草稿（正文只用人物代号）；输入为空时返回 []，表示删除。"""
    def parents(self, unit: WorkUnit) -> set[WorkUnit]:
        """重建后要标脏的上一级单元；默认没有。"""
        return set()

    # ---- 消费 ----
    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        """统一的召回入口（context:query 给所有类型同一种入参：问题、时间范围、条数、组合规则里的参数）。
        默认各路 routes() 召回后 RRF；要不要调模型把问题拆成参数、怎么融合，类型自己决定（覆盖它）。"""
    def routes(self) -> list[RecallRoute]:
        """默认 recall 用到的召回路；默认没有。人生叙事只有时间路。"""
        return []
    @abstractmethod
    def present(self, record: MemoryRecord) -> dict:
        """记忆 → 对外的 data 字段。"""

class RecallRoute(ABC):
    """一路召回：在 scope（可读的配料表 ID、排除的记忆 ID，权限已下推）里，返回按本路相关度排好的候选。"""
    name: ClassVar[str]
    @abstractmethod
    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]: ...

class Fusion(ABC):
    """多路结果 → 一个排名。默认 RRF。"""
    @abstractmethod
    def fuse(self, ranked: Mapping[str, list[Candidate]]) -> list[Candidate]: ...

class Reranker(ABC):
    """带问题时的精排，经端口调用精排模型。"""
    @abstractmethod
    def rerank(self, query: str, candidates: list[Candidate]) -> list[Candidate]: ...
```

通用的事情由 application 里的服务做，所有记忆类型共用，子类不碰：

| 服务 | 做什么 |
|---|---|
| `MemoryConsumeService`（T3） | 加锁 → 按游标取段 → 按 `consumes`（消费范围 + app 级路由）过滤 → `affected_units` → 批量标脏 → 推进游标 → 投递 T4（防抖） |
| `MemoryBuildService`（T4） | 加锁 → 读脏标记 → `gather` → 配料表 = 输入的组的并集 → `generate` → 条件写入记忆、来源、向量 → 发 `MemoryChanged` → 标脏 `parents` |
| `MemoryReadService`（`memory/read.py`） | 读记忆的共用部分：每个请求算一次权限（`ReadScope`：可读 / 需要确认的配料表、被指定条目挡住的记忆）→ 按 ID 读 → withheld（票据里存被挡住的记忆 ID 和发起的接口）→ 渲染人物、`sources`、`include_segments`；票据取回按 ID 读，不重跑查询 |
| `ContextAppService`（`context:query`） | 取组合规则 → `ReadScope` → 每种类型调 `model.recall(RecallQuery, 可读的配料表)` → 截断 → 同样的召回在需要确认的配料表里再跑一遍得到 withheld → 组装 |
| `LifeTimelineAppService`（人生叙事专属接口） | `:list`（keyset 翻页，withheld 按页的时间段统计）、`:get`（按 ID 或工作单元）、`:status`（记忆 + 待重写登记 + 素材线，一次批量查） |

**多种记忆类型并存时的约定**（2026-11-11 review）：
- 各类型互相隔离：游标、待重写登记、锁、去重键、`kristal_memories` 的行都带记忆类型；没有哪个任务同时持有两把锁，不会互相等待。
- T3 只为这种记忆读的素材（`sources`）的段变化登记；`ready` 只等它读的、还会给这个单元产出段的素材线闭合（人生叙事看尾部落在哪几天，§7）。
- T3 给每个单元单独选车道：单元里最新的段变化早于车道分界（默认 24 小时）就走批量车道。新类型上线从游标 0 补历史、或积压很久时，历史单元不会挤占实时车道。
- T4 等素材收完有上限（`PipelineConfig.ready_max_wait_hours`，默认 3 小时）：素材线卡住时照常生成，不无限推迟；一直开着的素材线（如全天录音）会先写一版，闭合后再更新。
  上限从**这一轮开始等**算起（第一次发现没收完时记进任务的 `_waiting_since`，重投时带着），但不早于上一版写成的时间：写好很久之后才来的变动（补传、订正归属、删原文）要老老实实等素材线闭合、新段归过事件，再写收完后的那一版并投画像，不会一来就被当成等满、写个不投画像的中间版就收工；消息重投带回的过期起点也不会让新一轮提前收工。“等素材”的日志写明在等什么（`MemoryModel.wait_reason`：还开着几条素材线，或归事件游标和这一天段的最大 revision）。
- “已是最新就跳过”只用于直接读段的单元；读下一级记忆的单元（月、年）、重新生成都不跳过。重新生成用单独的去重键，不会被同一单元已在排队的 T4 合并掉。
- 类型未注册时（滚动发布期间旧实例收到新类型的任务）T3、T4 什么都不做、不清登记，等新实例或巡检再处理。

| 概念 | 说明 |
|---|---|
| `WorkUnit` | 一个记忆类型内部的重建粒度，如 `day:2026-11-10`；同一单元的重建串行 |
| `BuildInput` | 模型的全部输入：主要素材 + 承接上下文，每项带来源，基类据此算配料表和 `sources` |
| `MemoryDraft` | 生成结果：正文（代号）、`data`、时间范围、来源 Segment 及每段对这条记忆的重要程度（由记忆模型判断，Segment 上没有这个字段）；`memory_id` 由（类型, 单元, 序号）确定，同一位置重建 ID 不变 |
| `VisibleLabels` | 一个请求的权限结果：可读的配料表 ID、需要确认的配料表 ID、被指定条目 `deny` / `once` 排除的记忆 ID |
| 通用召回路 | `VectorRoute`（所有记忆都有正文）、`RecentRoute`（按时间）由 application 实现，经 `VectorIndex`、`MemoryRepo` 端口查询，所有模型可复用 |

## 6. 观察层：通用切片与各类型策略

语音线是一个 `ObservationProfile`（`media/audio`），各策略如下；第一期全部 8 种标准类型的支持进度与暂缓的 21 种类型清单见 §6.6。

### 6.1 T1 `item.process`（编排，通用）

```
1. 版本检查：Item 当前 version ≠ 任务里的 version → 结束（旧版本的信号）
2. 重复检查（同版本的重复信号：巡检补发、消息重投）：segmenting 已是 done / failed → 结束；
   已是 running 且已归入素材线 → 不动 Item，只投递 T2（T2 的信号可能丢了）
3. 选 Profile：没有匹配的 → segmenting = skipped，结束
4. 判定密级：声明过的跳过（mock 结果都是 app）
5. 说话人映射（只在原文里有带 sender.id 的 participant 时；concepts §8.3）：加素材线锁 bind:{账号域}:{用户}:{observation_id}
   （拿不到 → LockBusy 退避重投；这时还没挂到素材线，重投会重新比对）→ PersonService.bind_speakers：
   读映射（Redis 缓存，读到就续期；没有就读 mem_speaker_bindings 并写回）→ domain/graph/bindings.decide
   → 有变化写回表和缓存；这条原文没带身份的句子按映射重算归属；
   身份变了的标签：素材线上之前的原文按最新映射重算归属（用户订正的不动），说话人真变了的原文交给 regenerate（同订正回刷，按原文防抖）
6. 归入 Observation：profile.threads.thread_of(item)（默认就是写入时补好的 thread_id）→ 按（账号域, 用户, 写入方, thread_id）upsert，ID 由这四项哈希确定
7. segmenting = running；投递 T2
```

段的身份怎么跟着变：T2 重建单元时说话人以归属表为准（`apply_attributions`）。其他人的话归属和原文里写的身份不一样（回填、沿用），
或原文里写着人物、归属表里没有（映射改成认不出 → 其他人），单元都带上 `corrected_speaker`，段的身份随之改变，
说话人变了的段才被替换；说话人没变的段重切后身份相同，保留不动、不调模型。

T1 除第 5 步外不加锁，写 Item 时**只更新分段状态和所属素材线两列**（`ItemRepo.set_segmenting`），条件是版本和分段状态都还是读出时的值：读出到写回之间别处改的字段（密级、T2 记的进度）不会被旧值盖掉，两张重复的 T1 也只有一张能推进。`failed` 只有显式的重新处理（`reprocess`，状态回到 `pending`）才会再做。

### 6.2 `AudioUnits`（UnitExtractor）

Unit 是所有 kind 共用的结构（清洗前的一条，字段和 [SegmentEntry](../data-model.md#segmententry) 对应，外加密级），各 kind 只决定怎么填。音频的取值：

| Unit 字段 | 音频的取值 |
|---|---|
| `item_id`、`item_version`、`seq` | 来源及本文件内递增单元序号（`0, 1, 2...`） |
| `locator` | `{ "time_ms": [...] }`：本文件内的毫秒区间（无 `time_ms` 时为空 `{}`，内部靠 `seq` 区分） |
| `at`、`end_at` | 绝对时间 = `occurred_at` + `time_ms` |
| `speaker` | 人物代号：先查归属表（用户订正过的以它为准），没有再按分段 `sender.person_id` → `participants[].person_id`；都没有、或给的代号不存在（T2 里按人物表核对一次）就是“其他人”（`domain/graph/directory.OTHERS`，不是代号、不进段的人物表）。`sender.name`、`sender.id` 不用来渲染。不做零样本识别 |
| `role` | `user` / `participant` |
| `content` | `[{ "type": "audio", "ref": 原音频引用, "time_ms": [...], "description": 分段文字 }]`（无 `ref` 时退回 `text` 块） |
| `visibility` | Item 的密级 |

没有 `transcript` 的音频返回空，T1 据此标 `skipped`；转写分段没有 `time_ms` 时整条 Item 当作一个 Unit。

### 6.3 T2 `observation.segment`（编排，通用）

```
加锁 obs:{observation_id}；profile = 这条 Observation 的 Profile
1. 收新素材：本素材线下 received_version < version 的 Item（新写入的、被覆盖的、被删除的墓碑）→ profile.units.extract（墓碑不展开，只用来找要作废的段）
2. 受影响的已闭合段：profile.segmentation.affected → 待作废，它们的 Unit 拉回工作集
3. 工作集 = 尾部缓冲里的 Unit + 新 Unit + 拉回的 Unit，按 at 排序
4. plan = profile.segmentation.plan(工作集, 尾部状态, now)
5. 按时间顺序处理每个草稿：
     rendered = profile.renderer.render(草稿)
     规则包配了 identities、且这一段里有身份没定的人：verdicts = profile.identities.resolve(rendered, …)
         → 人物服务照办（起名 / 并进已认识的人，§6.4）；失败不影响这一段生成
     und = profile.understander.understand(rendered, 上下文 = profile.builder.context_for(状态, 段的密级))
     提交事务（§3.2）→ 状态 = profile.builder.absorb(状态, 段)
6. 更新记号：收进来的 Item 置 received_version = version；没闭合的 Unit 写回尾部缓冲；
   单元全部进了闭合段的 Item 标 done，还有单元在缓冲里的保持 running。
   这条素材线上所有还是 running 的 Item 每次都一并核对（不只是这次新收的）：不在尾部缓冲里的就标 done；
   墓碑在同一个事务里物理删除（带版本条件：期间又被重新写入的不删）。进度只推进到 T2 读到的版本：
   提交时库里已经是更新的版本（T2 期间又被覆盖、删除）的保持 pending，交给下一次 T2 和巡检
7. 有新段 → 对每个已注册的记忆类型投递 T3；尾部非空 → 延迟投递 T2（max(尾部最后时间, 最后到达时间) + SILENCE）
```

**怎么保证不重复判定**：两个记号配合。

| 记号 | 存在哪 | 记什么 |
|---|---|---|
| `received_version` | 每条 Item | T2 已经收进素材线的版本；只有新写入、被覆盖的 Item 才会被再次收进来 |
| 尾部缓冲 `pending` | Observation | 已收进来、还没进闭合段的 Unit 引用（Item、版本、`locator`），不存正文 |

所以每个单元都有确定的去处：进了闭合段的有 `segment_sources` 记录，不会再收；在尾部的从缓冲取；只有新到或被覆盖的 Item 才重新展开。

**尾部什么时候闭合**：每次 T2 结束时如果尾部非空，就投一张延迟便签（消息队列的延迟投递）。便签到了，T2 用账本里存的“尾部最后时间”“最后到达时间”判断是否已静默满 SILENCE：满了就闭合；没满说明期间有新素材，那次写入触发的 T2 已经投了新的延迟便签，这张旧的直接结束。延迟便签丢了，巡检会补发（§3.4）。不依赖任何实例的内存计时。

**对话**（转写 `conversation/transcript.*` 已实现）：一个会话是一条 Item，续写时按消息 `id` 合并、版本 +1，每个版本一张 T1，过期版本的 T1 作废；T2 展开时一条消息是一个 Unit（locator `{"message_id"}`），整条重新展开、重新切段。段的身份按单元的**内容版本** `Unit.content_rev`（消息内容的摘要）算，不按原文版本：没变的消息切出来的段和原来的身份相同，直接保留、不重新理解；只有挨着新消息要接着长的段、内容被改的消息所在的段才作废重切。其他 kind 的 `content_rev` 为空，按原文版本算（覆盖即全部重来）。找回没变的原文的单元时按（原文, 位置）匹配，不看版本号。

### 6.4 语音线各策略

| 策略 | 实现 | 做法 |
|---|---|---|
| `ThreadResolver` | `ItemThread` | 直接用写入时补好的 `thread_id`：默认值在写入时按 kind 算好（`domain/capture/threads.py`，conversation / document / media / custom = `external_id`，event = `auto:<subtype>`），写入方能看到实际归入的 thread |
| `SegmentationPolicy` | `GapDurationSegmentation` | 硬切：相邻间隔 > GAP（5 分钟）；软切：累计 ≥ MAX（15 分钟）后在下一个“间隔 ≥ 2 秒或换说话人”处切；强切：≥ 1.5 × MAX；尾部闭合：`now − max(尾部最后 end_at, 尾部最后到达时间) ≥ SILENCE`（10 分钟）。都是 `【初值】`。密级不参与；很短的段照样成段；存量导入中间立即硬切 |
| `SegmentRenderer` | `TimelineRenderer(merge_speaker=True)`（通用，对话用 `merge_speaker=False`） | 条目：同一说话人连续的 Unit 合并成一条（连续同源 `audio` 块同步合并 `time_ms` 与 `description`）；纯文本 `text`：有说话人时每条一行 `[HH:MM:SS] {{p_3}}：文本`，无说话人时按顺序输出正文块与媒体块的 `[类型：description]`；不维护冗余的顶层 `attachments` 或 `data`；底层数据库用 `kristal_segments.data` 持久化段序号 `{"seq": n}`（零 DDL）。T2 从原始文件/视频派生的子图片 `Blob` 按 `(domain, user, owner_app_id, sha256)` 去重，并通过 `kristal_item_blobs` 绑定母 `item_id` 继承权限与删除生命周期 |
| `SegmentUnderstander` | `LlmUnderstander`（各 kind 共用） | 经 `Generator` 端口调模型（提示词 `domain/observation/understanding.py`，对所有素材通用）：输入纯文本（上限 40000 字）、素材说明（各层 `context` + 原文 `payload.title` / `context_info` 简要背景合并）、`context_for` 给的进展、人物表；输出标题、摘要（≤300 字）、标签，以及附加产出 `understanding`：场景、话题清单（最多 12 条，每条：一句话、方式、谁的事、篇幅、高影响领域、原话；用户自己的事和高影响的事一条不漏，[life-events.md](life-events.md)）、情绪。话题清单是归事件的原料，存在 `mem_segments.understanding`；存量用 `scripts/backfill_understanding.py` 只补这一列（不改段的身份和其他字段，不写 revision 日志）。`MockGenerator` 下：标题“kind/subtype HH:MM–HH:MM”、摘要取前两行、每行一个话题（最多 3 个） |
| `IdentityResolver`（可选）| `LlmIdentityResolver`（**现在语音线、转写线都不配**：服务不自己认人；实现保留，下面是配上时的做法；阶段 `observation.identify.<规则包>`）| **先认人、再理解**。只在这一段里有要认的人（服务自己建的、没确认过的；或确认过但还没有名字的，后者只补名字）时调一次模型（提示词 `domain/observation/identities.py`）：输入这一段的纯文本、这一段里的人、用户已经认识但这一段里还没出现的人（最近出现的前 30 个 `【初值】`，带名字、读音、其他叫法、关系、描述）；输出每个未知的人“是已认识的谁（`same_as`）、素材里怎么称呼他（`name`）、依据的原话”。模型的判断照办，代码只挡物理上不成立的（`guard`）：一人一个结论；不能判给已经在这一段里的人；两个人判成同一个人或同一个名字（读音相同也算）都不认。人物服务落地（`PersonService.apply_identities`）：`same_as` → 并进那个人；只有称呼 → 按字、按读音对上唯一一个已认识的人也并进去，否则起名并当成确定的（置信度 0.85 `【初值】`，来源仍是 `inferred`）。这种合并不是用户订正：归属不改成 `user`（靠重定向读到保留的人），听到的写法不进别名，读音对不上的才追加到 `spoken_names`，保留的人的名字、别名不动|
| `ObservationBuilder` | `TieredSummaryBuilder` | 密级从严到宽编号 0–3，段的密级取段内最严；v 档只吸收不比 v 严的段；`absorb` 更新所有 v ≤ s 的档；`context_for(s)` 给 s 档的进展：进度线 = 最近 8 段标题，最近进展 = 最后一段摘要（不调模型） |

理解、摘要、叙事三个模型阶段共用 `PersonCodec`：编码人物表，校验输出里的代号都在输入里，把漏出的名字换回代号（[concepts §6.6](../concepts.md#66-人物代号)）。

### 6.5 变化处理

| 变化 | 处理 |
|---|---|
| Item 被覆盖 | T1 → T2：来自旧版本的段作废，按新版本重新切 |
| Item 被删除 | 还没归入素材线的（没有 `observation_id`）直接物理删除（带版本和“仍未归入”的条件，和 T1 并发时重读重试）。已归入的按“覆盖成空”处理：打墓碑（`deleted_ms`、`version + 1`、`segmenting = pending`、清空 `payload`，并把 `external_id` 改为 `~deleted:<item_id>` 立即释放 `uk_external`）→ 立即删归属和不再被引用的文件 → 按素材线合并投递 T2。T2 不展开墓碑，用到它的段作废、其余单元拉回重切，提交时同一事务物理删除墓碑；墓碑不算“新到达”，录音早已结束时重切出的尾段不再等静默期；T2 连续失败触发 `on_poison` 时墓碑保持 `pending`（不标 `failed`），等巡检或 `flush` 恢复后继续撤回。墓碑对所有读取不可见（仓储默认过滤），删后立即用同一 `external_id` 再写时直接按全新数据插入，和旧墓碑在后台的撤回互不干扰 |
| Item 密级变严 | **同步**沿血缘把新的组并进下游配料表（来自它的段、引用这些段的记忆），只改 `label_id`；再把这条原文的 `received_version` 置 0、重新投递 T1，T2 作废重切、`builder.rebuild` 重建分档摘要。参考过摘要的后续段不用并：分档摘要保证段只参考不比自己严的内容，而同一写入方同一类数据“更严的组能读 ⇒ 更宽的组也能读” |
| Item 密级变宽 | 配料表暂时不动（最多少给一些人），同样重新生成；段的身份包含配料表（§9.1），新段替代旧段，下游按 revision 正常更新 |
| 订正归属（分离、改给别人）| 归属表改掉并标 `source=user`；受影响的原文按原文防抖重新投 T1（2 分钟 `【初值】` 内多次订正只重做一次）。T2 展开时按归属表填说话人，**只有说话人真的变了的段**才会换成新段（单元的身份里带订正过的说话人），其余段原样保留 |
| 合并人物 | 源的归属改给目标；只重写“当时写错了”的段：两人同时出现过的段（被写成了两个人）；合并进用户本人时是源出现过的全部段。各自单独出现的段不重写，读取时渲染成同一个名字 |
| 人物改名、改描述、改关系 | 不重新生成，读取时渲染 |

### 6.6 标准类型进度与待开放清单

#### （1）第一期公开的 8 种标准 `kind/subtype` 全链路进度表

| 批次 | `kind/subtype` | Item 写入校验 | T2 `Segment` 切段与多模态转译 | 记忆切面消费接入 | 当前状态与说明 |
|---|---|---|---|---|---|
| **批次 1** | `conversation/transcript.ambient` | ✅ 已完成（含内联多模态自动转 `Blob`） | ✅ 已完成（`transcript_profile`，过滤 `system/tool`、连续同说话人合并、可选内嵌媒体上下文描述） | ✅ `life_timeline`、`social_graph`、`ExternalMemoryModel` | **批次 1 已闭环**（JEV 打标留后续统一阶段） |
| **批次 1** | `conversation/agent.session` | ✅ 已完成（支持主会话 QA、工具轮保真、内联 Base64/`Path` 自动落 `Blob`） | ✅ 已完成（`agent_session_profile`，60条+3万字双阈值且按完整 QA 边界切段、结合对话上下文自动补齐媒体 `description`） | ✅ `social_graph`（默认）、可选外部记忆 | **批次 1 已闭环**（JEV 准入过滤记 TODO） |
| **批次 2** | `document/note` | ✅ 已完成（支持 `content` 快捷写入与内联多模态落 `Blob`） | ✅ 已完成（`note_profile`，按 `ContentBlock` 边界立即闭合切段 + 上下文多模态描述/退化） | ⏸ 仅至 `Segment` 层（JEV 准入留后续阶段） | **批次 2 已闭环** |
| **批次 2** | `document/doc` | ✅ 已完成（同上，支持 `title`/`author`/`url`/`attachments`） | ✅ 已完成（`doc_profile`，复用按 `ContentBlock` 切段、保护代码块与表格、单条无 `speaker` `entries`） | ⏸ 仅至 `Segment` 层（JEV 准入留后续阶段） | **批次 2 已闭环** |
| **P1（媒体类）** | `media/image` | ✅ 已完成（单图 `ref`/内联 `data` 与组图 `files`，≤20 MiB 前置校验） | ✅ 已完成（`image_profile`，支持自带 `description` 直通或 `SimpleMultimodalAnalyzer` 并发看图，无说话人单条 `entries`，写入即闭合） | ⏸ 仅至 `Segment` 层 | **P1 已闭环**（空壳零有效文本不产垃圾段） |
| **P1（媒体类）** | `media/audio` | ✅ 已完成（支持自带 `transcript` 或裸音频内联/流式写入） | ✅ 已完成（`audio_profile`，自带 `transcript` 直通，无标签标 `unknown`；裸音频由 `[asr]` 说话人分离模型产出 `spk1/spk2` + `time_ms` 轮次，保留 `silence=600s` 闭合） | ✅ `life_timeline`、`social_graph` | **P1 已闭环**（见下方跨分片 `spk` 对齐 TODO） |
| **P1（媒体类）** | `media/video` | ✅ 已完成（支持自带 `script` 分镜剧本或裸视频流式写入） | ✅ 已完成（`video_profile`，自带 `script` 直通或 `SimpleMultimodalAnalyzer` 分镜理解，按时间/字数逻辑切段，写入即闭合） | ⏸ 仅至 `Segment` 层 | **P1 已闭环**（大视频支持 `ffmpeg` 分窗降采样；失败标 `failed` 不造 `[视频]` 空壳段） |
| **P2（文件类）** | `media/file` | ✅ 已完成（`file_formats.py` 前置白名单与魔数校验，拦截 `.zip/.exe` 等不支持格式报 `42201`） | ✅ 已完成（`file_profile`：`XbergFileUnpacker` 前置将 PDF/Office/表格/HTML/代码/图音视频统一解包为有序 `ContentBlock[]` + 页码 `pages` 坐标并去噪抠图存派生 `Blob`，后置与 `document/doc` 共用 `blocks.py` 管线） | ⏸ 仅至 `Segment` 层 | **P2 已闭环（第一期 8/8 标准类型全量打通）** |

#### （2）暂缓开放的 21 种细分 `kind/subtype`（内部演进 TODO）

以下类型暂不出现在 `catalog.json` 与 `GET /v1/types` 中（未开放前提交返回 `422 schema_invalid`），待第一期 8 种基础类型跑通并有明确业务需求后再按批开放：

| `kind` | 暂缓的 `subtype` 清单（共 21 种） | 演进定位 |
|---|---|---|
| `conversation`（4 种） | `transcript.meeting`、`transcript.call`、`chat.im`、`support.ticket` | 会议/通话专用转写、人与人 IM 聊天、客服工单 |
| `media`（6 种） | `recording.ambient`、`recording.meeting`、`recording.call`、`photo`、`screen.screenshot`、`screen.video` | 细分录音场景、生活相册与高频截屏/录屏去重降频 |
| `document`（5 种） | `web.clip`、`web.article`、`paper`、`web.video_page`、`web.chat` | 浏览器剪藏、网页阅读、学术论文与网页对话 |
| `event`（6 种） | `health.heart_rate`、`health.blood_pressure`、`health.workout`、`health.sleep`、`app.usage`、`location.visit` | 穿戴设备体征、运动睡眠、屏幕使用与位置驻留聚合 |

#### （3）观察层已知演进待办（TODO）

- **跨音频分片 / 跨长录音分窗的说话人分离代号（`spk1`、`spk2`）一致性对齐**：当前单次 `[asr]` 调用内部按声纹聚类输出一致的 `spk1`、`spk2`；但若同一场长录音被客户端拆成多个 `Item` 分片（共用 `thread_id`）上传，或单文件超 5 分钟在服务端分窗调用同步 ASR，第 1 段的 `spk1` 与第 2 段的 `spk1` 属于各自局部聚类，不保证指向同一自然人（当前渲染器已严格禁止跨 `Item` 与跨窗口把同名 `spk1` 误合并为单条 `entry`）。后续可通过声纹 Embedding 跨分片聚类对齐或接入整场异步长音频分离任务统一代号。
- **JEV 切面准入打标与新来源记忆扩围**：`[jev]` 决策端口已就绪，第一期 8 种标准类型的 `Segment` 生产已全部打通，后续统一设计各记忆切面的信噪比过滤问题集与阈值。

### 6.7 观察层双管线架构与扩展开发规范

为保持观察层代码清晰、单一职责明确且零重复管线，所有观察层数据源严格收敛为**两条标准管线**，后续新增来源或增强解析/理解能力必须遵守以下规范：

```text
1. 轮次时间线管线（Turn Pipeline，有说话人 + 有未闭合静默期）：
   conversation/transcript.ambient · conversation/agent.session · media/audio
   ──► Unit(speaker, role, time_ms) ──► GapDuration / MessageCount 切段 ──► TimelineRenderer（多条带 speaker 的 entries）

2. 统一块级管线（Unified ContentBlock[] Pipeline，无说话人 + 写入即闭合 silence=0）：
   document/note · document/doc     ──► 直接读取 payload.content / attachments ──┐
   media/image                      ──► 前置归一化为 image ContentBlock[]      ──┼─► 有序 UnpackedBlock[]
   media/video                      ──► 前置归一化为 video ContentBlock[]      ──┤       │
   media/file（PDF/Office/代码/媒体）──► FileUnpacker (xberg) 前置解包 + 抠图   ──┘       ▼
                                                                           blocks.py（UnifiedBlockExtractor 多模态充实展开
                                                                           → ContentBlockSegmentation → ContentBlockRenderer）
```

**模块职责与扩展边界（违反即打回）**：

| 演进需求 | 应该改哪里 | 严禁做什么 |
|---|---|---|
| **支持一种新的文件格式**（如新文档后缀） | 1. 在 `domain/capture/file_formats.py` 登记扩展名/MIME 白名单与魔数校验；<br>2. 在 `infrastructure/observation/file_unpacker.py` 将其拆解为标准 `UnpackedBlock[]`（`text` / `image` / `audio` / `video`） | 严禁新增独立的文件切段器或文件渲染器，后置一律走 `blocks.py` |
| **升级某种模态的理解算法**（如视频抽关键帧做图文精加工、换新 ASR 引擎） | 实现 `domain/ports.py` 的 `MediaAnalyzer`（利用 `put_derived_blob` 存派生图并在 `MediaClip.blocks` 中返回图文块序列），在 `infrastructure/llm/` 注册路由 | 严禁在 `application/pipeline/`（T1/T2）里写 `if item.kind == ...` 分支 |
| **新增一种非对话类 `kind/subtype`** | 继承 `UnifiedBlockExtractor` 实现 `raw_blocks()`，复用 `ContentBlockSegmentation` 与 `ContentBlockRenderer` 在 `ProfileRegistry` 注册 | 严禁复制粘贴切段或 Markdown 表格/代码围栏拆分逻辑 |
| **调整必填模型范围** | 修改 `infrastructure/llm/preflight.py` 的 `REQUIRED_MODEL_MODULES` 并同步 `kristal.toml.template` 的 `[* REQUIRED]` 分区 | 严禁静默跨模块乱降级（如已配 `[asr]` 报错时不得偷偷降级去调视觉 MLLM） |
| **处理损坏或空文件** | 独立 `media/*` 解包或理解后若 **0 有效文本且 0 有效描述块**，统一返回空单元由 T2 标记 `segmenting = failed` 并发 `processing.failed` | 严禁为无正文的独立媒体/文件生成只含 `[图片]`/`[视频]`/`[文件]` 的空壳垃圾 `Segment` |

## 7. 记忆层：人生叙事 `LifeTimelineModel`

| 方法 | 做法 |
|---|---|
| `affected_units` | 新段 → 开始时间在这一段的时区（`utc_offset`）下的那一天；被替代的段 → 它原来所在的那一天 |
| `gather` | `day`：挂在这一天的全部未作废的段（`MemoryReader.segments_on_day`，按 `Segment.local_day` 取，见下方“用户的哪一天”；原文合计上限 100000 字，超出的段只给标题和概括）+ 前一个有内容那天（同样按 `local_day`）最多 12 段的标题和概括（只用来承接）。`month` / `year`：子节点。人物表：段里的代号 + 显示名线索 + `PersonDirectory` 的卡片 |
| `ready` | `day`：还有这种记忆读的素材线会给这一天产出段（尾部没闭合，且 `tail_days` 含这一天）就先不写；第二天的录音、不读的素材不挡。`month` / `year` 随时 |
| `profile_material` | 和 `gather` 取同一天的段：本人按 `local_day`；配角按人物索引在 `any_zone_window(day)`（+14:00 这天开始到 −12:00 这天结束）里找，再按 `local_day` 精确筛 |
| `generate` | `day`：模型按叙事原则（concepts §6.4、[life-timeline.md](life-timeline.md)）写当天的章节、标题、情绪、主题、小确幸，挑 highlights，并给每一段打“对人生叙事的重要程度”（0–1，写进 `memory_sources`）；`heat` 归一到 0–1（见 [life-timeline.md](life-timeline.md)）。`month` / `year`：模型由子节点提炼；`heat` = Σ 子节点 heat，来源 = 子节点来源的并集。素材为空 → `[]`（删除） |
| `parents` | `day:2026-11-10` → `month:2026-11` → `year:2026` |
| `routes` | `TimelineRoute`：按时间范围和层级（`level`）取节点、按时间从近到远排名。向量路是通用的，等向量索引接入后由 application 统一加上 |
| `present` | `LifeTimelineData`：`level`、`period`、`title`、`mood`、`themes`、`moments`（文字渲染成当前名字）、`heat`、`highlights`、`logline`、`portrait`、`beats`、`children`（下一级的目录，日没有） |
| 防抖 | T3 标脏后延迟 1800 秒（30 分钟）`【初值】` 投递 T4；上卷到月、年也走同样的防抖 |

**用户的哪一天**（[concepts · 时间和时区](../concepts.md#时间和时区)）：

| 环节 | 做法 |
|---|---|
| 单元的时区 | 展开时定：音频的每句话用文件 `occurred_at` 的偏移；会话的每条消息用它自己 `at` 的偏移（存量的 `Z` 消息用会话的偏移，再没有按 `+08:00`） |
| 段的时区 | `utc_offset` = 开头那个单元的偏移；`local_day` = 开始时间在这个偏移下的日期，T2 提交时写进 `mem_segments.local_day`（`idx_user_day`） |
| 按天取段 | `SegmentRepo.on_day` 按 `local_day` 一次查出；`local_day` 为空的存量行（加列之前写的）按开始时间在 `any_zone_window` 里找、再逐段算日期，`scripts/backfill_local_day.py` 回填后这一支查不到行 |
| 素材线挡哪天 | T2 收尾时把尾部缓冲里的单元落在哪几天写进 `mem_observations.tail_days`；`Observation.is_open_on(day)` = 尾部非空且含这一天。为空（加列之前写的行）当作哪天都可能，下一次 T2 就补上 |
| 用户现在的时区 | `PipelineRuntime.user_offset` = 最近一段的 `utc_offset`（`SegmentRepo.latest_offset`，只取这一列），没有段时 `+08:00`。用在：带问题的检索规划里的“今天”（`RecallQuery.utc_offset`）、画像只重新蒸馏时的“今天”、画像判断“出现过几天” |
| 服务写出的时间 | 一律 UTC，只是写法，不参与算日期 |

## 8. 上下文包：多路召回 → RRF → 精排

```
POST /v1/context:query（ContextAppService，经 MemoryReadService 读）
1. 取组合规则（Profile 里的 recipe，或平台默认 {}）
2. 定类型：请求的 memory_types → 规则的 memory_types → MemoryModelRegistry 里的全部类型；
   每种类型的 limit、params 取规则 types 里的配置，没配用模型默认值，按 model.params_model 校验（请求里不按类型覆盖）
3. 权限：这个用户的全部权限组判一次 → ReadScope（VisibleLabels + 被指定条目 deny / once 挡住的记忆）
4. 对每种类型：
     model.recall(RecallQuery(问题, 时间范围, limit, params), 可读的配料表)   ← 类型内部：各路召回 + RRF（k = 60 【初值】）
     截到 limit → 一个 ContextSection；同样的 recall 在“需要确认”的配料表里再跑一遍 → 这一类的 complete、withheld
5. 按类型顺序组成 sections；各类的 withheld 按数据类别合并成外层 withheld，票据里存被挡住的记忆 ID；
   include_segments 时批量取引用到的 Segment
6. 批量渲染人物代号 → 组装 ContextPackage；写审计 context.query

POST /v1/tickets/{id}:read（记忆类票据，read_kind = memory）
   按票据里的记忆 ID 读 → 按发起的接口（extra.source）输出成同一个形状；不重跑原来的查询
```

**带 `query` 时**（proposal 2026-11-12 §6）：

```
各类型并行：
  model.plan(q, store)        人生叙事：deepseek-flash 看问题、今天（用户现在所在时区的日期）、对话、人物表、近 3 年年叙事（目录 + 正文）
                              → {periods, keywords, levels}；失败 / 超时（阶段 timeout 10s、不重试）→ 组合规则的参数
  model.recall(q+plan, 可读)  人生叙事：精确路（周期 → 工作单元，idx_user_unit）+ 语义路（关键词 → qwen3-embedding
                              → Milvus，块级命中按记忆聚合）→ RRF；两路都空 → 时间路
  同一份参数 recall(需要确认的配料表) → withheld
所有候选（每类最多 50 条）一起精排（qwen3.7-text-rerank，2s）→ 每类取前 limit，组内按分数，Memory.score
精排失败 → 各类型 RRF 的顺序，不带 score
规划失败 → 时间路 + 语义路（用问题原文检索）RRF，再照常精排
```

| 环节 | 说明 |
|---|---|
| RRF | `score(d) = Σ 1 / (k + rank_r(d))`，不依赖各路分数的量纲，新增一路不用调权重；保留第一个非空的 `hint`（语义命中的块号），精排时用那一块的文本 |
| 权限 | 时间路的查询带可读的配料表 ID（下推）；精确路按工作单元取、语义路在 Milvus 里按配料表过滤，**命中后一律按 MySQL 的记录和配料表重新判定**（`ReadScope.classify`），索引里的配料表滞后也不会多给 |
| withheld | 和召回同样的参数，只在“需要确认”的配料表里召回，汇总数量和来源原文 ID，不取正文；规划只做一次 |
| 向量索引 | 任务 `memory.index`（`application/memory/index.py`）：T4 写入 / 更新 / 删除、`relabel` 后投递，只带 memory_id，执行时读最新记录 → 切块（`MemoryModel.chunks`：人生叙事是标题块 + 正文段落）→ 向量化 → `VectorIndex.replace`（先 upsert 再删多出来的块）；记录不在就删块。注销时按用户删。存量用 `scripts/index_memories.py` 补 |
| 集合 | `kristal_life_timeline`：partition key = 哈希(账号域, 用户)，1024 维 COSINE + HNSW，不存正文（`storage/milvus_index.py`） |

## 9. 存储

表结构以 [`schema.sql`](../../src/kristal/infrastructure/storage/mysql/schema.sql) 为准，设计说明见 [storage.md](storage.md)。和生产链路有关的要点：

| 表 | 要点 |
|---|---|
| `kristal_items`（生产链路用到的列） | `thread_id`、`observation_id`、`segmenting_status`、`received_version`；`shard` + `touched_ms` 给巡检 |
| `kristal_observations` | ID 由（账号域, 用户, 写入方, `thread_id`）哈希确定，并发 upsert 结果相同；`state` 分档摘要、`pending` 尾部缓冲的 Unit 引用（不存正文）、`tail_days` 尾部单元落在用户的哪几天（§7“用户的哪一天”） |
| `kristal_segments` | `segment_key` = 哈希（素材线、**配料表**、组成它的 Unit 引用）：重复提交 `INSERT IGNORE` 幂等；同样的 Unit 密级变了就是另一个段。`local_day` 这一段算用户的哪一天，叙事按它取段（`idx_user_day`）。`understanding`（2026-11-17 加）是理解的附加产出（场景、话题清单、情绪），唯一允许就地更新的列（存量回填）；没有这一列时代码读写都跳过 |
| `kristal_segment_log` | revision 日志：每次提交一行 `add`（新段）或 `remove`（作废），带段的开始时间、时区、素材类型（`kind`、`subtype`）和写入方（`owner_app_id`）：记忆类型按部署级的消费范围和 app 级路由（`MemoryModel.consumes`，[concepts §6.3](../concepts.md#63-记忆层按类型垂直建模)）跳过无关的变化，不必读段；还带段的配料表（`label_id`），按配料表划分单元的外部记忆类型据此定单元。密级变严、段换了配料表时记一对 remove（旧配料表）+ add（新配料表）。消费者按 revision 读，作废也看得到（只看 `segments.revision` 看不到作废） |
| `kristal_user_revisions` | 每个用户最新的 revision；T2 提交时 `SELECT … FOR UPDATE` 行锁分配，提交顺序 = revision 顺序 |
| `kristal_segment_sources` | 段 → 原文（血缘）；按原文反查段（覆盖、密级变化、删除前计数） |
| `kristal_consumer_cursors` | 每个记忆类型一个游标，条件更新只前进 |
| `kristal_permission_labels` | 配料表：`label_id` 由（用户, 排好序的权限组键）哈希确定，`INSERT IGNORE` |
| `kristal_memories` / `kristal_memory_sources` / `kristal_memory_dirty` | 所有记忆类型共用；`level` 是类型自定义的过滤维度（人生叙事是层级）；写入在事务里锁行比较 `built_revision` |

| `kristal_persons` / `kristal_person_profiles` / `kristal_person_samples` / `kristal_person_relations` / `kristal_attributions` / `kristal_segment_persons` | 人物（[storage.md §2](storage.md#2-表)）：`kristal_attributions` 是“谁说了哪句话”的唯一事实来源，T2 展开原文时按它填说话人；`kristal_segment_persons` 是段的人物索引，合并、订正后按人找要重写的段 |

### 9.2 Redis（经 `Redis.key()` 加前缀，都带 TTL）

| 用途 | key | TTL `【初值】` |
|---|---|---|
| 任务去重 | `task:{去重键}` | 10 分钟 |
| 对象锁、巡检分片租约 | `lock:{锁键}`、`lock:sweep:{分片}` | 5 分钟 / 1 分钟；值是随机 token，Lua 比对后释放、续期；分片租约查完不释放、到期让出（§3.4） |
| 失败计数 | `count:fail:{去重键}` | 1 天 |
| 令牌、nonce、票据 | `token:*`、`nonce:*`、`ticket:*`（含按用户、按读取的索引集合） | 随各自有效期 |

模型限速目前靠每进程并发上限 + 429 退避后延迟重投任务（[llm.md](llm.md)），集群级令牌桶等真实流量再加。

### 9.3 Milvus

集合 `memories`（经 `Milvus.collection()` 加前缀）：`memory_id`、`memory_type`、`label_id`、向量；用户做分区键。检索时过滤条件由封装层拼上用户、类型、可读配料表，调用方拿不到裸表达式。当前只有 `VectorIndex` 端口和返回空的实现。

## 10. 代码结构

```
domain/
  ports.py                    Clock、IdGen、Task / TaskQueue / Dedup / Locker / Counter、PromptSpec / Generator、VectorIndex
  timeutil.py / sharding.py   时间与用户时区；用户分片
  access/labels.py            PermissionGroup、Label、judge_group、VisibleLabels
  capture/threads.py          thread_id 默认值和一致性规则
  */repositories.py           各子域的仓储接口（capture、access、platform、observation、memory）
  graph/                      persons（人物、样本、归属）、profile（画像的维度登记）、repositories（PersonRepo）、
                              directory（PersonDirectory 端口、PersonCodec 长短代号）、reassign（订正的纯规则）、
                              identify + identifiers（身份比对的策略）、identify_prompts、profile_prompts
  writing.py                  去 AI 味的清单（人生叙事和人物画像共用）
  observation/                model（Unit、Segment、Observation…）、strategies、profiles、understanding（提示词）、
                              kinds/common.py（通用策略）、kinds/audio.py（只有 AudioUnits）
  memory/                     model、base（MemoryModel、RecallRoute、RRF）、registry、recipes、
                              types/life_timeline.py + life_timeline_prompts.py
application/
  pipeline/                   tasks.py（Dispatcher）、item_flow.py（T1）、segmentation.py（T2）、runtime.py（PipelineRuntime）、
                              sweeper.py（巡检）
  memory/                     consume.py（T3）、build.py（T4）、reader.py、read.py（读记忆的共用部分）、
                              context.py（上下文包）、types/life_timeline.py（人生叙事专属接口）
  graph/                      service.py（PersonService：人物的全部能力）、persons.py / identity.py（接口用例）、
                              recognition.py（身份比对、外貌描述）、profiles.py（画像的生产）、tasks.py（三个人物任务）
  container.py                组合根：注册 Profile 和 MemoryModel；内存运行时
infrastructure/
  memory/                     全部仓储和任务端口的内存实现（单测、本地联调）；graph.py 人物
  graph/media.py              截片段（ffmpeg）、样本小文件存文件存储
  storage/mysql/、redis_kv.py、oss_blobs.py   共享存储实现
  tasks/local.py、tasks/redis.py LocalTaskQueue（假时钟 / 后台线程，可按池分线程）、RedisTaskQueue（Redis Streams：池 × 车道四个队列 + 延迟）
  llm/openai_compat.py、router.py、mock.py  生成模型（按阶段选模型，配置在 kristal.toml）
starter/runtime.py            按配置推出部署档位并组装运行时（web、worker、库共用）
starter/worker.py             kristal worker
```

测试说明见 [testing.md](testing.md)。

## 11. 待定


- GAP、MAX、SILENCE、防抖、车道阈值、锁 TTL、巡检间隔的初值，等真实数据调整。
- **TODO（`ObservationProfile` 按 `kind/subtype + source.origin` 路由）**：在 `ObservationProfile` 与 `ProfileRegistry.select` 中补充显式的 `origins` 选择器或同 `selector` 下的优先级 `priority`，使同一种 `kind/subtype`（如 `conversation/agent.session` 下来自通用聊天助手与来自 `codex` / `claude_code` 编程助手的会话）可挂载不同的清洗与切段策略，而不受同分注册顺序影响。
- 尾部闭合要不要给调用方一个“这段录音结束了”的显式信号。
- 自动聚类（同一个声音、同一张脸跨素材归成一组）和服务主动提出的待确认问题。
- 集群级的模型限速（现在是每进程的并发上限）。
