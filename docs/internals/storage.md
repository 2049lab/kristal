# 存储：仓储、表结构、并发写入

管服务的业务数据放在哪、怎么保证多副本下写入正确。代码：`domain/*/repositories.py`（接口）、`infrastructure/memory/`（内存实现）、`infrastructure/storage/`（SQL、Redis、S3、本地目录的实现）、`starter/runtime.py`（按配置组装）；表结构：[`infrastructure/storage/mysql/schema.sql`](../../src/kristal/infrastructure/storage/mysql/schema.sql)。

## 1. 运行方式

配了哪个基建就用哪个，没配的用默认；部署档位由配置推出（[infrastructure.md](infrastructure.md)）。

| 档位 | 业务数据 | 令牌 / nonce / 票据 | 任务去重 / 锁 / 计数 | 文件内容 | 记忆向量 | 进程数 |
|---|---|---|---|---|---|---|
| 内存（`KRISTAL_STORAGE=memory`） | 进程内 | 进程内 | 进程内 | 进程内 | 进程内 | 1（单测、演示） |
| 单机（没配 Redis） | SQLite 文件，或配了的 MySQL | 数据库 | 进程内 | 配了 S3 用 S3，否则本地目录 | 配了 Milvus 用 Milvus，否则数据库表 | 1（单实例租约保证） |
| 多实例（配了 Redis） | MySQL | Redis（都带 TTL） | Redis | S3（必须） | 配了 Milvus 用 Milvus，否则数据库表 | 任意 |

SQL 仓储只有一份，用 MySQL 方言写；SQLite 上经 `clients/sqlite.py` 翻译后原样运行。启动时自动建表
（`CREATE TABLE IF NOT EXISTS`，`KRISTAL_DB_AUTO_SCHEMA`），SQLite 的表结构由 `schema.sql` 推出。

人物（社交图谱）和其他业务数据一样存在同一个库里。web 和 worker 看到的是同一份，所以 worker 生成的段和叙事里配角有名字；
记忆层只通过只读端口 `PersonDirectory` 拿人物卡片和画像，不直接碰人物的存储。身份比对单是几分钟的临时状态：
多实例在 Redis（24 小时），单机在进程内；样本的小文件在文件存储。同一个场景（`thread_id`）里每个 `key` 认成了谁在
Redis 的哈希 `scene:{账号域}:{用户}:{thread_id}` 里（字段是 `模态:key`，7 天过期），注销用户时一并删掉。

服务只依赖仓储接口；内存实现读写都复制对象，和共享存储一样必须显式保存，单测能发现漏存。

## 2. 表

