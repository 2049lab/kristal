# 基础设施：组件选择、部署档位、连接层

Kristal 只依赖接口（`domain/ports.py` 和各仓储协议），具体组件按配置选：**配了哪个就用哪个，没配的用默认**。
代码：`starter/infra.py`（按配置建连接，懒加载）、`starter/runtime.py`（`resolve_plan` 推出档位、组装运行时）、
`infrastructure/clients/`（各组件的薄封装）。

## 1. 组件选择

| 组件 | 配了 | 没配时的默认 | 配置 |
|---|---|---|---|
| 数据库 | MySQL 5.6+ | SQLite 文件 `{KRISTAL_DATA_DIR}/kristal.db` | `KRISTAL_MYSQL_*`；`KRISTAL_SQLITE_PATH` |
| 文件存储 | S3 兼容存储（AWS、MinIO、OSS 等） | 本地目录 `{KRISTAL_DATA_DIR}/files`，地址由本服务签名 | `KRISTAL_S3_*` |
| 记忆向量 | Milvus | 数据库里的 `vectors` 表，按用户暴力检索（装了 numpy 自动加速） | `KRISTAL_MILVUS_URI` 等 |
| 去重、锁、计数 | Redis | 进程内 | `KRISTAL_REDIS_URL` |
| 令牌、票据、nonce | Redis | 数据库 | 同上 |
| 任务队列 | Redis Streams | 进程内队列 + 巡检（重启后从数据库补回没做完的活） | 同上 |
| 生成模型 | OpenAI 兼容接口 | 没有默认：没配就启动报错并说明怎么配 | `kristal.toml`、`OPENAI_API_KEY`（[llm.md](llm.md)） |
| 大模型调用上报 | langfuse | 不上报 | `KRISTAL_LANGFUSE_*` |

## 2. 部署档位

| 档位 | 什么时候 | 约束 |
|---|---|---|
| 内存 | `KRISTAL_STORAGE=memory` | 全在进程内存，不持久；只用于单测和演示 |
| 单机（standalone） | 没配 Redis | 启动时在数据库里抢单实例租约（`leases` 表，持有者每 10 秒续期，30 秒过期）；抢不到拒绝启动。持有者是本机上已经不在的进程时直接接管 |
| 多实例（cluster） | 配了 Redis | 必须是 MySQL（SQLite 只能一个进程写）、必须配 S3（本地目录在实例之间不共享）；任务走 Redis Streams，多个实例共同消费 |

不合法的组合启动即失败，并说明怎么改（如配了 Redis 却用 SQLite、多实例没配 S3、单机用 `KRISTAL_PIPELINE=redis`）。
启动日志打印推出的方案，如 `deployment=standalone storage=sqlite(~/.kristal/kristal.db) pipeline=local`；
`/healthz` 也返回它。

进程形态：

- `kristal serve`：HTTP 接口，同时在进程内做后台处理（单机的进程内队列和巡检；多实例的 Redis 队列消费和巡检）；
- `kristal worker`：只做后台处理、不对外提供接口，多实例部署时单独扩容用；web 实例可以用 `KRISTAL_WORKER_ENABLED=false`
  只收不做；
- 库形态（`from kristal import Kristal`）：和 `kristal serve` 同一套运行时，不经过网络。

## 3. 连接层的约定

- **懒加载**：构造不触网，第一次用到才建连接；没配置的组件不建。
- **前缀**：表名、Redis 键、对象 key、集合名都经各自客户端的 helper 加配置的前缀（默认 `kristal_` / `kristal`），
  不手写；同一个库、同一个 Redis 可以给多套部署共用。
- **超时**：每个外部调用都有超时；MySQL 连接借出前探活、定期换新，代理静默断开的连接不会卡住线程。
- **fork 安全**：MySQL 连接池在 fork 出的子进程里重建，不复用父进程的 socket。
- **MySQL**：SQLAlchemy Core + PyMySQL，不用 ORM；占位符 `%s`，SQL 里的字面 `%` 写成 `%%`；二进制列经 hex 文本读写；
  撞上死锁整体重做（[storage.md §3](storage.md#3-多副本下的写入)）。
- **SQLite**：标准库 `sqlite3`，WAL 模式，整个进程共用一条连接加锁；执行前把仓储里的 MySQL 方言翻译过去。
- **Redis**：`redis://` 地址直连；所有键带 TTL，丢了只影响一次登录、一次读取或多投一次任务，不影响正确性。
- **S3**：签名在本地计算（SigV4），支持 path / virtual 两种寻址；`endpoint` 给服务端自己读写和 ffmpeg 用（可以是内网域名），
  `public_endpoint` 签给调用方和模型服务的地址。
- **本地文件存储**：上传、下载地址是本服务的 `/files/{blob_id}?expires=…&sig=…`，HMAC 签名，密钥在数据目录里。

## 4. 验证

- 默认的测试（`python -m pytest`）不需要任何基建；
- `KRISTAL_TEST_STORAGE=sqlite` / `mysql` 把整套用例跑在 SQLite / MySQL 上，`KRISTAL_TEST_REDIS_URL` 测 Redis 实现，
  `KRISTAL_TEST_CLUSTER=1` 起真实进程测多实例部署（[testing.md](testing.md)）。
