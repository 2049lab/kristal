-- Kristal 表结构（MySQL 5.6+；SQLite 由 infrastructure/storage/schema.py 从这份翻译）。表名统一 kristal_ 前缀（MySQL.table()，前缀可配），启动时自动建表（CREATE TABLE IF NOT EXISTS）。设计说明见 docs/internals/storage.md。
-- 这里始终是当前的完整表结构；改表结构时同步改这里，并写迁移说明。
-- 约定：
--   * TEXT / MEDIUMTEXT 列一律允许 NULL；没有 JSON 列，结构化内容存 JSON 字符串；每个字段都写注释；
--   * 联合索引最多 3 列，多段业务键用哈希列（*_key，CHAR(40) SHA1）做唯一键。2026-11-10 之前建的 12 张表
--     （平台、采集、权限、mem_observations）保持原有索引不动；
--   * utf8mb4 下单列索引上限 767 字节，进索引的字符串列最长 191；
--   * 按用户的查询都带 (account_domain, user_id)；跨用户的只有巡检，按 shard（用户哈希分片 0–255）走索引；
--   * 生产链路要做范围查询的时间存毫秒时间戳 BIGINT（*_ms）；对外协议的时间字符串（ISO 8601 UTC）原样存 VARCHAR；
--   * 社交图谱（人物、画像快照、样本、关系、归属、段的人物索引）见文末，设计见 docs/internals/storage.md。
--     person_id 全局唯一，按人物的索引以它开头；查询仍一律带 (account_domain, user_id) 做用户隔离。

