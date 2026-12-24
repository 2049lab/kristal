# 测试与验收

管每一层怎么测、真实基建怎么验收、怎么压测。命令汇总见 [AGENTS.md §7](../../AGENTS.md)。

## 1. 单测和端到端（`tests/`）

默认的 `python -m pytest` 不需要任何基建：内存存储、mock 模型、宽松认证（`tests/conftest.py` 隔离了本机的 `.env`、
`kristal.toml` 和 `OPENAI_API_KEY`）。

| 文件 | 测什么 |
|---|---|
| `test_domain.py`、`test_domain_pipeline.py` | 读取判定、权限设置、写入校验、时区与周期、Unit 展开、切段、配料表、提示词的输出解析 |
| `test_application.py` | 各用例：写入、thread、发生时间、删除规则、身份比对、读取与授权 |
| `test_pipeline.py`、`test_idempotent_tasks.py` | 生产链路端到端（假时钟手动驱动）：多文件合段、重复投递、覆盖、尾部静默、密级变严、注销、上下文包、扩展不改编排 |
| `test_item_deletion.py` | 删除原文的级联：过去的日子 / 正在录音时删除、删除后读不到、删后再写、和 T2 / 覆盖 / 并发删除 / 并发写入交错、巡检兜底、flush、社交图谱撤回；墓碑的仓储契约（内存、SQLite、MySQL）和没有墓碑列时的兼容 |
| `test_life_events.py`、`test_persons.py`、`test_profiles.py`、`test_speaker_bindings.py`、`test_interpretation.py` | 人生事件、人物、画像、说话人绑定、画像解读 |
| `test_api_e2e.py`、`test_platform_chains.py` | HTTP 层：信封、错误码、签名、根路径、令牌；管理、配置、文件（签名地址）、票据、权限设置、审计 |
| `test_pipeline_repo.py`、`test_person_repo.py`、`test_life_events.py` | 仓储契约：内存、SQLite、MySQL 跑同一套 |
| `test_standalone.py` | 部署档位推导、单机持久、重启补活、单实例租约、kill -9 后重启、命令行 |
| `test_library.py`、`test_packaging.py` | 库形态 `Kristal`、`KristalClient`、Milvus Lite；只装核心包（挡掉全部可选依赖）也能跑 |
| `test_adapters.py` | 模型、向量、精排客户端（重试、限速、格式）；Redis 上的短期状态；死锁重做 |
| `test_infrastructure.py`、`test_telemetry.py` | 连接层的离线部分、配置解析；日志和 langfuse 上报 |
| `test_boundary.py`、`test_no_dotted_fields.py` | 分层依赖方向、只导入声明过的依赖；字段名不带点 |

## 2. 换存储再跑一遍

| 开关 | 效果 |
|---|---|
| `KRISTAL_TEST_STORAGE=sqlite` | 服务层、HTTP 层的用例换成真实的 SQLite 库（写入示例数据）；只对内存实现有意义的少数用例跳过 |
| `KRISTAL_TEST_STORAGE=mysql` + `KRISTAL_TEST_MYSQL_URL=mysql://用户:密码@主机:端口/空库` | 同上，换成 MySQL；表名加 `kt_` 前缀，用例之间清空 |
| `KRISTAL_TEST_MYSQL_URL` | 仓储契约用例加上 MySQL 一份 |
| `KRISTAL_TEST_REDIS_URL` | Redis 上的锁（Lua）、任务认领用真实 Redis |
| `KRISTAL_TEST_CLUSTER=1`（加上 MySQL、Redis、S3 的地址） | `test_cluster.py`：起两个 `kristal serve` 共用一套基建：令牌和文件跨实例、写入分散到两个实例、杀掉一个实例后另一个做完、每天一篇不重复、web 实例加单独的 `kristal worker`、注销清干净 |

CI（`.github/workflows/ci.yml`）跑 Python 3.11 / 3.12 × 内存 / SQLite，再跑一遍 MySQL + Redis。

## 3. 全流程验收（`scripts/flow_check.py`）

对一个刚启动、加载了示例数据的服务跑一遍主要流程（接入、写入、读取、授权、人物、注销）；脚本自己签名，strict 模式也能跑。
按 `healthz` 的 `pipeline` 分别验收：`off` 时 segmenting=skipped，`local` / `redis` 时等录音写成叙事。

```bash
KRISTAL_STORAGE=memory KRISTAL_MOCK_DATA_DIR=tests/fixtures/mock_data KRISTAL_LLM_PROVIDER=mock \
KRISTAL_ADMIN_TOKEN=flow-check KRISTAL_PIPELINE=local KRISTAL_PIPELINE_SILENCE_SECONDS=3 \
KRISTAL_PIPELINE_DEBOUNCE_SECONDS=3 KRISTAL_PORT=8000 kristal serve &
python scripts/flow_check.py --base http://127.0.0.1:8000
```

数据库存储下用 `KRISTAL_SEED_MOCK_DATA=true` 代替 `KRISTAL_MOCK_DATA_DIR`（库要是空的）。

## 4. 压测

| 脚本 | 测什么 | 核对 |
|---|---|---|
| `load_test.py delivery` | Redis 队列 + 去重 + 锁：多个生产者对热点对象发信号 | 不丢更新、同一对象从不并发执行、去重合并比例、追平延迟 |
| `load_test.py pipeline` | 完整链路（内存仓储、慢一点的 mock 模型）：多用户并发写、热点素材线、并发读；`--chaos` 模拟积压和重复投递 | 每个用户的账本（段数、revision 连续、游标追平、无脏标记、日 / 月 / 年、原文都 done）、读写零错误、排队时间 |
| `load_test.py persons` | 真实基建（MySQL + Redis + S3 + 多个 worker 或 `--embedded N` 个服务实例）：每个用户同时写入、比对、反方向合并、订正、覆盖、读 | 每个用户一个本人、重定向一跳无环、各表只指向自己的人物、订正不被覆盖、比对单都完成、没有死锁和反复失败、注销零残留 |
| `standalone_stress.py` | 单机部署（SQLite）：多个线程给多个用户并发写对话 | 每条都处理完、每个用户的叙事齐全、没有错误日志 |
| `read_bench.py` | 读接口吞吐：多线程持续打上下文包、带问题检索、叙事列表、人物、变更流；`--base` 可以给多个实例 | 次数、错误、每类的 p50 / p95 / p99 |

参考数字（一台笔记本，mock 模型）：pipeline 30 个用户约 25 秒跑完；单机读吞吐约 80 次/秒（WARNING 日志）、
约 45 次/秒（INFO 日志）；多实例 1 / 2 / 3 个约 95 / 125 / 150 次/秒。

## 5. 叙事质量

改提示词措辞要附评测结果（[prompts.md](prompts.md)）：用同一批转写在改前、改后各生成一遍，对比叙事的事实准确、
有没有编造、AI 味和可读性。公开基准（LoCoMo、LongMemEval）的评测在规划中。