| 分组 | 表 | 说明 |
|---|---|---|
| 平台 | `apps`、`app_keys`、`app_profiles`、`definitions` | 类型和 origin 共用 `definitions`（`def_type` 区分） |
| 观测 | `changes`、`audits` | 变更按接收方 app 扇出存，每行自增 `seq`；审计按（账号域, 用户, seq）翻页 |
| 采集 | `items`、`item_blobs`、`blobs`、`deletions` | `items.deleted_ms` 非空是删除墓碑（已入素材线的原文被删除、等 T2 作废重切，T2 提交时物理删除）：打墓碑时同时把 `external_id` 改为 `~deleted:<item_id>` 立即让出 `uk_external`；仓储的读取方法默认过滤墓碑，只有 T1/T2 的调谐查询（及 `get(..., with_deleted=True)`）能看到；库里还没有这一列时不启用墓碑，已入素材线的原文删除返回 409（改表之前代码就能上线）。`item_blobs` 记录 Item 引用了哪些文件（读文件时找引用它的原文、删除时清理不再被引用的文件）；`blobs.external_key` 是登记的外部对象的 key（`:register`），有值时读文件用它、删除时**不删这个对象**，`sha256` 为空串 |
| 权限 | `permissions` | 票据、令牌、nonce：多实例在 Redis，单机在 `tokens`、`tickets`、`nonces` 三张表 |
| 观察层 | `observations`、`segments`、`segment_sources`、`segment_log`、`user_revisions`、`permission_labels` | 见 [pipeline.md §9](pipeline.md#9-存储) |
| 记忆层 | `memories`、`memory_versions`、`memory_sources`、`memory_dirty`、`consumer_cursors` | 所有记忆类型共用；`memories` 是最新一版，`memory_versions` 是逐版历史（同一事务写入） |
| 人生事件 | `life_events`（身份、状态、`status_log`、事件时间、关注度、合并去向、version）、`life_event_entries`（一段对一个事件一条，主键 `(segment_id, event_id)`，段作废整体删）、`life_event_links`（关系，`link_key` 唯一，`origin` 记哪次归事件 / 整理发现的，`since_day` 证据日期）、`life_event_loose`（候补话题）、`life_event_chapters`（叙事章节 ↔ 事件，章节重写整体替换）、`life_event_state`（上次整理） | 只有人生叙事用；写入方只有归事件和整理，持同一把用户锁。事件的梗概、叙事是普通记忆（单元 `event:<id>`、`story:<id>`），在 `memories` 里 |
| 社交图谱记忆 | `social_clues`、`social_graph_state` | 一段对一个角色一条完整线索；提取进度与整理时间在 `social_graph_state` |
| 加密密钥 | `user_keys` | 启用字段级加密时每个 `(account_domain, user_id)` 一把 256-bit 数据密钥（经主密钥包裹后存储），用户注销时物理删除 |
| 人物 | `persons`、`person_profiles`、`person_samples`、`person_relations`、`attributions`、`segment_persons`、`speaker_bindings` | 见下 |

**人物的六张表**：

| 表 | 放什么 | 要点 |
|---|---|---|
| `persons` | 一个人物：身份、外貌、声音、画像（JSON）| `me_key` 保证每个用户只有一个本人（并发创建靠唯一键）；`merged_into` 是合并后的重定向，只有一跳；`profile_version` 做画像的条件更新；`spoken_names` 是名字的其他写法（JSON 数组） |
| `person_profiles` | 画像快照，每人每天一份 | 只有这天画像更新过才有（没材料的日子没有，按日期取时用不晚于它的最新一份）；同一天多次更新覆盖；不清理。主键 `(person_id, as_of)`；写某一天的叙事时取不晚于那天的最新一份。补传旧日子不为那天单独存，更新最新那份；`mode` 是 `daily`（用某天的材料更新）/ `distill`（合并后只重新蒸馏），`note` 列不再写 |
| `person_interpretations` | 画像的第二层（解读），每人每天至多一份 | 主键 `(person_id, as_of)`，`as_of` 是依据的画像快照日期；每行是完整的一份（这次没跑的项从上一份带过来），和上一份一样就不写；不清理。人物删除、被合并、画像清空时删掉，注销时随用户删。新表经 `scripts/apply_schema.py` 建，代码先查这张表在不在，不在时读到空、写入跳过 |
| `person_samples` | 锚点和观察样本 | `kind` 区分；`ref` 指向文件存储里截好的小文件 |
| `person_relations` | 人物之间的关系 | 唯一键是 `pair_key` = 哈希(账号域, 用户, from, to, type) |
| `attributions` | **谁说了哪句话**：一条原文的一处 → 一个人物 | 唯一键是 `where_key` = 哈希(原文, 位置, 角色)；写入时 `ON DUPLICATE KEY UPDATE … IF(source='user', …)`，用户订正过的行永不被写入覆盖 |
| `segment_persons` | 哪些段里有哪个人 | 按 `(person_id, start_ms)` 索引：合并、订正后找要重写的段，画像找他出现过的日子，都不用扫段表 |
| 单机部署 | `tokens`、`tickets`、`nonces`、`leases`、`vectors` | 没配 Redis、Milvus 时用：短期状态带过期时间（写入时顺手清理过期行）；`leases` 是单实例租约；`vectors` 是记忆向量（归一化的 float32，按用户暴力检索） |
| `speaker_bindings` | 说话人标签 → 人物：写入方在一条素材线里对每个 `sender.id` 最新声明的身份 | 主键是（账号域, 用户, 写入方, thread_id, 标签）的哈希；`declared=0` 表示只出现过、没声明过（之后有了身份能认出“变了”）。`declared_ms`、`written_ms` 记最近那次声明所在文件的发生时间和写入时间，比它早的文件的声明不生效。Redis 按素材线缓存一份（`bindings:*`，7 天，读写都续期），缓存没有或不可用时读表 |

约定（`schema.sql` 开头）：`TEXT` / `MEDIUMTEXT` 一律允许 NULL，每个字段都有注释；联合索引最多 3 列，多段业务键用 40 位 SHA1 哈希列（如 `memory_dirty.unit_key`）做唯一键；ID 本身已经由用户维度哈希出来的（素材线、Segment、记忆、配料表）直接按 ID 查，子表（来源表）按父 ID 删除；utf8mb4 下进索引的字符串最长 191；跨用户的只有巡检，按 `shard`（用户哈希分片，256 个）走索引；生产链路要做范围查询的时间存毫秒 `BIGINT`，对外协议的时间字符串原样存。

`schema.sql` 始终是当前的完整表结构。改表结构时同步改它；已经建好的库目前不会自动加列，升级说明随版本发布。

## 3. 多副本下的写入

| 场景 | 做法 |
|---|---|
| 写 Item | 按幂等键（账号域, 用户, app, kind, external_id）插入；撞键说明别的实例刚写过，重读后按更新处理；更新带 `version` 条件，失败重读重试 3 次 |
| 改密级 | 同样带 `version` 条件 |
| 权限设置 | 新设置替换旧设置时，被裁掉条目的旧设置逐条保存 |
| ID | 数据库存储下用时间有序的随机 ID（`infrastructure/ids.py`），内存下用递增序号；Observation、Segment、配料表、记忆的 ID 由内容哈希确定 |
| Segment 提交 | 一个事务：行锁分配 revision → `INSERT IGNORE` 新段 → 作废旧段 → 写 revision 日志 → 更新 Observation 和原文进度 |
| 记忆写入 | 事务里锁行比较 `built_revision`，旧结果不覆盖新结果 |
| 游标 | 条件更新（旧值不对就不写），只前进 |
| 本人建档 | 按 `me_key` 唯一键插入，撞键说明别的实例刚建过，重读 |
| 写入时归属 | 整批一条 `INSERT … ON DUPLICATE KEY UPDATE person_id = IF(source='user', person_id, VALUES(person_id))`：和用户订正并发也不会覆盖订正 |
| 合并 | 先在一个事务里按 `person_id` 排序对两行加行锁、原子认领重定向（对方正指向自己时认领失败，返回 409），再搬样本、归属、关系 |
| 画像写入 | 带 `profile_version` 条件更新，冲突时重读重算；用户锁定的维度不参与 |
| 脏标记 | 每次标脏 `updated_ms` 严格变大；T4 清除时 revision 和这个戳都要相等，生成期间又被标脏的留给下一次 |
| nonce | 验签通过后占位（Redis `SET NX`；单机在 `nonces` 表 `INSERT IGNORE`），时间窗内重复即重放 |
| 死锁 | 开事务的仓储方法撞上 InnoDB 死锁（1213）或等锁超时（1205）时整体重做，最多 4 次（`deadlock_retry`） |
| SQLite | 整个进程共用一条连接、一把可重入锁：多线程各一条连接会在文件锁上互相争抢；事务用 `BEGIN IMMEDIATE`，事务里只做数据库操作 |

## 4. 字段级信封加密（可选）

外部发行版或高敏部署可通过 `FieldCipher` / `MasterKeyPort`（`domain/ports.py`）启用存储层透明字段加解密（`infrastructure/storage/cipher.py`），默认 `NoopFieldCipher` 保持明文零开销：

- **两层密钥（一户一密）**：主密钥（KEK）由外部 KMS（实现 `MasterKeyPort.wrap_key / unwrap_key`）或本地 `KRISTAL_ENCRYPTION_KEY` 提供；每个 `(account_domain, user_id)` 首次写入时随机生成 256-bit 数据密钥（DEK），用主密钥包裹后存入 `user_keys` 表（`INSERT IGNORE` 多副本并发幂等），进程内按 TTL LRU 缓存 `AESGCM` 实例（遇到跨副本轮换校验失败时自动驱逐重读一次）。
- **边界单点转换与上下文绑定**：加解密仅发生在数据库仓储与 Redis 临时比对单的序列化/反序列化边界，领域层与应用层只见明文；密文格式为 `$kenc$v1$<base64url(nonce12 + ciphertext + tag16)>`，附加认证数据（AAD）绑定 `account_domain \0 user_id \0 scope`，阻止跨用户或跨表替换密文。
- **索引列与正文列分离**：结构化查询列（ID、时间戳、`local_day`、`unit`、`level`、`label_id`、`revision`、`shard`）保持明文以走索引；全部含用户自然语言、标题、摘要、叙事、人物姓名/画像/解读、事件事实与社交线索的列加密落盘。
- **向前兼容与注销擦除**：读取时无 `$kenc$v1$` 前缀的历史存量数据按原明文直通返回，无需停机刷库；用户注销（`erase_user`）末尾物理删除 `user_keys` 行并驱逐缓存，实现密码学擦除。

## 5. 示例数据

`tests/fixtures/mock_data/` 是测试和演示用的示例数据（虚构的账号域 `demo`）。默认不加载：内存存储配了 `KRISTAL_MOCK_DATA_DIR`
时启动加载；数据库存储配了 `KRISTAL_SEED_MOCK_DATA=true` 且库是空的时写入一次。