-- ---------------- 平台 ----------------
CREATE TABLE `kristal_apps` (
	`app_id` varchar(64) NOT NULL COMMENT 'app 唯一标识',
	`name` varchar(128) NOT NULL COMMENT '显示名',
	`owner` varchar(255) NOT NULL COMMENT '负责人',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`read_scopes` text COMMENT 'JSON 数组：能读别的 app 的哪类数据',
	`trust` varchar(16) NOT NULL COMMENT 'first_party / third_party',
	`status` varchar(16) NOT NULL COMMENT 'active / disabled',
	`updated_ms` bigint(20) NOT NULL COMMENT '最近修改，毫秒',
	PRIMARY KEY (`app_id`),
	KEY `idx_domain` (`account_domain`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT 'app 注册信息';

CREATE TABLE `kristal_app_keys` (
	`ak` varchar(64) NOT NULL COMMENT 'Access Key',
	`sk` varchar(128) NOT NULL COMMENT 'Secret Key（验签要用原值）',
	`app_id` varchar(64) NOT NULL COMMENT 'appid',
	`status` varchar(16) NOT NULL COMMENT 'active / disabled',
	`created_at` varchar(40) NOT NULL COMMENT '创建时间',
	PRIMARY KEY (`ak`),
	KEY `idx_app` (`app_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT 'app 的 AK/SK';

CREATE TABLE `kristal_app_profiles` (
	`app_id` varchar(64) NOT NULL COMMENT 'appid',
	`profile` mediumtext COMMENT 'JSON：App Profile（含上下文包的组合规则）',
	`updated_ms` bigint(20) NOT NULL COMMENT '更新时间',
	PRIMARY KEY (`app_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT 'App Profile';

CREATE TABLE `kristal_definitions` (
	`def_type` varchar(16) NOT NULL COMMENT 'type 数据类型 / origin 数据来源',
	`def_key` varchar(191) NOT NULL COMMENT 'kind/subtype 或 origin',
	`value` mediumtext COMMENT 'JSON：定义',
	`updated_ms` bigint(20) NOT NULL COMMENT '更新时间',
	PRIMARY KEY (`def_type`, `def_key`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '标准类型、自定义类型、标准 origin';

CREATE TABLE `kristal_changes` (
	`seq` bigint(20) NOT NULL AUTO_INCREMENT COMMENT '变更序号，在每个 app 的流内递增',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`app_id` varchar(64) NOT NULL COMMENT '接收方 app（按接收方扇出）',
	`user_id` varchar(128) NOT NULL COMMENT 'userid',
	`scope` varchar(16) NOT NULL COMMENT 'items / memories / permissions / persons：按令牌 scope 过滤',
	`type` varchar(32) NOT NULL COMMENT '变更类型',
	`body` text COMMENT 'JSON：变更内容（只有 ID）',
	`at` varchar(40) NOT NULL COMMENT '变更时间',
	PRIMARY KEY (`seq`),
	KEY `idx_app_seq` (`account_domain`, `app_id`, `seq`),
	KEY `idx_app_user_seq` (`account_domain`, `app_id`, `user_id`, `seq`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '变更流';

CREATE TABLE `kristal_audits` (
	`seq` bigint(20) NOT NULL AUTO_INCREMENT COMMENT '序号id',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT 'userid',
	`body` mediumtext COMMENT 'JSON：审计记录（只有 ID，不存内容）',
	`owners` text COMMENT 'JSON 数组：涉及数据的写入方，第三方查审计时过滤',
	`at` varchar(40) NOT NULL COMMENT '审计时间',
	PRIMARY KEY (`seq`),
	KEY `idx_user_seq` (`account_domain`, `user_id`, `seq`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '审计';

-- ---------------- 采集（ODS） ----------------
CREATE TABLE `kristal_items` (
	`item_id` varchar(40) NOT NULL COMMENT 'item_id',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT 'userid',
	`owner_app_id` varchar(64) NOT NULL COMMENT 'item被写入的appid',
	`kind` varchar(16) NOT NULL COMMENT 'item类型',
	`subtype` varchar(128) NOT NULL COMMENT 'item subtype',
	`external_id` varchar(191) NOT NULL COMMENT 'item唯一id',
	`thread_id` varchar(191) NOT NULL COMMENT '标的物id',
	`schema_version` varchar(16) NOT NULL COMMENT '协议版本',
	`kind_version` varchar(16) NOT NULL COMMENT 'kind版本',
	`type_version` varchar(32) DEFAULT NULL COMMENT 'type版本',
	`payload` mediumtext COMMENT 'JSON',
	`source` text COMMENT 'JSON',
	`context` text COMMENT 'JSON',
	`metadata` text COMMENT 'JSON',
	`visibility` varchar(16) NOT NULL COMMENT '数据密级',
	`visibility_source` varchar(16) NOT NULL COMMENT '数据密级来源',
	`occurred_at` varchar(40) NOT NULL COMMENT '发生时间',
	`created_at` varchar(40) NOT NULL COMMENT '创建时间',
	`updated_at` varchar(40) NOT NULL COMMENT '更新时间',
	`version` int(11) NOT NULL COMMENT '内容每覆盖一次加 1；乐观并发的条件',
	`segmenting_status` varchar(16) NOT NULL COMMENT '分段状态',
	`observation_id` varchar(40) DEFAULT NULL COMMENT '所属素材包id',
	`received_version` int(11) NOT NULL DEFAULT '0' COMMENT 'T2 已经收进素材线的版本',
	`deleted_ms` bigint(20) DEFAULT NULL COMMENT '删除时间，毫秒；非空表示已删除、等待切段撤回，切段提交时物理删除',
	`shard` smallint(6) NOT NULL COMMENT '用户哈希分片，巡检用',
	`touched_ms` bigint(20) NOT NULL COMMENT '最近一次写入或状态变化，毫秒；巡检判断卡住',
	PRIMARY KEY (`item_id`),
	UNIQUE KEY `uk_external` (`account_domain`, `user_id`, `owner_app_id`, `kind`, `external_id`),
	KEY `idx_thread` (`account_domain`, `user_id`, `owner_app_id`, `thread_id`),
	KEY `idx_observation` (`account_domain`, `user_id`, `observation_id`),
	KEY `idx_sweep` (`shard`, `segmenting_status`, `touched_ms`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '原文 Item';

CREATE TABLE `kristal_item_blobs` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户Id',
	`blob_id` varchar(40) NOT NULL COMMENT '文件id',
	`item_id` varchar(40) NOT NULL COMMENT 'itemid',
	PRIMARY KEY (`account_domain`, `user_id`, `blob_id`, `item_id`),
	KEY `idx_item` (`item_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT 'Item 引用了哪些文件';

CREATE TABLE `kristal_blobs` (
	`blob_id` varchar(40) NOT NULL COMMENT 'blobid',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT 'user_id',
	`owner_app_id` varchar(64) NOT NULL COMMENT '所属appid',
	`sha256` char(64) NOT NULL COMMENT '文件的sha256',
	`size` bigint(20) NOT NULL COMMENT '文件大小',
	`mime_type` varchar(128) NOT NULL COMMENT '文件类型',
	`status` varchar(16) NOT NULL COMMENT 'pending / ready',
	`name` text COMMENT '文件名称',
	`created_at` varchar(40) NOT NULL COMMENT '创建时间',
	`external_key` varchar(1024) DEFAULT NULL COMMENT '登记的外部对象 key（:register）；有值时不删 OSS 对象',
	PRIMARY KEY (`blob_id`),
	KEY `idx_dedup` (`account_domain`, `user_id`, `owner_app_id`, `sha256`),
	KEY `idx_external` (`account_domain`, `user_id`, `owner_app_id`, `external_key`(191))
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '文件元数据（内容在 OSS）';

CREATE TABLE `kristal_deletions` (
	`deletion_id` varchar(40) NOT NULL COMMENT 'deletion_id',
	`body` text COMMENT 'JSON：进度',
	`created_ms` bigint(20) NOT NULL COMMENT '创建时间',
	PRIMARY KEY (`deletion_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '删除任务';

-- ---------------- 权限 ----------------
CREATE TABLE `kristal_permissions` (
	`permission_id` varchar(40) NOT NULL COMMENT 'permission_id',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT 'user_id',
	`owner_app_id` varchar(64) NOT NULL COMMENT 'owner_app_id',
	`grantee_app_id` varchar(64) NOT NULL COMMENT 'grantee_app_id',
	`level` varchar(16) NOT NULL COMMENT '审批级别',
	`set_by` varchar(16) NOT NULL COMMENT 'set_by',
	`scope` varchar(191) DEFAULT NULL COMMENT 'scope',
	`item_ids` mediumtext COMMENT 'JSON 数组：指定条目',
	`session_id` varchar(191) DEFAULT NULL COMMENT 'session_id',
	`updated_at` varchar(40) NOT NULL COMMENT '更新时间',
	PRIMARY KEY (`permission_id`),
	KEY `idx_user` (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '权限设置';

-- ---------------- 观察层（DWD） ----------------
CREATE TABLE `kristal_observations` (
	`observation_id` varchar(40) NOT NULL COMMENT '由（账号域, 用户, 写入方, thread_id）确定',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT 'userid',
	`owner_app_id` varchar(64) NOT NULL COMMENT '写入的appid',
	`kind` varchar(16) NOT NULL COMMENT 'kind',
	`subtype` varchar(128) NOT NULL COMMENT 'subtype',
	`thread_id` varchar(191) NOT NULL COMMENT 'thread_id',
	`profile` varchar(64) NOT NULL COMMENT '清洗规则包的名字',
	`start_ms` bigint(20) DEFAULT NULL COMMENT '开始时间',
	`end_ms` bigint(20) DEFAULT NULL COMMENT '结束时间',
	`state` mediumtext COMMENT 'JSON：分档摘要',
	`pending` mediumtext COMMENT 'JSON：尾部缓冲的 Unit 引用（不存正文）',
	`tail_days` varchar(255) DEFAULT NULL COMMENT 'JSON 数组：尾部缓冲里的单元落在用户的哪几天（YYYY-MM-DD，按各自时区）；为空表示不知道',
	`last_arrival_ms` bigint(20) DEFAULT NULL COMMENT 'last_arrival_ms',
	`version` int(11) NOT NULL DEFAULT '0' COMMENT 'version',
	`shard` smallint(6) NOT NULL COMMENT 'shard',
	`created_ms` bigint(20) NOT NULL COMMENT '创建时间',
	`updated_ms` bigint(20) NOT NULL COMMENT '更新时间',
	PRIMARY KEY (`observation_id`),
	UNIQUE KEY `uk_thread` (`account_domain`, `user_id`, `owner_app_id`, `thread_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '观察：一个标的物（一条素材线）';

CREATE TABLE `kristal_segments` (
	`segment_id` varchar(40) NOT NULL COMMENT 'Segment ID，由 segment_key 派生',
	`segment_key` char(40) NOT NULL COMMENT '哈希(素材线, 配料表, 组成它的单元引用)：重复提交幂等；密级变了就是另一个段',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`observation_id` varchar(40) NOT NULL COMMENT '属于哪条素材线',
	`owner_app_id` varchar(64) NOT NULL COMMENT '写入方，同素材线',
	`kind` varchar(16) NOT NULL COMMENT '同素材线',
	`subtype` varchar(128) NOT NULL COMMENT '同素材线',
	`start_ms` bigint(20) NOT NULL COMMENT '这一段的开始时间，毫秒',
	`end_ms` bigint(20) NOT NULL COMMENT '这一段的结束时间，毫秒',
	`utc_offset` varchar(8) NOT NULL COMMENT '用户时区偏移，如 +08:00；换算这一段属于哪一天',
	`entries` mediumtext COMMENT 'JSON：清洗后的条目（一句话、一条消息……），人物用代号',
	`text` mediumtext COMMENT '由条目渲染的纯文本，人物用代号',
	`data` mediumtext COMMENT 'JSON：这类数据专属的结构化结果',
	`title` text COMMENT '一句话标题（模型理解）',
	`summary` mediumtext COMMENT '客观概括（模型理解），人物用代号',
	`tags` text COMMENT 'JSON 数组：话题标签',
	`attachments` text COMMENT 'JSON 数组：多模态附件（原声片段引用等）',
	`sources` text COMMENT 'JSON 数组：来源原文、版本、在原文里的位置',
	`persons` text COMMENT 'JSON：{codes 出现的人物代号, hints 原文里的显示名}',
	`unit_refs` mediumtext COMMENT 'JSON：组成这一段的单元引用；重切时按它拉回单元',
	`label_id` varchar(40) NOT NULL COMMENT '配料表：用到了哪几类数据，读取时据此判断能不能读',
	`visibility` varchar(16) NOT NULL COMMENT '配料表里最严的密级，只用于展示和过滤',
	`revision` bigint(20) NOT NULL COMMENT '提交时分配的 revision（用户内递增）',
	`supersedes` text COMMENT 'JSON 数组：替代了哪些段',
	`superseded` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 已被新段替代（作废），不再参与记忆和读取',
	`created_at` varchar(40) NOT NULL COMMENT '生成时间，ISO 8601',
	`local_day` date DEFAULT NULL COMMENT '这一段算用户的哪一天：开始时间按 utc_offset 落到的日期；记忆按它取段',
	`understanding` text COMMENT 'JSON：理解的附加产出 {scene, topics, mood}；topics 给归事件用',
	PRIMARY KEY (`segment_id`),
	UNIQUE KEY `uk_key` (`segment_key`),
	KEY `idx_user_start` (`account_domain`, `user_id`, `start_ms`),
	KEY `idx_observation` (`observation_id`, `superseded`, `start_ms`),
	KEY `idx_user_day` (`account_domain`, `user_id`, `local_day`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT 'Segment：素材线按时间切开的一段，所有 kind 清洗成同一种结构';

CREATE TABLE `kristal_segment_sources` (
	`segment_id` varchar(40) NOT NULL COMMENT 'Segment',
	`item_id` varchar(40) NOT NULL COMMENT '来源原文',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`item_version` int(11) NOT NULL COMMENT '生成时原文的版本',
	PRIMARY KEY (`segment_id`, `item_id`),
	KEY `idx_item` (`item_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT 'Segment → 原文（血缘）：按原文反查段（覆盖、密级变化、删除前判断是不是证据）';

CREATE TABLE `kristal_segment_log` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`revision` bigint(20) NOT NULL COMMENT 'revision：用户内递增，提交顺序 = revision 顺序',
	`segment_id` varchar(40) NOT NULL COMMENT '哪一段',
	`op` varchar(8) NOT NULL COMMENT 'add 新段 / remove 作废',
	`start_ms` bigint(20) NOT NULL COMMENT '这一段的开始时间（作废时也能知道它原来属于哪一天）',
	`utc_offset` varchar(8) NOT NULL COMMENT '用户时区偏移',
	`kind` varchar(16) NOT NULL DEFAULT '' COMMENT '这一段的素材 kind：记忆类型据此只看自己读的素材（为空表示未知，当作都读）',
	`subtype` varchar(64) NOT NULL DEFAULT '' COMMENT '这一段的素材 subtype',
	`owner_app_id` varchar(64) NOT NULL DEFAULT '' COMMENT '这一段的写入方 app：app 级路由据此判断交不交给某个记忆类型（为空表示未知，当作允许）',
	`label_id` varchar(40) NOT NULL DEFAULT '' COMMENT '这一段的配料表：按配料表划分工作单元的记忆类型（外部记忆框架）据此定单元（为空表示未知）',
	PRIMARY KEY (`account_domain`, `user_id`, `revision`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT 'revision 日志：观察层的变化流，各记忆类型按游标消费';

CREATE TABLE `kristal_user_revisions` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`revision` bigint(20) NOT NULL COMMENT '这个用户最新的 revision；T2 提交时 SELECT … FOR UPDATE 行锁分配',
	`shard` smallint(6) NOT NULL COMMENT '用户哈希分片 0–255：巡检找游标落后的用户',
	PRIMARY KEY (`account_domain`, `user_id`),
	KEY `idx_shard` (`shard`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '每个用户的 revision 计数器';

CREATE TABLE `kristal_consumer_cursors` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`consumer` varchar(64) NOT NULL COMMENT '消费者：memory.assess 或记忆类型名，如 life_timeline',
	`revision` bigint(20) NOT NULL COMMENT '已经消费到的 revision，条件更新只前进',
	PRIMARY KEY (`account_domain`, `user_id`, `consumer`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '各消费者读取 revision 日志的游标';

CREATE TABLE `kristal_segment_attention` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`memory_type` varchar(64) NOT NULL COMMENT '记忆类型',
	`segment_id` varchar(40) NOT NULL COMMENT 'Segment ID',
	`level` varchar(16) NOT NULL COMMENT '关注档位：none / index / full',
	`aspects` text COMMENT 'JSON 数组：命中的关注维度键',
	`spec_hash` char(40) NOT NULL COMMENT '评估时该记忆切面声明的哈希摘要',
	`degraded` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = JEV 连续重试失败后的安全降级结果',
	`created_ms` bigint(20) NOT NULL COMMENT '评估时间，毫秒',
	PRIMARY KEY (`account_domain`, `user_id`, `memory_type`, `segment_id`),
	KEY `idx_user_seg` (`account_domain`, `user_id`, `segment_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '认知透镜：各记忆切面对观察段的关注档位与命中焦点（不存原文）';

CREATE TABLE `kristal_permission_labels` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`label_id` varchar(40) NOT NULL COMMENT '配料表 ID = 哈希(用户, 权限组集合)',
	`groups` text COMMENT 'JSON 数组：排好序的权限组键 写入方|kind/subtype|密级[|会话]',
	PRIMARY KEY (`account_domain`, `user_id`, `label_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '配料表：Segment 和记忆用到了哪几类数据；读取时逐组判断';

-- ---------------- 记忆层（DWS） ----------------
CREATE TABLE `kristal_memories` (
	`memory_id` varchar(40) NOT NULL COMMENT '记忆 ID = 哈希(用户, 类型, 工作单元, 序号)：同一天重新生成 ID 不变',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`memory_type` varchar(32) NOT NULL COMMENT '记忆类型，如 life_timeline',
	`unit` varchar(64) NOT NULL COMMENT '工作单元，如 day:2026-11-10、month:2026-11',
	`level` varchar(32) NOT NULL COMMENT '类型自定义的过滤维度（人生叙事：day / month / year）',
	`content_template` mediumtext COMMENT '正文，人物用代号（读取时换成当前名字）',
	`data` mediumtext COMMENT 'JSON：类型专属内容（人生叙事：标题、情绪、主题、小确幸、热度、关键片段……）',
	`start_ms` bigint(20) NOT NULL COMMENT '覆盖的开始时间，毫秒',
	`end_ms` bigint(20) NOT NULL COMMENT '覆盖的结束时间，毫秒',
	`label_id` varchar(40) NOT NULL COMMENT '配料表：生成时全部输入用到的数据类别',
	`visibility` varchar(16) NOT NULL COMMENT '配料表里最严的密级，只用于展示',
	`sources_total` int(11) NOT NULL COMMENT '来源 Segment 一共几段',
	`built_revision` bigint(20) NOT NULL COMMENT '按哪个 revision 生成的，只增不减：旧结果不覆盖新结果',
	`version` int(11) NOT NULL COMMENT '内容版本，内容每变一次加 1',
	`created_at` varchar(40) NOT NULL COMMENT '创建时间，ISO 8601',
	`updated_at` varchar(40) NOT NULL COMMENT '最近内容变化时间，ISO 8601',
	PRIMARY KEY (`memory_id`),
	KEY `idx_user_unit` (`account_domain`, `user_id`, `unit`),
	KEY `idx_user_start` (`account_domain`, `user_id`, `start_ms`),
	KEY `idx_label` (`account_domain`, `user_id`, `label_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '记忆：所有记忆类型共用，类型专属内容在 data 里';

CREATE TABLE `kristal_memory_sources` (
	`memory_id` varchar(40) NOT NULL COMMENT '记忆',
	`segment_id` varchar(40) NOT NULL COMMENT '来源 Segment',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`weight` double NOT NULL COMMENT '这一段对这条记忆的重要程度 0–1（记忆模型判断）',
	PRIMARY KEY (`memory_id`, `segment_id`),
	KEY `idx_segment` (`segment_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '记忆 → Segment（溯源第一跳）';

CREATE TABLE `kristal_memory_dirty` (
	`unit_key` char(40) NOT NULL COMMENT '哈希(账号域, 用户, 记忆类型, 工作单元)',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`memory_type` varchar(32) NOT NULL COMMENT '记忆类型',
	`unit` varchar(64) NOT NULL COMMENT '工作单元',
	`revision` bigint(20) NOT NULL COMMENT '标脏时的 revision，取较大值；重建后只删仍等于它的那条',
	`shard` smallint(6) NOT NULL COMMENT '用户哈希分片 0–255：巡检找超时没重建的',
	`updated_ms` bigint(20) NOT NULL COMMENT '最近标脏时间，毫秒',
	PRIMARY KEY (`unit_key`),
	KEY `idx_user` (`account_domain`, `user_id`),
	KEY `idx_sweep` (`shard`, `updated_ms`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '待重建的记忆工作单元（脏标记）';

CREATE TABLE `kristal_memory_versions` (
	`memory_id` varchar(40) NOT NULL COMMENT '记忆 ID（同 mem_memories.memory_id）',
	`version` int(11) NOT NULL COMMENT '版本号：这条记忆的第几版，从 1 开始逐版递增',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`memory_type` varchar(32) NOT NULL COMMENT '记忆类型',
	`unit` varchar(64) NOT NULL COMMENT '工作单元，如 day:2026-11-10',
	`reason` varchar(32) NOT NULL COMMENT '为什么有这一版：created 首次生成 / sources_changed 素材变了 / children_changed 下级变了 / regenerated 重新生成 / deleted 素材全部作废',
	`built_revision` bigint(20) NOT NULL COMMENT '这一版依据的段截至哪条 revision',
	`content_template` mediumtext COMMENT '这一版的正文（人物用代号）',
	`data` mediumtext COMMENT 'JSON：这一版的类型专属内容',
	`created_at` varchar(40) NOT NULL COMMENT '这一版写入的时间，ISO 8601',
	PRIMARY KEY (`memory_id`, `version`),
	KEY `idx_user` (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '记忆的版本历史：每改写一次追加一行，mem_memories 只放最新一版';

-- ---------------- 社交图谱（人物表，docs/internals/storage.md §2）----------------

CREATE TABLE `kristal_persons` (
	`person_id` varchar(40) NOT NULL COMMENT '人物代号 p_xxx，永不改变',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户（人物以用户为中心，永不跨用户）',
	`person_type` varchar(16) NOT NULL COMMENT 'user 用户本人 / human 人 / agent 和用户对话的 agent',
	`me_key` char(40) DEFAULT NULL COMMENT '只有用户本人非空：哈希(账号域, 用户)，唯一键保证一个用户只有一个本人',
	`name` text COMMENT '名字；还不知道时为空',
	`aliases` text COMMENT 'JSON 数组：别名、称呼',
	`spoken_names` text COMMENT 'JSON 数组：名字常被听成的写法、英文名（如 Owen、鸥文），按读音匹配人物用；拼音由名字现算，不存',
	`description` text COMMENT '描述',
	`relation_to_user` text COMMENT '和用户的关系',
	`appearance` text COMMENT '外貌、穿着、体态的文字描述',
	`appearance_source` varchar(16) DEFAULT NULL COMMENT 'appearance 的来源：user / imported / inferred；user 的模型不覆盖',
	`voice_traits` text COMMENT '声音、口音、说话习惯的文字描述',
	`voice_traits_source` varchar(16) DEFAULT NULL COMMENT 'voice_traits 的来源，同上',
	`profile` mediumtext COMMENT 'JSON：当前画像，维度 → {value, source, locked, updated_at}',
	`profile_version` int(11) NOT NULL DEFAULT '0' COMMENT '画像的乐观锁版本，每次写画像 +1',
	`profile_since` date DEFAULT NULL COMMENT '有比最新快照更早的证据还没吸收（补写旧日子、订正），等月度校准；为空表示没有',
	`source` varchar(16) NOT NULL COMMENT '身份来源：user 用户创建或确认 / imported 调用方提供 / memory 社交图谱记忆提取 / inferred 服务判断',
	`confidence` decimal(4, 3) DEFAULT NULL COMMENT 'source 为 inferred 时的身份置信度 0–1',
	`merged_into` varchar(40) DEFAULT NULL COMMENT '已合并进的人物（重定向，永远只有一跳）；为空表示没有被合并',
	`deleted` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 已删除，引用渲染成“某人”',
	`last_seen_ms` bigint(20) DEFAULT NULL COMMENT '最近一次在原文里出现的时间，毫秒；比对时挑候选用',
	`created_at` varchar(40) NOT NULL COMMENT '创建时间，ISO 8601',
	`updated_at` varchar(40) NOT NULL COMMENT '最近修改时间，ISO 8601',
	PRIMARY KEY (`person_id`),
	UNIQUE KEY `uk_me` (`me_key`),
	KEY `idx_user` (`account_domain`, `user_id`, `person_type`),
	KEY `idx_merged` (`merged_into`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '人物：身份字段 + 外貌、声音特点 + 画像';

CREATE TABLE `kristal_person_profiles` (
	`person_id` varchar(40) NOT NULL COMMENT '人物代号',
	`as_of` date NOT NULL COMMENT '这份画像依据的证据截至哪一天（用户时区）；记忆按日期取不晚于它的最新一份',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`profile` mediumtext COMMENT 'JSON：这一天的画像，结构同 mem_persons.profile',
	`mode` varchar(16) NOT NULL COMMENT 'daily 用某天的材料更新 / distill 合并后只重新蒸馏',
	`note` text COMMENT '这一天对这个人新认识到什么（人物弧光的原料），人物用代号',
	`created_at` varchar(40) NOT NULL COMMENT '写入时间，ISO 8601',
	PRIMARY KEY (`person_id`, `as_of`),
	KEY `idx_user` (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '人物画像的快照：画像有更新的日子每人每天一份（同一天多次更新覆盖），不清理';

CREATE TABLE `kristal_person_interpretations` (
	`person_id` varchar(40) NOT NULL COMMENT '人物代号',
	`as_of` date NOT NULL COMMENT '依据的画像快照的日期（用户时区）；当前一份 = as_of 最大的一行',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`interpretation` mediumtext COMMENT 'JSON：项（growth / parallel / letter）→ {value, updated_at, run_at, fingerprint, based_on, note}，人物用代号；每行是完整的一份',
	`created_at` varchar(40) NOT NULL COMMENT '写入时间，ISO 8601',
	`updated_at` varchar(40) NOT NULL COMMENT '最近修改时间，ISO 8601',
	PRIMARY KEY (`person_id`, `as_of`),
	KEY `idx_user` (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '人物画像的第二层（解读，concepts §8.8）：基于画像的成长与变化、平行时空、人生来信；每人每天至多一份，不清理';

CREATE TABLE `kristal_person_samples` (
	`sample_id` varchar(40) NOT NULL COMMENT '样本 ID smp_xxx',
	`person_id` varchar(40) NOT NULL COMMENT '属于哪个人物',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`modality` varchar(8) NOT NULL COMMENT 'voice 声音 / face 人脸 / body 形体',
	`kind` varchar(8) NOT NULL COMMENT 'anchor 锚点（用户注册或确认）/ observed 观察样本（比对、订正时留下，不作为锚点）',
	`media` varchar(8) NOT NULL COMMENT '样本文件的媒体：audio / image / video',
	`ref` text COMMENT 'JSON：截出来的样本小文件（OSS 对象），比对、描述时直接用它',
	`from_item_id` varchar(40) DEFAULT NULL COMMENT '从哪条原文截取；单独上传的为空',
	`from_locator` text COMMENT 'JSON：原文里的位置 {range_ms, region}',
	`duration_ms` int(11) DEFAULT NULL COMMENT '音视频样本的时长，毫秒',
	`quality` decimal(4, 3) NOT NULL COMMENT '质量分 0–1；低于阈值的不作为锚点',
	`reason` varchar(255) DEFAULT NULL COMMENT '不可用的原因，如“太短”“有多人说话”',
	`origin` varchar(64) DEFAULT NULL COMMENT '来源：register 注册 / identify:{比对单} / assign 订正 / merge:{被合并的人物}',
	`created_at` varchar(40) NOT NULL COMMENT '添加时间，ISO 8601',
	PRIMARY KEY (`sample_id`),
	KEY `idx_person` (`person_id`, `modality`, `kind`),
	KEY `idx_user` (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '人物的样本：声音、人脸、形体；锚点每种上限 10、观察样本每种上限 20';

CREATE TABLE `kristal_person_relations` (
	`relation_id` varchar(40) NOT NULL COMMENT '关系 ID rel_xxx',
	`pair_key` char(40) NOT NULL COMMENT '哈希(账号域, 用户, from, to, type)：同一对人物、同一种关系只有一条',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`from_person_id` varchar(40) NOT NULL COMMENT '关系的一方',
	`to_person_id` varchar(40) NOT NULL COMMENT '关系的另一方',
	`type` text COMMENT '关系，按 from 看 to 的角度写',
	`description` text COMMENT '补充说明',
	`source` varchar(16) NOT NULL COMMENT 'user / imported / memory / inferred',
	`confidence` decimal(4, 3) DEFAULT NULL COMMENT 'source 为 inferred 时的置信度',
	`deleted` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 已删除；删过的服务不再推断',
	`created_at` varchar(40) NOT NULL COMMENT '创建时间，ISO 8601',
	PRIMARY KEY (`relation_id`),
	UNIQUE KEY `uk_pair` (`pair_key`),
	KEY `idx_user` (`account_domain`, `user_id`),
	KEY `idx_from` (`from_person_id`),
	KEY `idx_to` (`to_person_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '两个人物之间的关系';

CREATE TABLE `kristal_attributions` (
	`attribution_id` varchar(40) NOT NULL COMMENT '归属 ID',
	`where_key` char(40) NOT NULL COMMENT '哈希(原文, 位置, 角色)：原文里的一处、一种角色只有一个归属',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`item_id` varchar(40) NOT NULL COMMENT '哪条原文',
	`item_version` int(11) NOT NULL COMMENT '写这条归属时原文的版本',
	`locator` text COMMENT 'JSON：原文里的位置 {time_ms} / {message_id} / {region} / {segment}',
	`role` varchar(16) NOT NULL COMMENT 'speaker 说话人 / mentioned 被提到 / present 出现在画面里',
	`cluster_id` varchar(191) DEFAULT NULL COMMENT '说话人槽位：原文 + 调用方的 key（如 spk1）；同一个声音、同一张脸串成一组，订正时可整组改',
	`person_id` varchar(40) NOT NULL COMMENT '归属到的人物（可能已被合并，读取时跟随 merged_into）',
	`source` varchar(16) NOT NULL COMMENT 'user 用户订正（写入永不覆盖）/ imported 调用方提供 / inferred 服务判断',
	`confidence` decimal(4, 3) DEFAULT NULL COMMENT 'source 为 inferred 时的置信度',
	`updated_at` varchar(40) NOT NULL COMMENT '最近修改时间，ISO 8601',
	PRIMARY KEY (`attribution_id`),
	UNIQUE KEY `uk_where` (`where_key`),
	KEY `idx_item` (`item_id`),
	KEY `idx_person` (`person_id`),
	KEY `idx_cluster` (`cluster_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '归属：原文里每一处是谁说的、提到了谁、画面里有谁；“谁说了哪句话”的唯一事实来源';

CREATE TABLE `kristal_segment_persons` (
	`segment_id` varchar(40) NOT NULL COMMENT '段 ID',
	`person_id` varchar(40) NOT NULL COMMENT '段里出现的人物代号（写入时的代号，可能已被合并）',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`start_ms` bigint(20) NOT NULL COMMENT '段的开始时间，毫秒：按人、按时间找段不用回表',
	`superseded` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 段已被替代',
	PRIMARY KEY (`segment_id`, `person_id`),
	KEY `idx_person` (`person_id`, `start_ms`),
	KEY `idx_user` (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '段的人物索引：合并、订正后找要重写的段，画像找某人出现过的叙事';

CREATE TABLE `kristal_speaker_bindings` (
	`binding_key` char(40) NOT NULL COMMENT '哈希(账号域, 用户, 写入方, thread_id, cluster)',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`owner_app_id` varchar(64) NOT NULL COMMENT '写入方 app：说话人标签只在同一个写入方内有意义',
	`thread_id` varchar(128) NOT NULL COMMENT '素材线（写入时的 thread_id）：同一个 thread 里同一个标签永远是同一个人',
	`cluster` varchar(128) NOT NULL COMMENT '写入方的说话人标签（sender.id，如 spk1）',
	`person_id` varchar(40) DEFAULT NULL COMMENT '现在认为是谁；NULL = 没有身份（其他人）',
	`declared` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 写入方显式声明过（含显式 null）；0 = 只出现过、从没声明身份',
	`item_id` varchar(40) NOT NULL COMMENT '最近一次声明来自哪条原文',
	`version` int(11) NOT NULL COMMENT '每变一次 +1（条件更新）',
	`created_ms` bigint(20) NOT NULL COMMENT '首次出现时间，毫秒',
	`updated_ms` bigint(20) NOT NULL COMMENT '最近一次变化时间，毫秒',
	`declared_ms` bigint(20) NOT NULL DEFAULT '0' COMMENT '最近一次声明所在文件的时间（occurred_at，毫秒）：比它早的文件的声明不生效',
	`written_ms` bigint(20) NOT NULL DEFAULT '0' COMMENT '那个文件的写入时间（毫秒）：同一时间的文件再比它',
	PRIMARY KEY (`binding_key`),
	KEY `idx_thread` (`account_domain`, `user_id`, `owner_app_id`, `thread_id`),
	KEY `idx_person` (`person_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '说话人标签 → 人物：写入方在一条素材线里声明的最新身份；身份变了据此回填之前的句子';

-- ---------------- 人生事件（设计见 docs/internals/life-events.md） ----------------
-- 事件的身份、记录、关系、候补话题、叙事章节 ↔ 事件、整理进度；事件的梗概和叙事在 mem_memories（event:<id>、story:<id> 单元），
-- 归事件的游标在 mem_consumer_cursors（consumer = life_timeline.assign）。

CREATE TABLE `kristal_life_events` (
	`event_id` varchar(40) NOT NULL COMMENT '事件 ID evt_xxx',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`title` text COMMENT '标题：用户会怎么称呼这件事；蒸馏、整理可改',
	`nature` varchar(16) NOT NULL COMMENT 'pursuit 推进 / happening 遭遇 / routine 习惯',
	`category` varchar(16) NOT NULL COMMENT 'work / growth / health / family / relationship / affairs / leisure / inner / other',
	`status` varchar(16) NOT NULL COMMENT '当前状态 brewing / active / paused / ended / dormant',
	`outcome` varchar(16) DEFAULT NULL COMMENT '结束时的结局 achieved / abandoned / failed / subsided / lapsed',
	`status_log` text COMMENT 'JSON 数组：[{day, status, outcome, segment_id}] 按日期排；写某一天的叙事时取它之前的那条',
	`first_ms` bigint(20) DEFAULT NULL COMMENT '第一条记录所在段的开始时间，毫秒；没有记录时为空',
	`last_ms` bigint(20) DEFAULT NULL COMMENT '最近一条记录所在段的开始时间，毫秒：候选事件、列表按它排',
	`days` int(11) NOT NULL DEFAULT '0' COMMENT '记录涉及几天（用户当地日期）',
	`attention` decimal(4, 3) NOT NULL DEFAULT '0.000' COMMENT '关注度 0–1，代码按记录算',
	`merged_into` varchar(40) DEFAULT NULL COMMENT '被合并进哪个事件；只一跳',
	`deleted` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 已删除（记录都没了、被整理退回、被合并）',
	`origin` varchar(64) NOT NULL COMMENT '谁建的：assign:{段 ID} / tidy:{批次}',
	`version` int(11) NOT NULL COMMENT '条件更新：归事件、整理每改一次 +1',
	`created_ms` bigint(20) NOT NULL COMMENT '创建时间，毫秒',
	`updated_ms` bigint(20) NOT NULL COMMENT '最近修改时间，毫秒',
	PRIMARY KEY (`event_id`),
	KEY `idx_user_last` (`account_domain`, `user_id`, `last_ms`) COMMENT '候选事件（最近活跃）、events:list 翻页',
	KEY `idx_user_created` (`account_domain`, `user_id`, `created_ms`) COMMENT '整理：上次整理后新建了几个'
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '人生事件：身份和状态；梗概、叙事在 mem_memories（event:/story: 单元）';

CREATE TABLE `kristal_life_event_entries` (
	`segment_id` varchar(40) NOT NULL COMMENT '出处段',
	`event_id` varchar(40) NOT NULL COMMENT '属于哪个事件（合并后改成保留的那个）',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`local_day` date NOT NULL COMMENT '段挂在用户的哪一天',
	`start_ms` bigint(20) NOT NULL COMMENT '段的开始时间，毫秒',
	`fact` text COMMENT '这一段里这件事推进了什么，一两句，人物用代号',
	`mode` varchar(16) NOT NULL COMMENT 'happened / mentioned / planned / recalled / reported',
	`weight` decimal(4, 3) NOT NULL COMMENT '这一次对这件事有多要紧 0–1',
	`milestone` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 转折点（开始、决定、重要结果、结束）',
	`span` decimal(5, 2) NOT NULL COMMENT '归进来的话题篇幅之和（一句 0.2 / 几句 0.5 / 大半段 1），算关注度',
	`topics` text COMMENT 'JSON 数组：归进来的话题在段的 topics 里的下标',
	`label_id` varchar(40) NOT NULL COMMENT '配料表：出处段的',
	`from_event_id` varchar(40) DEFAULT NULL COMMENT '合并前属于哪个事件：整理合错了可以拆回',
	`created_ms` bigint(20) NOT NULL COMMENT '写入时间，毫秒',
	PRIMARY KEY (`segment_id`, `event_id`),
	KEY `idx_event` (`event_id`, `start_ms`) COMMENT '一个事件的记录时间线',
	KEY `idx_user_day` (`account_domain`, `user_id`, `local_day`) COMMENT '某一天碰到了哪些事件（日叙事）'
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '事件的记录：一段对一个事件一条；段作废时删掉它的全部记录';

CREATE TABLE `kristal_life_event_links` (
	`link_key` char(40) NOT NULL COMMENT '哈希(账号域, 用户, from, to, kind)；牵制无方向，按 ID 大小排好再算',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`from_event_id` varchar(40) NOT NULL COMMENT '关系的起点（导致、促成、延续、属于里的 A）',
	`to_event_id` varchar(40) NOT NULL COMMENT '关系的终点',
	`kind` varchar(16) NOT NULL COMMENT 'causes / enables / continues / part_of / conflicts',
	`reason` text COMMENT '一句理由，人物用代号',
	`evidence` text COMMENT 'JSON 数组：证据段 ID',
	`origin` varchar(64) NOT NULL COMMENT '谁发现的：assign:{段 ID}（这一段作废时一起删）/ tidy:{批次}',
	`since_day` date NOT NULL COMMENT '证据所在的那一天：写某一天的叙事时只取在它之前的',
	`created_ms` bigint(20) NOT NULL COMMENT '写入时间，毫秒',
	`status` varchar(16) NOT NULL DEFAULT 'active' COMMENT 'active 生效 / ended 曾经成立、现已失效 / retracted 误判撤销（不再使用，留着防止反复建删）',
	`until_day` date DEFAULT NULL COMMENT '失效的证据日期：写这一天及以后的叙事不再用它',
	`history` text COMMENT 'JSON 数组 [{day, op, kind, reason, origin}]：op = created / evidence / changed / ended / reopened / retracted',
	`updated_ms` bigint(20) NOT NULL DEFAULT '0' COMMENT '最近修改时间，毫秒',
	PRIMARY KEY (`link_key`),
	KEY `idx_from` (`from_event_id`),
	KEY `idx_to` (`to_event_id`),
	KEY `idx_user` (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '事件之间的关系：有证据才连';

CREATE TABLE `kristal_life_event_loose` (
	`segment_id` varchar(40) NOT NULL COMMENT '出处段',
	`topic_idx` smallint(6) NOT NULL COMMENT '话题在段的 topics 里的下标；整理退回的记录用 -1 起往下排',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`local_day` date NOT NULL COMMENT '段挂在用户的哪一天',
	`what` text COMMENT '话题一句话，人物用代号',
	`whose` varchar(8) NOT NULL COMMENT 'me / others / third / shared',
	`reason` varchar(16) NOT NULL COMMENT '为什么不成事件 daily / opinion / heard / others / vague / demoted',
	`consumed` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 整理看过（升格了或决定不升）',
	`created_ms` bigint(20) NOT NULL COMMENT '写入时间，毫秒',
	PRIMARY KEY (`segment_id`, `topic_idx`),
	KEY `idx_user_created` (`account_domain`, `user_id`, `created_ms`) COMMENT '整理：没看过的候补'
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '候补话题：不成事件的话题，只给整理用';

CREATE TABLE `kristal_life_event_chapters` (
	`memory_id` varchar(40) NOT NULL COMMENT '人生叙事的一章（日 / 月 / 年）',
	`event_id` varchar(40) NOT NULL COMMENT '这一章写到的事件',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`unit` varchar(64) NOT NULL COMMENT '章的工作单元，如 day:2026-11-09',
	`role` varchar(8) NOT NULL COMMENT 'main 主线（一章一个）/ side 副线 / mention 提及',
	`start_ms` bigint(20) NOT NULL COMMENT '章的开始时间，毫秒：从事件反查章节时按时间排',
	PRIMARY KEY (`memory_id`, `event_id`),
	KEY `idx_event` (`event_id`, `start_ms`) COMMENT '一个事件被哪些章节写到'
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '叙事章节 ↔ 事件：立意时判定，章节重写时整体替换';

CREATE TABLE `kristal_life_event_state` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`tidied_ms` bigint(20) NOT NULL DEFAULT '0' COMMENT '上次整理完成的时间，毫秒',
	`tidy_batch` varchar(40) DEFAULT NULL COMMENT '上次整理的批次 ID：关系的 origin 用它',
	`updated_ms` bigint(20) NOT NULL COMMENT '最近修改时间，毫秒',
	PRIMARY KEY (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '每个用户的事件线状态：整理到哪了';

-- ---------------- 社交图谱记忆（设计见 docs/internals/social-graph.md） ----------------
-- 人物骨架和关系边在 kristal_persons / kristal_person_relations（source = memory）；
-- 社交记忆卡片在 kristal_memories（memory_type = social_graph，unit = person:<person_id>）；
-- 提取任务的游标在 kristal_consumer_cursors（consumer = social_graph.extract）。

CREATE TABLE `kristal_social_clues` (
	`segment_id` varchar(40) NOT NULL COMMENT '出处段 ID',
	`person_id` varchar(40) NOT NULL COMMENT '归属的人物代号 p_xxx（合并人物时改挂到保留的人物）',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`local_day` date NOT NULL COMMENT '这一段发生在用户当地的哪一天',
	`start_ms` bigint(20) NOT NULL COMMENT '段的开始时间，毫秒：按时间排人物线索',
	`mode` varchar(16) NOT NULL COMMENT '线索来源方式：direct 当面互动 / together 共同经历 / mentioned 对话提及',
	`summary` text COMMENT '这一段里关于该人物或双方互动的完整事实提炼，人物用代号',
	`detail` mediumtext COMMENT 'JSON：{attributes 身份/性格/喜好/外貌细节, relation_signal 关系状态与态度信号, quotes 原话摘录, co_persons 同场关联人物代号, peer_relations 与其他人的关系}',
	`weight` decimal(4, 3) NOT NULL COMMENT '这条线索对认识该人物或这段关系的重要程度 0–1',
	`milestone` tinyint(4) NOT NULL DEFAULT '0' COMMENT '1 = 关系或共同经历的关键节点（相识、重要合作、冲突、转折等）',
	`label_id` varchar(40) NOT NULL COMMENT '出处段的权限配料表',
	`from_person_id` varchar(40) DEFAULT NULL COMMENT '合并前属于哪个人物：合并追溯用',
	`created_ms` bigint(20) NOT NULL COMMENT '写入时间，毫秒',
	PRIMARY KEY (`segment_id`, `person_id`),
	KEY `idx_person` (`person_id`, `start_ms`) COMMENT '一个人物的全部线索按时间排',
	KEY `idx_user_day` (`account_domain`, `user_id`, `local_day`) COMMENT '按用户和日期查线索'
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '社交图谱记忆的线索台账：一段对一个人一条完整线索；段作废时按 segment_id 删除';

CREATE TABLE `kristal_social_graph_state` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`extracted_rev` bigint(20) NOT NULL DEFAULT '0' COMMENT '已落库的最新提取 revision（与线索同事务更新，保证崩溃重跑幂等）',
	`tidied_ms` bigint(20) NOT NULL DEFAULT '0' COMMENT '上次跨角色消歧整理完成的时间，毫秒',
	`tidy_batch` varchar(40) DEFAULT NULL COMMENT '上次整理的批次 ID',
	`updated_ms` bigint(20) NOT NULL COMMENT '最近修改时间，毫秒',
	PRIMARY KEY (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '每个用户的社交图谱记忆状态：提取与整理进度';

-- ---------------- 字段级信封加密（设计见 docs/internals/storage.md §4） ----------------
CREATE TABLE `kristal_user_keys` (
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT '用户',
	`wrapped_dek` text COMMENT '经主密钥包裹后的 256-bit 用户数据密钥密文',
	`key_version` varchar(64) NOT NULL DEFAULT 'v1' COMMENT '包裹所用主密钥标识或版本',
	`created_ms` bigint(20) NOT NULL COMMENT '创建时间，毫秒',
	PRIMARY KEY (`account_domain`, `user_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '用户级信封加密数据密钥（注销时物理删除）';

-- ---------------- 单机部署（没配 Redis、Milvus 时用；配了的部署这几张表是空的） ----------------
CREATE TABLE `kristal_tokens` (
	`token` varchar(128) NOT NULL COMMENT '短期令牌',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT 'userid',
	`body` text COMMENT 'JSON：令牌记录',
	`expires_ms` bigint(20) NOT NULL COMMENT '过期时间，毫秒',
	PRIMARY KEY (`token`),
	KEY `idx_user` (`account_domain`, `user_id`),
	KEY `idx_expires` (`expires_ms`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '短期令牌（单机部署；有 Redis 时在 Redis）';

CREATE TABLE `kristal_tickets` (
	`ticket_id` varchar(64) NOT NULL COMMENT '票据',
	`read_id` varchar(64) NOT NULL COMMENT '同一次读取发出的票据是一组',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT 'userid',
	`body` mediumtext COMMENT 'JSON：票据',
	`expires_ms` bigint(20) NOT NULL COMMENT '过期时间，毫秒',
	PRIMARY KEY (`ticket_id`),
	KEY `idx_read` (`read_id`),
	KEY `idx_user` (`account_domain`, `user_id`),
	KEY `idx_expires` (`expires_ms`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '读取票据（单机部署；有 Redis 时在 Redis）';

CREATE TABLE `kristal_nonces` (
	`nonce_key` varchar(191) NOT NULL COMMENT 'AK + nonce',
	`expires_ms` bigint(20) NOT NULL COMMENT '过期时间，毫秒',
	PRIMARY KEY (`nonce_key`),
	KEY `idx_expires` (`expires_ms`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '签名防重放（单机部署；有 Redis 时在 Redis）';

CREATE TABLE `kristal_leases` (
	`name` varchar(64) NOT NULL COMMENT '租约名，如 standalone',
	`holder` varchar(128) NOT NULL COMMENT '持有者：主机-进程-随机串',
	`expires_ms` bigint(20) NOT NULL COMMENT '到期时间，毫秒；持有者定期续期',
	PRIMARY KEY (`name`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '租约：单机部署只允许一个进程';

CREATE TABLE `kristal_vectors` (
	`chunk_id` varchar(64) NOT NULL COMMENT 'memory_id:块序号',
	`account_domain` varchar(64) NOT NULL COMMENT '账号域',
	`user_id` varchar(128) NOT NULL COMMENT 'userid',
	`memory_type` varchar(64) NOT NULL COMMENT '记忆类型',
	`memory_id` varchar(40) NOT NULL COMMENT '记忆',
	`chunk` int(11) NOT NULL COMMENT '第几块',
	`level` varchar(32) NOT NULL COMMENT '类型自定义的过滤维度',
	`period` varchar(32) NOT NULL COMMENT '周期',
	`start_ms` bigint(20) NOT NULL COMMENT '开始时间，毫秒',
	`end_ms` bigint(20) NOT NULL COMMENT '结束时间，毫秒',
	`label_id` varchar(64) NOT NULL COMMENT '配料表',
	`version` int(11) NOT NULL COMMENT '记忆版本',
	`vector` mediumtext COMMENT 'float32 向量的 base64',
	PRIMARY KEY (`chunk_id`),
	KEY `idx_user_type` (`account_domain`, `user_id`, `memory_type`),
	KEY `idx_memory` (`memory_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '记忆向量（没配 Milvus 时用：按用户暴力检索）';
