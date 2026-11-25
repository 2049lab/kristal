# mock 数据：一个能直接看懂的故事

内存存储（默认）下服务启动时加载这里的数据（`MEM_SERVER_MOCK_DATA_DIR` 可以换目录），之后所有读写都在内存里，**重启即恢复成这里的样子**；MySQL 存储下用 `python scripts/seed_mock.py` 写一次。数据全部虚构；AK/SK 是 mock 专用的明文假值，只在本地联调用。

最方便的试法：启动服务后打开 <http://127.0.0.1:8000/api/mem/playground>，按流程一步步点。

## 角色

账号域 `demo` 里有 **3 个 app、2 个用户**：

| app | 是什么 | `trust` | 能读别的 app 的什么（`read_scopes`） | AK | SK |
|---|---|---|---|---|---|
| `recorder` 会议录音 | 录会议和通话，自动转写 | 第一方 | 不读别人的 | `ak_mock_recorder` | `sk_mock_recorder_not_secret` |
| `assistant` AI 助理 | 用户和它聊工作、生活 | 第一方 | `media/recording.*`、`conversation/*`、`document/*` | `ak_mock_assistant` | `sk_mock_assistant_not_secret` |
| `sayver` Sayver | 全天候录音产品（接入方联调用，没有预置数据） | 第一方 | 全部 | `ak_mock_sayver` | `sk_mock_sayver_not_secret` |

| 用户 | 是谁 | 数据 |
|---|---|---|
| `u_alice` | 林小雨，A 项目的工程师 | 主角：3 段录音、2 段和助理的对话、7 个人物 |
| `u_bob` | 周小北 | 只有 1 段聊天，用来演示用户隔离 |

用 AK/SK 调用时带 `X-App-Key` + `X-User-Id`（默认 relaxed 模式不校验签名）。第三方 app 的场景用管理接口现场注册一个（`X-Admin-Token` 任意非空值）。

## 林小雨的一周

| 时间 | 发生了什么 | 数据 |
|---|---|---|
| 周一 | 项目周会：张三答应周五前给检索方案结论；她自己倾向混合检索；一个**没认出来的人**说对比数据他来准备 | `itm_101`（录音 app，密级 `app`） |
| 周三 | 方案评审：还是那个没认出来的人汇报了对比数据，张三拍板用混合检索 | `itm_102`（录音 app） |
| 周四 | 接到银行客服电话，报了卡号后四位 | `itm_103`（录音 app，密级 **`once`**） |
| 周四 | 和 AI 助理准备周五的汇报，提到张三、李四，还说了 GitHub 账号；**最后一条消息里有测试手机号，密级 `session`** | `itm_201`（助理，会话 ID `chat-20261106-review`） |
| 周五 | 让 AI 助理订餐厅：下周三和妈妈吃饭，妈妈不吃辣 | `itm_202`（助理） |

上面这些预置原文不进入观察层（`processing.segmenting` 为 `skipped`），用来演示读取、授权、社交图谱。

## 林小雨的录音：从转写到人生叙事（`story.json`）

人生叙事的故事由现场写入的数据生成（不预置 Segment 和记忆）：`story.json` 是录音 app 对林小雨 11 月 9–11 日随身录音的转写，身份已由业务方对齐（`person_id`）。用 `MEM_SERVER_PIPELINE=local`（或 `mq`）启动后写入，几秒到几分钟（取决于尾部静默期和模型）后就能用 `POST /v1/context:query` 读到每天的叙事。

| 步骤 | 内容 | 演示什么 |
|---|---|---|
| 周一上午 | 周会，一段录音被切成 3 个文件 | 和文件边界无关：3 个文件合成 1 段 |
| 周一午饭 | 和张三聊起大学雨天、面包店的梦想 | 谈天说地：叙事里写成“聊起”，不写成当天发生的事 |
| 周二晚上 | 和妈妈通电话，结尾的文件先到 | 乱序到达：按发生时间排列 |
| 周三上午 | 方案评审 | 叙事承接周一的周会 |
| 周三傍晚 | 和李四散步：楼下的橘猫、想学画画 | 小确幸、对未来的打算 |
| 周三（修正） | 评审录音的转写被修正后覆盖写入 | 旧段作废、新段生成，当天叙事随之更新 |

单测（`tests/test_pipeline.py`）、SIT 验收（`scripts/sit_e2e.py`）都用这份故事；转换代码在 `src/mem_server/infrastructure/mock/story.py`。

### 社交图谱（`u_alice`）

| 人物 | 是谁 | 来源 | 说明 |
|---|---|---|---|
| `p_1` | 林小雨（本人） | 用户 | 有声音样本 |
| `p_2` | AI 助理（agent） | 调用方 | 对话里的 assistant |
| `p_3` | 张三，别名“三哥”“张总”，上级 | 用户 | 有声音、人脸样本 |
| `p_4` | 李四，同事 | 推断 0.86 | 从对话文字里认出来的 |
| `p_5` | **还不知道是谁** | 推断 0.55 | 周一、周三两场会都出现的同一个声音，**用来演示订正** |
| `p_6` | 王丽，别名“妈妈” | 用户 | 家人 |
| `p_7` | 银行客服 | 推断 0.6 | — |

关系：我 → 张三（上级）、我 → 王丽（妈妈）、我 → 李四（同事，推断）、张三 → 李四（同事，推断）。

### 权限

只有一条设置 `perm_1`：录音 app 的会议录音（`media/recording.meeting`）→ AI 助理，一直允许。所以助理能直接读会议；银行来电不在这条设置里，又是 `once`，读的时候要确认。

## 照着试

| 想看什么 | 怎么调 | 预期 |
|---|---|---|
| 权限设置放行 + 说话人归属 | 助理 `GET /v1/items/itm_101` | 直接返回，`attributions` 里是 张三 / 我 / （没名字的 `p_5`） |
| 需要确认 → 批准 → 取回 | 助理 `GET /v1/items/itm_103` → `tickets:approve` → `tickets/{id}:read` | 先被挡住，批准“仅一次”后取回 |
| 会话消息 | 助理 `GET /v1/items/itm_201`，带 / 不带 `session_id=chat-20261106-review` | 不带时 `m3` 只留占位 |
| 没有资格 | 录音 app `GET /v1/items/itm_201` | 404 |
| 订正“这段是王五” | `POST /v1/person/attributions:assign` `{"item_id":"itm_101","locator":{"time_ms":[10000,14500]},"new_person":{"name":"王五"}}`，再把 `p_5` 合并进王五 | 两场会一起改，`itm_101`、`itm_102` 的说话人显示王五 |
| 写入带身份的录音 | 上传文件 → `POST /v1/items:batch`，`participants[].person_id` 填已比对出的人物 | 给了 `person_id` 的直接归属；`role: user` 是本人；其他的不归属、不建人，成段时写成“其他人” |
| 用户隔离 | 用 `X-User-Id: u_bob` 读 `itm_201` / `itm_301` | `itm_201` 404，`itm_301` 能读 |

## 文件

| 文件 | 内容 |
|---|---|
| `apps.json` | 2 个 app 和 AK/SK |
| `profiles.json` | 两个 app 的 App Profile |
| `types.json`、`origins.json` | 标准 subtype、标准 origin 清单 |
| `items.json` | 6 条原文（`u_alice` 5 条，`u_bob` 1 条） |
| `blobs.json` | 录音文件、张三的照片、本人的声音样本 |
| `persons.json`、`samples.json`、`relations.json`、`attributions.json` | 社交图谱：人物、样本、关系、原文上的归属 |
| `permissions.json` | 1 条权限设置 |
