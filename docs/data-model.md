# 数据结构

所有对象的字段都在这里。含义和规则见[概念与规则](concepts.md)，调用方式见[接口文档](api.md)。

| 对象 | 用途 |
|---|---|
| [Item](#item) | 一条原文数据 |
| [payload](#payload) | Item 的内容，按 kind 区分 |
| [ContentBlock](#contentblock) | 对话、文档共用的内容块 |
| [Context](#context) | 给 LLM 的说明 |
| [Blob](#blob) | 文件 |
| [Observation](#observation) | 观察：一个标的物清洗后的内容 |
| [Segment](#segment) | Observation 按时间切开的一段 |
| [Memory](#memory) | 记忆，所有类型共用的结构 |
| [ContextPackage](#contextpackage) | 上下文包 |
| [LifeTimelineStatus](#lifetimelinestatus) | 人生叙事的生产状态 |
| [Locator](#locator) | 指向原文中的位置 |
| [Withheld](#withheld) | 需要确认的数据的汇总 |
| [Person](#person) | 社交图谱里的人物 |
| [PersonSample](#personsample) | 人物的样本：照片、声音、形体 |
| [Relation](#relation) | 人物之间的关系 |
| [Attribution](#attribution) | 原文里某段话、某个行为归属到哪个人物 |
| [Permission](#permission) | 权限设置 |
| [AppProfile](#appprofile) | app 的背景和配置 |
| [TypeDefinition](#typedefinition) | 注册的类型 |
| [App](#app) | app 注册信息 |
| [Change](#change) | 变更记录 |
| [AuditRecord](#auditrecord) | 审计记录 |

## 类型约定

| 写法 | 含义 | 例子 |
|---|---|---|
| `string` | 字符串 | `"demo"` |
| `integer` | 整数 | `72` |
| `number` | 数字，可以有小数 | `5.2` |
| `boolean` | 布尔值 | `true` |
| `time` | 时刻：字符串，ISO 8601，**必须带时区**（`Z` 或 `±HH:MM`），只表示“哪一刻”。服务返回的时间一律是 UTC（`+00:00`）；请求里的查询范围等可以用任意时区 | `"2026-11-05T16:00:00+08:00"` |
| `local_time` | 发生时间：调用方写入的“这件事什么时候发生”。格式固定为 `YYYY-MM-DDTHH:MM[:SS[.ffffff]]±HH:MM`，偏移是**这件事发生时用户所在地**的时区（−12:00 ~ +14:00）；**`Z` 和不带偏移的写法都会被拒收**（[规则](concepts.md#时间和时区)）。读取原文时按写入的原样返回，保留用户当地的偏移 | `"2026-11-05T16:00:00+08:00"`、`"2026-11-05T09:00:00+01:00"` |
| `enum` | 字符串，只能取说明里列出的值 | `"app"` |
| `object` | JSON 对象，键由调用方决定 | `{ "cwd": "/tmp" }` |
| `json` | 任意 JSON 值：对象、数组、字符串、数字、布尔或 `null` | — |
| `X[]` | X 的数组 | `string[]`：`["a", "b"]` |
| `[integer, integer]` | 两个整数组成的数组，表示起止 | `[120000, 135000]` |
| `map<string, X>` | 对象，键是字符串，值是 X | `{ "术语": "解释" }` |
| 对象名 | 本文定义的对象，点击跳转 | [Context](#context) |

每张字段表都有“字段、类型、必填、说明”四列。

“必填”一列：

| 取值 | 调用方提供的对象（请求） | 服务返回的对象（响应） |
|---|---|---|
| **是** | 必须提供 | 一定返回；说明里写了可以为 `null` 的，值可能是 `null` |
| **否** | 可以不提供 | 可能不返回 |
| **条件** | 在说明写的条件下必须提供 | 在说明写的条件下才返回 |

**引用 app 的字段**：

- `app_id` 是 app 的唯一标识：平台注册时指定的一个英文短字符串，如 `"watch"`、`"macos-assistant"`，不会变，程序里用它。
- app 的显示名是 [App](#app) 的 `name`，如 `"手表"`、`"Mac 助理"`，可以改，给用户看。
- 其他对象引用 app 时，字段名是 `<角色>_app_id`，值就是 `app_id`。**服务返回的对象里，每个 `<角色>_app_id` 旁边都同时返回 `<角色>_app_name`**（返回时那个 app 当前的 `name`），读取方弹窗、设置页直接展示，不用再查。请求里只传 `_app_id`。

| 角色 | ID 字段 | 显示名字段（只在响应里） |
|---|---|---|
| 写入方：写入这条数据的 app | `owner_app_id` | `owner_app_name` |
| 读取方：权限设置授权给的 app | `grantee_app_id`，`"*"` 表示账号域内所有 app | `grantee_app_name`，`"*"` 时不返回 |
| 执行方：审计里执行这次操作的 app | `actor_app_id` | `actor_app_name` |

---

## Item

**写入时由调用方提供：**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | `string` | 是 | 信封（公共字段）的版本，当前 `"1.0"` |
| `kind` | `enum` | 是 | `conversation` / `document` / `media` / `event` / `custom` |
| `kind_version` | `string` | 是 | 这个 kind 的 payload 公共结构版本，当前 `"1"` |
| `subtype` | `string` | 是 | 如 `health.heart_rate`；标准名字或 `x.<app_id>.<名字>`（[规则](concepts.md#subtype这是什么数据)） |
| `type_version` | `string` | 否 | 按这个 subtype 注册的哪个版本（[TypeDefinition](#typedefinition) 的 `version`）写的；不传按这个类型的**默认版本**校验。默认版本只在兼容扩展时自动前移；不兼容的新版本要调用方显式声明才用，过渡期结束、平台提前通知后才切为默认 |
| `external_id` | `string` | 是 | 调用方给这条数据的 ID，`(账号域, user_id, app, kind)` 下唯一，用于去重和更新 |
| `thread_id` | `string` | 否 | 标的物归组，最长 128：同一写入方、同一 `thread_id` 的 Item 归入同一条 [Observation](#observation)，如一段长录音拆成的多个文件。同一 thread 内 kind 和 subtype 必须相同；写入后不能改。不传时 `conversation`、`document`、`media`、`custom` 为 `external_id`，`event` 由服务按 subtype 归成一条线（[规则](concepts.md#62-观察层item--segment--observation)） |
| `source` | [Source](#source) | 否 | 数据最初产生在哪 |
| `occurred_at` | `local_time` | 是 | 发生时间，决定它在时间线上的位置和算用户的哪一天，所有 kind 都必填。照片用拍摄时间，录音用录制开始时间（拆成多个文件时是这个文件的开始时间），会话用开始时间，文档用采集或编辑的时间 |
| `visibility` | `enum` | 否 | 密级：`once` / `session` / `app` / `domain`，是这条数据的默认值（[规则](concepts.md#52-密级-visibility一条数据默认能传多远)）；不传由服务判定。`session` 只对 `conversation` 有效 |
| `context` | [Context](#context) | 否 | 这一条的说明 |
| `metadata` | `object` | 否 | 业务自定义字段，交给 LLM 时一并提供 |
| `payload` | `object` | 是 | 结构由 `kind` 决定，见 [payload](#payload) |

写入方 app 由认证信息确定，不用填。

**读取时服务额外返回：**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item_id` | `string` | 是 | 服务生成的 ID，前缀 `itm_` |
| `owner_app_id` | `string` | 是 | 写入方的 `app_id` |
| `owner_app_name` | `string` | 是 | 写入方的显示名 |
| `version` | `integer` | 是 | 修改次数，从 1 开始，内容每被覆盖一次加 1。只保留最新内容，没有历史版本可读 |
| `visibility` | `enum` | 是 | 这条数据实际的密级（服务判定或收紧后的结果）。各读取方能不能读，还取决于各自的权限设置 |
| `visibility_source` | `enum` | 是 | `declared` 调用方声明（包括用了 Profile 的 `default_visibility`）/ `adjusted` 非 `conversation` 声明了 `session`，收紧为 `once` / `default` 没有声明，按默认的 `app` |
| `created_at` | `time` | 是 | 首次写入时间 |
| `updated_at` | `time` | 是 | 最近一次被覆盖的时间 |
| `thread_id` | `string` | 是 | 实际归入的 thread；没传时是默认值 |
| `observation_id` | `string` | 条件 | 归入的 Observation，进入观察层后有 |
| `processing` | [Processing](#processing) | 是 | 异步处理的进度 |
| `attributions` | [Attribution](#attribution)`[]` | 是 | 这条原文里的说话人、提到的人、出场的人分别是谁；还没识别时为空数组 |

### Source

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `origin` | `string` | 否 | 产生数据的系统或设备类型，如 `claude_code`、`apple_watch`；命名规则同 subtype（[规则](concepts.md#source数据最初产生在哪)） |
| `device_id` | `string` | 否 | 具体哪台设备，调用方生成，同一台设备保持不变，原始标识要先哈希 |

### Processing

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `segmenting` | `enum` | 是 | 进入观察层：`running` 已交给所属 Observation、所在段还没闭合；`done` 已全部进入闭合的 Segment；`skipped` 这类数据暂不进入观察层（还没接入的 kind，没有转写的音频） |

取值是 `pending` / `running` / `done` / `failed` / `skipped`。记忆在 Segment 之上异步构建，不按单条 Item 记进度。

---

## payload

### conversation
样例：[conversation-agent-session.json](examples/items/conversation-agent-session.json)、[conversation-transcript-meeting.json](examples/items/conversation-transcript-meeting.json)（只有转写、没有录音：每句话一条消息，`at` 是这句话的时间）、[conversation-transcript-ambient.json](examples/items/conversation-transcript-ambient.json)（只区分用户本人和其他人：本人 `role: user`，其余 `role: participant`、不带 `sender`）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `title` | `string` | 否 | 标题 |
| `context_info` | `object` | 否 | 这段对话的背景，字段不固定。如 Agent 会话的 `cwd`、`git_branch`，会议的 `location` |
| `participants` | [Participant](#participant)`[]` | 否 | 说话人标签 → 身份的声明表（多人转写用）：每个文件声明一次，消息的 `sender.id` 引用这里的 `id`，`person_id` 写在这里就不用每句都写。传了时 `sender.id` 必须出现在表里；和消息上的 `sender.person_id` 冲突时以消息为准；再次写入时不带 `participants` 就沿用上一次的，带了就整个替换（[规则](concepts.md#83-人物从哪来)）。agent 会话等不需要认人的对话不传 |
| `messages` | [Message](#message)`[]` | 是 | 消息列表。同一 `external_id` 多次写入时按消息 `id` 合并：新消息追加，已有消息内容变了就覆盖 |

按 subtype 选用的场景（[concepts 当前支持范围](concepts.md)）：`transcript.*` 是录音转写（每句话一条消息，按说话的停顿和时长切段）；`agent.session` 是用户和 AI 助手的一次会话（一次会话一段，太长时按条数切；`assistant` 的话归到这个 app 的 agent 人物，`system`、`tool` 消息不进入观察层）。消息格式三者相同。

每条 `conversation` 都是一段完整的对话流，服务不处理会话之间的关系。来源有分叉、撤销等情况时（如 Codex 的 fork、Cursor / Claude Code 的 checkpoint 回退重聊），由调用方整理成各自完整的对话流，用新的 `external_id` 分别写入（可在 `context_info.forked_from` 记录源会话）；公共的历史在两条里各出现一次，构建记忆时按事实去重。

**接入各类 Code Agent 的转换约定（由调用方采集侧完成薄转换）：**
- **角色与厂商私有内容块归一化**：Kristal 的 `content` 固定只接受六种标准 [ContentBlock](#contentblock)（`text` / `image` / `audio` / `video` / `file` / `json`），不接受各厂商 API 私有的块类型。采集端写入前需做薄映射：
  - **Anthropic / Claude Code 原始日志**：将 `assistant` 消息中的 `thinking` 块提到消息顶层 `thinking`、`tool_use` 块转为 `tool_calls[]`；**将原始报文中挂在 `role: "user"` 下的 `tool_result` 块转为独立的 `role: "tool"` 消息（带 `tool_call_id`、`is_error`）或填回对应 `tool_calls[].output`**——切勿保留为 `role: "user"`，否则终端长输出会被当成用户本人的发言进入观察层和记忆；
  - **OpenAI / Codex / MCP / LangChain 原始日志**：`reasoning` 映射到 `thinking`，`function_call` 映射到 `assistant` 的 `tool_calls[]`（纯工具调用轮 `content` 传 `[]`），`function_call_output` / `tool` 消息映射为 `role: "tool"` + `tool_call_id` + `content`。
- **时间戳换算**：原始日志中的 UTC `Z` 时间或毫秒时间戳，写入前由调用方统一转换为当时用户所在时区偏移的 `local_time`（如 `+08:00`）。
- **超长重度编程会话（单条 Item 上限 `2 MiB`）**：会话体积接近上限时，换用新的 `external_id`（如 `sess-1:part-2`）并传入**相同的 `thread_id`（如 `"sess-1"`）**分片续写，观察层会自动归入同一条 Observation；单次超大文件读取或长终端日志也可先上传为 [Blob](#blob)，在消息里用 `type: "file"` 引用。

#### Message

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `id` | `string` | 是 | 会话内稳定且唯一，由调用方生成 |
| `role` | `enum` | 是 | `user` 用户本人 / `participant` 其他人（包括未识别的说话人）/ `assistant` / `system` / `tool` |
| `sender` | [Sender](#sender) | 否 | 具体是谁说的，多人对话时用 |
| `message_type` | `string` | 否 | 消息性质，按来源原样，如 `prompt`、`command`、`queued`、`answer`、`compact`、`system` |
| `at` | `local_time` | 是 | 发送时间，决定这条消息在时间线上的位置和算用户的哪一天 |
| `content` | [ContentBlock](#contentblock)`[]` | 是 | 正文，可以为空数组（如只有工具调用） |
| `thinking` | `string` | 否 | 思考过程，来源有明文时才有 |
| `tool_calls` | [ToolCall](#toolcall)`[]` | 否 | 这条消息里的工具调用（如内联在 `assistant` 消息上的调用与返回） |
| `tool_call_id` | `string` | 否 | `role` 为 `tool` 时关联对应的 `ToolCall.id`（兼容 OpenAI / MCP / LangChain 等将工具输出拆成独立 `tool` 消息的格式） |
| `is_error` | `boolean` | 否 | `role` 为 `tool` 时标记该次工具返回是否为错误 |
| `model` | `string` | 否 | 生成这条消息的模型标识，如 `claude-sonnet-4` |
| `usage` | `object` | 否 | 这条消息的 Token / 开销统计（如 `input_tokens`、`output_tokens`），按来源原样保存 |
| `visibility` | `enum` | 否 | 这条消息的密级，取值同 Item，只能比 Item 更严；比 Item 宽时自动收紧到 Item 的密级 |

**读取时服务额外返回：**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `withheld` | `boolean` | 否 | 只有需要确认的消息才有，值为 `true`。这时消息只保留 `id`、`role`、`at`，`content` 为空数组，其他字段不返回 |
| `ticket` | `string` | 条件 | `withheld` 为 `true` 时有：这条消息所在那一组的票据 ID |

```json
{ "id": "m5", "role": "user", "content": [], "withheld": true, "ticket": "tk_2" }
```

#### Sender

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `id` | `string` | 是 | 这个人在**本条 Item 内**的标识，如 `s1`、`spk_2`。同一个人的多条消息保持一致，不同的人（包括同名的人）必须不同 |
| `name` | `string` | 否 | 显示名，可以重名；未识别时可以是“说话人 1” |
| `person_id` | `string` \| `null` | 否 | 调用方认为这是社交图谱里的哪个人物，作为 `imported` 归属。三种写法：**带值**是这次声明的身份；**显式 `null`** 表示认不出（之前声明过的身份撤回，改回“其他人”）；**不带**表示这次没有新判断，沿用这条素材线上这个 `id` 之前声明过的身份，从没声明过就没有归属、成段时写成“其他人”。同一条原文里同一个 `id` 只要有一句写了就行，不用每句都写；多句写得不一样时以最后一次为准。身份变了时服务回填同一条素材线里之前的句子（[规则](concepts.md#83-人物从哪来)） |

Sender 用在对话消息的 `sender`、转写分段的 `sender`，[Participant](#participant) 也包含这三个字段。

`id` 只在本条内有效：两条数据里都出现 `s1`，不代表是同一个人。跨数据的同一个人由社交图谱的人物（`person_id`）表示，归属写在 [Attribution](#attribution) 里。`id`、`name` 只保存，服务不拿它们认人；用户订正时可以按 `id` 选出这个说话人的全部话（[`attributions:assign`](api.md#post-v1personattributionsassign) 的 `cluster`）。

#### ToolCall

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `id` | `string` | 是 | 调用 ID，按来源原样 |
| `name` | `string` | 是 | 工具名，按来源原样，如 `Bash`、`exec_command` |
| `input` | `json` | 否 | 调用参数。通常是对象，如 `{ "pattern": "helper" }`；来源的参数不是合法 JSON 时（如被截断），为原文字符串 |
| `output` | `json` | 否 | 调用当时的返回。通常是字符串（工具输出的文本）；工具返回结构化内容时为对象或数组。其中的图片、大段 base64 替换为占位文字。没有返回时不填 |
| `status` | `enum` | 否 | `ok` 正常返回 / `error` 返回了错误 / `pending` 还没有返回（仍在执行或会话中断） |
| `async_output` | [AsyncOutput](#asyncoutput) | 否 | 后台任务稍后送回的结果；普通的同步调用没有 |

```json
{
  "id": "toolu_02", "name": "Agent",
  "input": { "prompt": "检查其他页面有没有同样的问题" },
  "output": "已在后台启动",
  "status": "ok",
  "async_output": { "status": "completed", "text": "其他页面没有同样的问题", "at": "2026-11-05T11:15:00+08:00" }
}
```

#### AsyncOutput

后台子 agent、后台命令等调用时只返回“已启动”，真正的结果稍后才送回，调用方把它关联回原调用。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `status` | `string` | 否 | 按来源原样，如 `completed`、`failed` |
| `text` | `string` | 否 | 结果正文；来源只给了摘要时为摘要 |
| `at` | `local_time` | 否 | 结果送回的时间 |

### document

面向调用方已组织为有序 `ContentBlock[]` 的笔记与结构化文档（`document/note` 为用户本人的第一手记录如备忘录、日记、随想；`document/doc` 为结构化文档或参考资料如飞书/Notion 文档、技术方案、Wiki）。未解析的任意原始文件（如整份 PDF、Word、Excel、HTML、代码源文件）走 [`media/file`](#media)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `title` | `string` | 否 | 标题 |
| `url` | `string` | 否 | 原始地址 |
| `canonical_url` | `string` | 否 | 规范化后的地址 |
| `language` | `string` | 否 | 语言，如 `zh` |
| `author` | `string` | 否 | 作者（`document/doc` 用于区分本人产出与外部作者） |
| `published_at` | `local_time` | 否 | 发布时间 |
| `content` | [ContentBlock](#contentblock)`[]` | 是 | 正文，按阅读顺序排列；正文里的图片、音视频、Markdown 表格等放在它原本出现的位置（支持预传 `blob_id` 或直接内联 Base64 / SDK `Path`） |
| `attachments` | [ContentBlock](#contentblock)`[]` | 否 | 附件：不在正文穿插位置、随文档附带的文件，切段时归入末段末尾 |

`content` 和 `attachments` 都是内容块，服务对两者同样理解和清洗，区别只在**是否属于正文**：

| 内容 | 放哪里 |
|---|---|
| 正文里的文字、图片、表格（图文混排） | `content`，按出现顺序穿插，不要把正文里的图片挪到 `attachments`，否则丢失它和上下文的位置关系 |
| 正文之外附带的文件 | `attachments` |
| 只采集到文字、没拿到图片 | `content` 里只写文字；知道图片存在但没有文件时，可以放一个不带 `ref` 的图片块占位 |

### media
样例：[media-recording-meeting.json](examples/items/media-recording-meeting.json)、[media-screen-screenshot.json](examples/items/media-screen-screenshot.json)

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `media_type` | `enum` | 是 | `audio` / `video` / `image` / `file`（必须与 `media/{image,audio,video,file}` 标准 `subtype` 一致；`file` 用于未预拆解的可解析原始文件，如 PDF、Office 文档、表格、网页、代码或独立图音视文件），决定前置校验与清洗规则 |
| `ref` | [FileRef](#fileref) | 条件 | 单文件引用；与 `files`（及内联 `data`）二选一 |
| `data` | `string` | 否（仅写入输入） | 单文件免预传 `blob_id` 内联输入（Base64 或 `data:<mime>;base64,...`；Python SDK 同时支持直接传本机 `Path` / `bytes` / 文件流）；服务端落盘后原地替换为 `ref: {"blob_id": "..."}` |
| `files` | `MediaFile[]` | 条件 | 多文件列表（单条最多 20 个 `【初值】`，如一组连拍图片、一套幻灯片或同一条记录的多段音视频，共用同一个 `item_id`）；与 `ref` / 顶层 `data` 二选一 |
| `title` | `string` | 否 | 标题或展示名（观察层理解时作为场景背景） |
| `description` | `string` | 否 | `media/image` 单图的画面理解/OCR 文本（已提供且非空时直接采信，跳过模型看图）；多文件列表或音视频时作为整条媒体的备注说明 |
| `mime_type` | `string` | 否 | 如 `image/png`、`audio/mp4`、`video/mp4`、`application/pdf` |
| `duration_ms` | `integer` | 否 | 时长，音频和视频 |
| `width` | `integer` | 否 | 宽，图片和视频 |
| `height` | `integer` | 否 | 高，图片和视频 |
| `participants` | [Participant](#participant)`[]` | 否 | 参与的人，如会议录音。`transcript.segments` 的 `sender.id` 指向这里的 `id` |
| `transcript` | [Transcript](#transcript) | 否 | `media/audio` 的语音转写（结构合法且非空时直接采信并跳过服务端 ASR；未提供时由服务端 `[asr]` 说话人分离模型自动转写并标出 `spk1`、`spk2` 等说话人代号） |
| `script` | [VideoScript](#videoscript) | 否 | `media/video` 的分镜剧本（结构合法且非空时直接采信并跳过模型看视频；未提供时由 `[multimodal]` 模型自动生成时间段分镜） |

**MediaFile**（`files` 列表里的单文件项）：包含 `ref`（[FileRef](#fileref)，或写入时的内联 `data`），以及可选的 `mime_type`、`name`、`description`（单张图片理解文本）、`transcript`（单段音频转写）、`script`（单段视频分镜剧本）、`width`、`height`、`duration_ms`。

**媒体前置校验与空壳保护**：
- 写入时强制校验 `subtype` 与 `media_type` 一致、托管文件非 0 字节、文件头魔数/MIME 与格式白名单匹配，以及分模态单文件体积上限 `【初值】`（图片 `20 MiB`、音频 `200 MiB`、视频 `200 MiB`、通用文件 `100 MiB`）：
  - `media/file` 仅接受受支持的可解析文件格式（PDF、Word/Excel/PPT/ODF、EPUB、RTF、HTML/XML、Markdown/纯文本、CSV/JSON/YAML/TOML、邮件、主流源代码及图音视文件）；**通用压缩包（`.zip/.tar/.7z/.rar`）、可执行程序/动态库（`.exe/.dll/.so/.dmg/.apk`）、原始数据库与未知二进制在写入期一律直接返回 `42201 schema_invalid` 拒收**。
- 独立 `media/{image,audio,video,file}` 若因文件损坏或无任何可提取的有效文本内容，记 `segmenting = failed`（发 `processing.failed` 变更），**绝不生成仅含 `[视频]` / `[音频]` / `[图片]` / `[文件]` 占位符的空壳 `Segment`**。

#### Participant

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `id` | `string` | 是 | 本条 Item 内唯一，同名的人用不同 `id` 区分；分段、消息里用 `sender.id` 引用它（多人转写里就是 ASR 的说话人标签，如 `spk1`） |
| `name` | `string` | 否 | 显示名，可以重名 |
| `person_id` | `string` \| `null` | 否 | 这个说话人是谁，三种写法（带值 / 显式 `null` / 不带）同 [Sender](#sender) |
| `role` | `enum` | 否 | `user` 用户本人 / `participant` 其他人 |
| `title` | `string` | 否 | 在这次活动里的身份，如“主持人” |

#### Transcript

音频转写（`segments` 与 `text` 至少提供一个）。支持说话人分离代号与留空：已知本人填 `role: "user"`（成段显示 `"我"`），已知社交图谱人物填 `sender.person_id`（成段显示人物名字），带分离标签如 `sender: {"id": "spk1"}` 时成段保留 `"spk1"`、`"spk2"`，调用方未做说话人分离、完全留空 `sender` 时成段标记为 `"unknown"`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 条件 | 全文；未提供 `segments` 时必填 |
| `language` | `string` | 否 | 语言 |
| `source` | `string` | 否 | 转写来自哪里，如 `asr`、`feishu_minutes` |
| `segments` | [TranscriptSegment](#transcriptsegment)`[]` | 条件 | 分段，带时间和可选说话人；未提供 `text` 时必填且非空 |

#### TranscriptSegment

转写里的一个分段（一句或一小段话）。和观察层的 [Segment](#segment) 不是一回事。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `time_ms` | `[integer, integer]` | 否 | 起止时间，毫秒，相对本文件开头。音频进入观察层时用它定位每句话的绝对时间；不给时整条文件当作一句 |
| `sender` | [Sender](#sender) | 否 | 说话人（允许留空）。有 `participants` 时，`sender.id` 必须是其中某人的 `id`，`name` 可以省略 |
| `role` | `enum` | 否 | `user` 用户本人 / `participant` 其他人（允许留空，不填时取 `participants` 里对应的人的 `role`，仍没有则默认 `participant`） |
| `text` | `string` | 是 | 这一段的非空文字 |

#### VideoScript

视频分镜剧本（`segments` 与 `text` 至少提供一个），结构与 `Transcript` 对称。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | `string` | 条件 | 整段视频说明；未提供 `segments` 时必填 |
| `language` | `string` | 否 | 语言 |
| `source` | `string` | 否 | 剧本来源，如 `client_vlm` |
| `segments` | [VideoScriptSegment](#videoscriptsegment)`[]` | 条件 | 按时间顺序排列的分镜列表；未提供 `text` 时必填且非空 |

#### VideoScriptSegment

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `time_ms` | `[integer, integer]` | 否 | 分镜起止时间 `[start_ms, end_ms]`，毫秒，相对本视频开头 |
| `text` | `string` | 是 | 该时间段的画面场景、关键屏幕文字与语音内容说明 |

### event
样例：[event-heart-rate.json](examples/items/event-heart-rate.json)（瞬时事件）、[event-workout.json](examples/items/event-workout.json)（持续事件）；批量上报见 [items-batch-events.json](examples/requests/items-batch-events.json)

一条 event 是一次发生的事：一次心率测量、一次运动、一次打开 app。时间写在 Item 的 `occurred_at`，payload 只放这件事的内容。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ended_at` | `local_time` | 否 | 持续型事件的结束时间，开始时间是 Item 的 `occurred_at` |
| `value` | `number` | 否 | 这件事**最主要的一个数值**，聚合（求平均、求和、取峰值）默认用它。没有明显的主数值时不填 |
| `unit` | `string` | 条件 | `value` 的单位，如 `bpm`、`km`。填了 `value` 就必填 |
| `attributes` | `object` | 否 | 这件事的其他数据，规范见下方 [attributes](#attributes) |

| 例子 | `occurred_at` | `ended_at` | `value` + `unit` | `attributes` |
|---|---|---|---|---|
| 一次心率测量 | 测量时间 | 不填 | `72` `bpm` | 不填 |
| 一次跑步 | 开始时间 | 结束时间 | `5.2` `km` | `activity`、`calories_kcal`、`avg_heart_rate_bpm` |
| 打开一个 app | 打开时间 | 关闭时间 | 不填 | `app_name` |

标准 subtype 的 payload 由平台在类型注册表里定义（哪些字段必填、`unit` 用什么），写入时按它校验。

#### attributes

**放什么**：描述这件事本身的数据，除了主数值以外的都放这里，如跑步的类型、卡路里、平均心率。

**服务怎么用它**：

| 用途 | 怎么用 | 需要标准 subtype 吗 |
|---|---|---|
| 聚合 | 按“用户 × subtype × 天”汇总时，数值键按平台定义的方式计算（如 `calories_kcal` 求和、`avg_heart_rate_bpm` 按时长加权平均），枚举键用来分组（如按 `activity` 分别统计跑步和骑行） | 要。同一个键在所有来源里含义和单位都一致，才能放在一起算 |
| 清洗成观察 | 汇总结果和原始 attributes 一起交给模型 | 不要。任何键模型都能看，`context.fields` 帮它理解 |
| 溯源 | 随原文返回 | 不要 |

不用于筛选、检索和权限判断。自定义 subtype 的 event 也按天汇总 `value`（次数、合计、平均、最小、最大），但 attributes 只交给 LLM，不参与计算。

**不放什么**：

| 内容 | 放哪里 |
|---|---|
| 这件事的主数值 | `value` + `unit` |
| 开始、结束时间 | Item 的 `occurred_at`、payload 的 `ended_at` |
| 从哪台设备、哪个系统来 | Item 的 `source` |
| 业务方自己的信息，不属于这件事本身（如采集方式、业务标签、内部批次号） | Item 的 `metadata` |

**写法**：

| 规则 | 说明 | 例子 |
|---|---|---|
| 平铺，不嵌套 | 值只能是 `string`、`number`、`boolean`，或它们的数组 | `"activity": "running"`、`"tags": ["outdoor"]` |
| 键名用小写下划线 | | `avg_heart_rate_bpm` |
| 数值的单位写进键名后缀 | 一个键只有一种单位，聚合时不用换算 | `calories_kcal`、`distance_m`、`duration_ms` |
| 时间用 `time` 格式，键名以 `_at` 结尾 | | `"paused_at": "2026-11-05T17:10:00+08:00"` |
| 取值有限的字段用固定的英文取值 | 含义写在类型的 `context.fields` 里 | `"activity": "running"`，不要写“跑步” |
| 大小 | 单条 4 KiB 以内 `【初值】`；放不下说明它不是 event，改用 `document` 或 `custom` | |

**哪些键可以用**：

| subtype | 规则 |
|---|---|
| 标准 subtype（如 `health.workout`） | 只能用平台为它定义的键，写入时校验键名和类型，不认识的键拒绝。平台定义的键才能参与聚合。要加键，向平台提，平台发布这个类型的新版本（兼容扩展，老数据不受影响） |
| 自定义 subtype（`x.<app_id>.<名字>`） | 自己定。可以[注册类型](#typedefinition)用 `schema` 校验、用 `context.fields` 说明含义 |

标准 subtype 不接受额外的键：否则不同调用方各写各的，同一个键在不同来源里含义不一，没法聚合。业务方要多带的信息放 `metadata`，同样会交给 LLM。

### custom
样例：[custom-reading-note.json](examples/items/custom-reading-note.json)

payload 是任意 JSON 对象，结构由业务方定义。注册类型后可以校验结构、说明字段含义，见 [TypeDefinition](#typedefinition)。

---

## ContentBlock

内容块：对话消息、文档的正文由一组内容块组成，每块是一段文字、一个文件或一段结构化数据。用 `type` 区分，不同 `type` 的字段不同。

### 文字：`type: "text"`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `enum` | 是 | `text` |
| `text` | `string` | 是 | 文字内容 |
| `format` | `enum` | 否 | `plain`（默认）/ `markdown` |

```json
{ "type": "text", "format": "markdown", "text": "## 背景\n我们比较了三种向量数据库……" }
```

### 文件：`type: "image"` / `"audio"` / `"video"` / `"file"`

| 字段 | 类型 | 必填 | 适用 | 说明 |
|---|---|---|---|---|
| `type` | `enum` | 是 | 全部 | `image` 图片 / `audio` 音频 / `video` 视频 / `file` 未拆解正文的原始文件兜底 |
| `ref` | [FileRef](#fileref) | 否 | 全部 | 文件在哪；不传表示只有描述 |
| `mime_type` | `string` | 否 | 全部 | 如 `image/png`、`audio/mp4`、`video/mp4` |
| `name` | `string` | 否 | 全部 | 来源给的显示名或文件名 |
| `path` | `string` | 否 | 全部 | 来源给的本地路径，只作描述 |
| `width` | `integer` | 否 | `image`、`video` | 宽，像素 |
| `height` | `integer` | 否 | `image`、`video` | 高，像素 |
| `duration_ms` | `integer` | 否 | `audio`、`video` | 文件总时长，毫秒 |
| `time_ms` | `[integer, integer]` | 否 | `audio`、`video` | 逻辑毫秒切片区间 `[start_ms, end_ms]`（相对该文件开头），无需物理切割原文件即可定位回放 |
| `description` | `string` | 否 | 全部 | 该媒体块的文本化语义说明（如图片画面详述与 OCR、视频分镜画面与台词、音频转写等）；若写入时未传且配置了 `[multimodal]` 模型，观察层会结合上下文自动补齐 |
| `data` | `string` | 否（仅写入输入） | 全部 | **免预传 `blob_id` 便捷内联输入**：写入时可直接传 Base64 字符串或 `data:<mime>;base64,...`（同时兼容直传 OpenAI `image_url` / `input_audio` 及 Anthropic `source.type="base64"` 块），服务端解码后自动按 `sha256` 秒传去重写入文件存储，并在落库前原地替换为 `ref: { "blob_id": "blob_..." }`（读取返回的 `Item` 与 `Segment` 中均不含大段 Base64，仅返回 `ref`） |

```json
{ "type": "image", "ref": { "blob_id": "blob_img_1" }, "mime_type": "image/png", "name": "[Image #1]", "width": 1280, "height": 800, "description": "架构草图：展示了三层存储与 WAL 恢复链路" }
```

### 结构化数据：`type: "json"`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `type` | `enum` | 是 | `json` |
| `data` | `json` | 是 | 任意 JSON |

```json
{ "type": "json", "data": { "order_id": "A123", "status": "paid" } }
```

### FileRef

文件引用，出现在内容块的 `ref`、`media` 的 `ref`，以及 `custom` payload 里放文件的地方。是一个对象，`blob_id` 和 `url` 二选一：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `blob_id` | `string` | 条件 | 文件托管在我们的 OSS，能被理解和检索。写入时校验文件存在、已上传完成，并且属于同一用户和同一 app |
| `url` | `string` | 条件 | 只记外部地址，不托管，服务不保证可访问 |

内容块不传 `ref`，表示只有描述，比如只知道文件名和本地 `path`。

---

## Context

给 LLM 的说明，全部字段可选。可以出现在 App Profile、类型配置、类型注册和单条 Item 上（[规则](concepts.md#7-给-llm-的背景信息context)）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `background` | `string` | 否 | 业务背景 |
| `description` | `string` | 否 | 这类或这条数据是什么 |
| `focus` | `string[]` | 否 | 应该重点关注什么 |
| `ignore` | `string[]` | 否 | 应该忽略什么 |
| `glossary` | `map<string, string>` | 否 | 术语和解释 |
| `fields` | `map<string, string 或 FieldDoc>` | 否 | 字段说明，键是[字段路径](#typedefinition)；值可以直接写说明文字，也可以写成 FieldDoc |
| `language` | `string` | 否 | 语言，如 `zh-CN` |

**FieldDoc**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `description` | `string` | 否 | 字段含义 |
| `enum` | `map<string, string>` | 否 | 每个取值的含义，键是取值 |

```json
{
  "description": "用户阅读时划线并写下的笔记",
  "fields": {
    "highlights[].score": "这条划线的重要程度，1-5，5 最高",
    "status": { "description": "阅读状态", "enum": { "todo": "想读", "done": "读完" } }
  }
}
```

---

## Blob

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `blob_id` | `string` | 是 | ID，前缀 `blob_` |
| `status` | `enum` | 是 | `pending` 等待上传 / `ready` 可用 |
| `sha256` | `string` | 条件 | 文件哈希，十六进制；上传的文件有，[登记](api.md#post-v1blobsregister)的外部对象没有（服务不读内容） |
| `size` | `integer` | 是 | 字节数 |
| `mime_type` | `string` | 是 | 类型 |
| `name` | `string` | 否 | 文件名 |

---

## Observation

一个标的物清洗后的完整内容，由按时间切开的 [Segment](#segment) 组成。规则见[概念 §6.2](concepts.md#62-观察层item--segment--observation)。当前没有单独读取 Observation 的接口：Item 的 `observation_id`、Segment 的 `observation_id` 指向它。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `observation_id` | `string` | 是 | ID，前缀 `obs_`。按（账号域, 用户, 写入方, `thread_id`）唯一 |
| `owner_app_id` | `string` | 是 | 写入方；一条 Observation 只来自一个写入方 |
| `kind`、`subtype` | `enum`、`string` | 是 | 同一条 Observation 内相同 |
| `thread_id` | `string` | 是 | 归组用的 thread |
| `time_range` | `[time, time]` | 是 | 全部 Segment 覆盖的时间范围 |

---

## Segment

Observation 切开的一个**自包含多模态切片**，是**和 kind、和记忆类型都无关的通用清洗结果**：不管来源是音频、视频、对话、图片、文档还是原始文件，都用同一个结构；某一种记忆要的东西（如叙事的重要程度）不放在这里，由记忆层自己算。生成后不变；原文被覆盖、密级变化、涉及用户本人的身份变化时生成新版本（新的 `segment_id`），旧版本作废（[规则](concepts.md#67-原文和身份变化时)）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `segment_id` | `string` | 是 | ID，前缀 `seg_`（由所属素材线、权限配料表和单元内容版本哈希生成，无序、幂等、不可变） |
| `observation_id` | `string` | 是 | 属于哪条 Observation（整场会话、整段录音、整份文档的容器 ID） |
| `seq` | `integer` | 是 | 从 `0` 起步，该切片在所属 `Observation` 内的先后顺序号；解决同一文件/同一时间戳切多段时的局部保序问题 |
| `owner_app_id` | `string` | 是 | 写入方，同 Observation |
| `owner_app_name` | `string` | 是 | 写入方的显示名 |
| `kind`、`subtype` | `enum`、`string` | 是 | 同 Observation |
| `time_range` | `[time, time]` | 是 | 这一段的自然时间范围 |
| `utc_offset` | `string` | 是 | 这一段按哪个时区换算用户当地的时间，如 `+08:00`：取开头那条内容的发生时间的偏移。这一段算用户的哪一天 = 开始时间在这个偏移下的日期（[规则](concepts.md#时间和时区)） |
| `source_context` | [SourceContext](#sourcecontext) | 是 | 素材从哪来，由服务从原文提取；加这个字段之前生成的段为空对象 |
| `entries` | [SegmentEntry](#segmententry)`[]` | 条件 | **多模态内容切片本体**（面向外部富媒体渲染与还原）：多人交谈按发言轮次排列；无说话人场景（文档、PDF、图片、视频分镜）固定为 1 条并按顺序包含图文音视频 `ContentBlock[]`。`segments:list` 传 `include_entries = false` 时不返回 |
| `text` | `string` | 条件 | **这一段完整的纯文本表达**（面向记忆层与纯文本 RAG 消费的唯一正文入口）：不局限于 `entries` 的机械拼接，也可以是图像/视频分镜的完整文字说明；人物已换成当前名字。`segments:list` 传 `include_entries = false` 时不返回 |
| `title` | `string` | 是 | 一句话客观标题 |
| `summary` | `string` | 是 | 一段连贯的概括：接着什么、说了什么、停在哪里；客观描述，不针对任何一种记忆 |
| `points` | `string[]` | 是 | 要点：这一段里的每件事各一条，不看原文也能懂（[规则](concepts.md#62-观察层item--segment--observation)）。加这个字段之前生成的段由当时的话题清单代替，可能为空数组 |
| `tags` | `string[]` | 是 | 话题标签，可以为空 |
| `mentions` | [Mention](#mention)`[]` | 是 | 出现的人物；`entries`、`text`、`title`、`summary`、`points` 里的人物已换成当前名字，带代号的原始写法不对外 |
| `sources` | [SegmentSource](#segmentsource)`[]` | 是 | 来源原文，至少一条；顺着 `item_id` 可在 `Item` 层取回原始母文件 |
| `visibility` | `enum` | 是 | 来源里最严的密级，只用于展示和过滤；能不能读按来源判断（[规则](concepts.md#65-记忆的权限配料表)） |
| `created_at` | `time` | 是 | 生成时间 |

```json
{
  "segment_id": "seg_7", "observation_id": "obs_3", "seq": 0, "owner_app_id": "glasses", "owner_app_name": "眼镜",
  "kind": "media", "subtype": "audio",
  "time_range": ["2026-11-10T02:00:05+00:00", "2026-11-10T02:00:18+00:00"], "utc_offset": "+08:00", "source_context": { "roles": ["participant", "user"] },
  "entries": [
    { "at": "2026-11-10T02:00:05+00:00", "end_at": "2026-11-10T02:00:09+00:00", "speaker": "张三", "role": "participant",
      "content": [{ "type": "audio", "ref": { "blob_id": "blob_123" }, "mime_type": "audio/mp4", "time_ms": [5000, 9000], "description": "这周先把检索方案定下来。" }],
      "source": { "item_id": "itm_31", "locator": { "time_ms": [5000, 9000] } } },
    { "at": "2026-11-10T02:00:12+00:00", "end_at": "2026-11-10T02:00:18+00:00", "speaker": "我", "role": "user",
      "content": [{ "type": "audio", "ref": { "blob_id": "blob_123" }, "mime_type": "audio/mp4", "time_ms": [12000, 18000], "description": "我倾向混合检索，下周给结论。" }],
      "source": { "item_id": "itm_31", "locator": { "time_ms": [12000, 18000] } } }
  ],
  "text": "[10:00:05] 张三：这周先把检索方案定下来。\n[10:00:12] 我：我倾向混合检索，下周给结论。",
  "title": "周会上商量检索方案的定稿时间", "summary": "周会上张三要求这周把检索方案定下来，我倾向用混合检索，答应下周给出结论，方案还没有最后定。",
  "points": ["张三在周会上要求这周把检索方案定下来", "我倾向采用混合检索，答应下周给出检索方案的结论"], "tags": ["检索方案", "混合检索"],
  "mentions": [{ "person_id": "p_3", "name": "张三", "confirmed": true }, { "person_id": "p_1", "name": "我", "confirmed": true }],
  "sources": [{ "item_id": "itm_31", "item_version": 1, "owner_app_id": "glasses", "owner_app_name": "眼镜", "locator": { "time_ms": [5000, 18000] } }],
  "visibility": "app", "created_at": "2026-11-10T02:26:00+00:00"
}
```

### SourceContext

没有的字段不返回。一段来自多条原文时，单值字段取第一条有的，`file_names` 和 `env` 合并。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `origin` | `string` | 否 | 来源系统，同 Item 的 `source.origin`，如 `claude_code` |
| `title` | `string` | 否 | 原文自己的标题（`payload.title`） |
| `author` | `string` | 否 | 作者 |
| `url` | `string` | 否 | 原始地址 |
| `file_names` | `string[]` | 否 | 原始文件名 |
| `env` | `map<string, string>` | 否 | 对话的背景（`payload.context_info` 里的字符串和数字，最多 12 项），如 `cwd`、`git_branch` |
| `roles` | `string[]` | 否 | 这一段里发言的角色，同 [Message](#message) 的 `role`；没有说话人时为空数组 |

### SegmentEntry

切片内的一条多模态内容记录。多人/人机对话每轮发言一条（带 `speaker`、`role`）；无说话人的文档、PDF、图片、视频分镜等场景，整个 `Segment` 固定只有 1 条（不返回 `speaker`、`role`），`content` 直接按顺序装入该切片的所有 [ContentBlock](#contentblock)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `at` | `time` | 是 | 这一条的时间：一句话的开始、消息的发送时间、切片锚点时间 |
| `end_at` | `time` | 否 | 结束时间，有持续时长的才有（如语音句、视频片段） |
| `speaker` | `string` | 否 | 说话的人：已确认身份的渲染为当前显示名（见 `mentions`）；未绑定身份但带分离标签的保留分离代号（如 `speaker_2`、`spk1`）；完全未分离的音频为 `unknown`、对话为 `其他人`。无说话人的内容（文档、PDF、图片、纯画面视频）不返回 |
| `role` | `enum` | 否 | 同 [Message](#message) 的 `role`；有说话人时才有 |
| `content` | [ContentBlock](#contentblock)`[]` | 是 | 自包含的多模态内容块列表（`text` / `image` / `audio` / `video` 及未拆解兜底 `file`）；服务端从 PDF/视频等提取出的子图存为独立派生 Blob（按 `sha256` 去重并自动继承母 `Item` 权限） |
| `source` | `object` | 是 | 指向原文：`{ "item_id": …, "locator"?: `[Locator](#locator)` }` |

### SegmentSource

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item_id` | `string` | 是 | 来源 Item（原始母文件如整本 PDF、原长视频存放在该 Item 上） |
| `item_version` | `integer` | 是 | 生成时 Item 的版本 |
| `owner_app_id` | `string` | 是 | 写入方 |
| `locator` | [Locator](#locator) | 否 | 这一段在原文里的粗粒度范围；整条原文都在这一段里或无页码概念时不返回 |

---

## Memory

一条记忆。所有记忆类型共用这个结构，类型专属的内容放在 `data` 里。规则见[概念 §6.3](concepts.md#63-记忆层按类型垂直建模)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `memory_id` | `string` | 是 | ID，前缀 `mem_`。同一个位置的记忆重新生成后不变，如人生叙事的同一天 |
| `memory_type` | `enum` | 是 | 记忆类型，内置 `life_timeline`（人生叙事）、`social_graph`（社交图谱记忆），以及部署启用的外部记忆类型 |
| `version` | `integer` | 是 | 从 1 开始，内容每变一次加 1 |
| `content` | `string` | 是 | 正文，人物已换成当前的名字 |
| `content_template` | `string` | 是 | 带人物代号的正文，如 `{{p_1}} 和 {{p_3}} 定下了检索方案` |
| `data` | `object` | 是 | 类型专属的结构化内容：`life_timeline` 见 [LifeTimelineData](#lifetimelinedata)，`social_graph` 见 [SocialGraphData](#socialgraphdata) |
| `time_range` | `[time, time]` | 是 | 这条记忆覆盖的时间范围 |
| `mentions` | [Mention](#mention)`[]` | 是 | 正文提到的人物；没有时为空数组 |
| `identity_confirmed` | `boolean` | 是 | 正文涉及的人物身份是否都已确认。`false` 时 agent 应说“可能是”（[规则](concepts.md#84-认错的防护宁可不认也不认错)） |
| `sources` | [MemorySource](#memorysource)`[]` | 是 | 当前有效的来源 Segment（已因原文覆盖或删除而作废的段不返回），最多 20 条 `【初值】`，按这一段对这条记忆的重要程度从高到低（由记忆模型判断） |
| `sources_total` | `integer` | 是 | 当前有效的来源 Segment 一共几段 |
| `visibility` | `enum` | 是 | 配料表里最严的密级，只用于展示和过滤；能不能读按配料表判断（[规则](concepts.md#65-记忆的权限配料表)） |
| `created_at` | `time` | 是 | 创建时间 |
| `updated_at` | `time` | 是 | 最近更新时间 |
| `score` | `number` | 条件 | 带问题（`query`）读上下文包、并且精排成功时有：和问题的相关度，0 到 1。只用于排序，不同请求之间不可比 |

### MemorySource

溯源的第一跳：记忆 → Segment → 原文。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `segment_id` | `string` | 是 | 来源 Segment |
| `title` | `string` | 是 | 这一段的标题 |
| `time_range` | `[time, time]` | 是 | 这一段的时间范围 |
| `items` | [SegmentSource](#segmentsource)`[]` | 是 | 这一段的来源原文，可以直接用[溯源与纵切面检索接口](api.md#5-溯源与纵切面检索)读 |

### LifeTimelineData

`memory_type` 为 `life_timeline` 时的 `data`。规则见[概念 §6.4](concepts.md#64-人生叙事-life_timeline)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `level` | `enum` | 是 | `day` / `month` / `year` |
| `period` | `string` | 是 | 用户时区下的周期：`2026-11-10` / `2026-11` / `2026` |
| `title` | `string` | 是 | 这一章的标题，像一本书的章节名，如“定下方向的一天” |
| `logline` | `string` | 是 | 一句话说清这一章（不超过 40 字），上一级的目录 `children` 里显示的就是它 |
| `mood` | `string` | 是 | 这段时间的情绪基调，一个短语，如“忙碌里带着笃定”；素材看不出时为空串 |
| `themes` | `string[]` | 是 | 人生主题：这段故事反映出用户在意什么、在经历什么，如“职业上的自我证明”“家人”，可以为空 |
| `portrait` | `string` | 是 | 人物速写：这段时间里的他是个什么样的人——说话的样子、在意的东西、怎么选择、身上的矛盾，一两句，只写素材能支撑的；看不出时为空串 |
| `cast` | `object[]` | 是 | 配角速写：这一章里出场的重要人物（不含用户本人），每项 `{ "person_id", "name", "call", "text" }`，`text` 一两句写他是什么样的人、自己的处境、和用户之间发生着什么；`name` 是当前名字；`call` 是身份未确认时这一章给他的称呼（如“那位刚辞职的老同学”），正文里他的代号读取时显示成这个称呼，确认身份后自动换成名字；可以为空 |
| `moments` | `object[]` | 是 | 微小而真实的美好瞬间（小确幸），每项 `{ "text": "…", "segment_ids": [...] }`，`text` 里人物已换成当前名字；可以为空 |
| `beats` | `object[]` | 是 | 关键节点：这一章由哪几个节点组成，按时间排列，每项一句话加出处，用来逐级下钻。`day`：`{ "text": "…", "segment_ids": [...] }`，指向当天的 Segment；`month` / `year`：`{ "text": "…", "memory_ids": [...], "periods": [...] }`，指向下一级的叙事 |
| `heat` | `number` | 是 | 这一章有多“热”，0–1，日、月、年用同一把尺子，彼此可比（画热力图、挑重要的日子用）：0.8 × 最重要的 3 项的平均重要程度（日：段的重要程度，叙事模型判断；月、年：下一级的 `heat`）+ 0.2 × 素材量（日：段数 / 10，封顶 1；月：有叙事的天数 / 当月天数；年：有叙事的月数 / 12）`【初值】` |
| `highlights` | `object[]` | 是 | 关键片段，每项 `{ "segment_id": "seg_1", "title": "…" }`，可以为空 |
| `state` | `object[]` | 条件 | 只有日：这一天结束时人的状态，每项 `{ "person": "我", "text": "…" }`（用户本人和主要配角，人名已渲染）；生成下一天时用来承接 |
| `events` | `object[]` | 是 | 这一章写到的人生事件，每项 `{ "event_id", "title", "role" }`，`role` 为 `main` 主线（一章最多一个）/ `side` 副线 / `mention` 提及；写叙事时判定，标题取事件当前的标题，读取方读不到的事件不列；可以为空 |
| `children` | `object[]` | 条件 | `month`、`year` 时有：下一级的目录，按时间列全（不由模型挑选），每项 `{ "memory_id", "period", "title", "logline", "mood", "heat" }`。看年就知道每个月发生了什么、状态怎样，按 `memory_id` 下钻 |

`content` 是这一章的叙事正文，`title`、`mood`、`themes`、`portrait`、`moments` 给“小确幸”“人生来信”、按生活故事推荐古诗谚语这类玩法直接用（写法见[概念 §6.4](concepts.md#64-人生叙事-life_timeline)）。

**渐进展开**：年 → 月 → 日 → Segment → 原文，每一级都能拆开、也都由下一级聚合而成。读者先看年的正文、`portrait` 和目录 `children`（每个月一行），对感兴趣的月或 `beats` 里的转折按 `memory_id` 取下一级（[人生叙事接口](api.md#9-人生叙事)：`:list` 按时间范围和层级列出，`:get` 按 ID 或周期取），日的 `beats` 和 `highlights` 再指向当天的 Segment，Segment 的 `sources` 指向原文。

### LifeEvent

人生事件（[概念 §6.4.1](concepts.md#641-人生事件)，[接口 §9.4](api.md#94-人生事件)）。人物在文本里已换成当前名字。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event_id` | `string` | 是 | 事件 ID |
| `requested_id` | `string` | 条件 | `events:get` 请求的是被合并掉的 ID 时：原来请求的那个 |
| `title` | `string` | 是 | 这件事本身，如“拉老友进团队”“做全职交易”；不含会变的细节（数字、日期、具体对象），新素材说明标题不准时会改名 |
| `nature` | `enum` | 是 | `pursuit` 推进（他想做成的事）/ `happening` 遭遇（落在他或亲近的人身上的事）/ `routine` 习惯 |
| `category` | `enum` | 是 | `work` 工作与事业 / `growth` 学习与成长 / `health` 健康与身体 / `family` 家庭 / `relationship` 关系 / `affairs` 生活事务 / `leisure` 休闲与兴趣 / `inner` 内心 / `other` |
| `status` | `enum` | 是 | `brewing` 酝酿 / `active` 进行中 / `paused` 搁置 / `ended` 结束 / `dormant` 沉寂（读取时按时间算） |
| `outcome` | `enum` | 条件 | 结束时：`achieved` 达成 / `abandoned` 放弃 / `failed` 落空 / `subsided` 平息 / `lapsed` 自然结束 |
| `importance` | `number` | 是 | 重要程度 0–1 = max(关注度, 影响度) |
| `attention` | `number` | 是 | 关注度 0–1：他谈了多少、谈了几天 |
| `impact` | `number` | 是 | 影响度 0–1：这件事本身的分量 |
| `time_range` | `time[2]` | 是 | 第一条到最近一条记录 |
| `days` | `integer` | 是 | 记录涉及几天 |
| `summary` | `string` | 是 | 梗概：一段能单独读懂的小记叙文——这是件什么事、背景、经过、现在怎样、悬着什么（[internals/life-events.md §5.1](internals/life-events.md#51-梗概怎么写)） |
| `milestones` | `object[]` | 是 | 转折点 `{ "text", "day", "segment_ids" }` |
| `themes` | `string[]` | 是 | 人生母题 |
| `cast` | `object[]` | 是 | 涉及的人 `{ "person_id", "name" }` |
| `version`、`updated_at` | | 是 | 梗概的版本和最近变化时间 |
| `entries` | `object[]` | 条件 | `include` 有 `entries` 时：记录时间线 `{ "day", "time", "fact", "mode", "weight", "milestone", "segment_id" }`，`mode` 为 `happened` / `mentioned` / `planned` / `recalled` / `reported` |
| `links` | `object[]` | 条件 | `include` 有 `links` 时：`{ "kind", "direction", "event_id", "title", "reason", "since_day", "status", "until_day" }`，`status` 为 `active` 生效 / `ended` 曾经成立、`until_day` 起不再成立（误判撤销的不返回）；两个事件之间可以有几种关系；`kind` 为 `causes` 导致 / `enables` 促成 / `continues` 延续 / `part_of` 属于 / `conflicts` 牵制，`direction` 为 `out`（这个事件是起点）/ `in` |
| `story` | `object` | 条件 | 事件叙事（够分量的事件才有） |
| `chapters` | `object[]` | 条件 | 写到它的叙事章节 |

### SocialGraphData

`memory_type` 为 `social_graph` 时的 `data`：图谱中一个他人角色（`person:<person_id>`）的上层社交记忆卡片。规则见[概念 §6.4.2](concepts.md#642-社交图谱记忆-social_graph)，接口见[社交图谱记忆接口](api.md#95-社交图谱记忆)。文本中的人物代号在读取时均已换成当前名字。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_id` | `string` | 是 | 人物代号 `p_xxx`（与 [Person](#person) 的 `person_id` 一致） |
| `name` | `string` | 否 | 当前显示名字 |
| `aliases` | `string[]` | 是 | 别名、简称、称呼，可以为空 |
| `relation_to_user` | `string` | 是 | 和用户的关系定位，如“直属上级”“多年好友”“母亲” |
| `tie_strength` | `enum` | 是 | 关系亲疏层级：`core` 核心亲密 / `close` 密切 / `familiar` 熟识 / `distant` 疏远或功能性往来 |
| `relation_status` | `string` | 是 | 当前关系状态短语，如“稳定信任”“近期因工作分歧紧张”“刚破冰缓和” |
| `identity` | `string` | 是 | 客观身份、职业或背景概括 |
| `traits` | `string` | 是 | 人物性格、说话做事特点与偏好；材料不足时为空串 |
| `dynamics` | `string` | 是 | 与用户的相处模式、双方态度及关系演变脉络 |
| `shared_experiences` | `object[]` | 是 | 和用户一起经历的事与关键互动，按时间排列，每项 `{ "day", "text", "milestone", "segment_ids" }` |
| `related_persons` | `object[]` | 是 | 与图谱中其他非用户人物的关系边，每项 `{ "person_id", "name", "type", "description" }`，可以为空 |
| `clue_count` | `integer` | 是 | 累计有效线索段数量 |
| `first_day`、`last_day` | `string` | 是 | 线索覆盖的最早与最近本地日期 `YYYY-MM-DD` |

`content` 是该角色与关系的综合自然语言正文，可直接供大模型或 Agent 作为上下文阅读。

### SocialGraphView

[`POST /v1/memories/social_graph:graph`](api.md#post-v1memoriessocial_graphgraph) 返回的完整有向属性图结构 `{ nodes, edges }`，以用户本人 `me` 为中心节点。

**SocialNode**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_id` | `string` | 是 | 人物代号；用户本人带 `is_user: true` |
| `is_user` | `boolean` | 是 | 是否为用户本人 |
| `name` | `string` | 否 | 当前名字 |
| `aliases` | `string[]` | 是 | 别名、称呼 |
| `relation_to_user` | `string` | 否 | 与用户的关系（他人节点有） |
| `source` | `enum` | 是 | `user` / `imported` / `memory` / `inferred` |
| `tie_strength` | `enum` | 否 | 关系亲疏层级（该人物的社交记忆可读时返回） |
| `relation_status` | `string` | 否 | 当前关系状态（该人物的社交记忆可读时返回） |
| `summary` | `string` | 否 | 该人物社交记忆的正文概括（可读时返回；需要确认时进外层 `withheld`） |
| `memory_id` | `string` | 否 | 对应的社交记忆 ID（可读时返回，可用于溯源） |
| `updated_at` | `time` | 是 | 最近更新时间 |

**SocialEdge**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `edge_id` | `string` | 是 | 关系边标识 |
| `from_person_id` | `string` | 是 | 起点人物代号（与用户的关系以用户本人为起点） |
| `to_person_id` | `string` | 是 | 终点人物代号 |
| `type` | `string` | 是 | 关系类型，按 `from` 看 `to` 的角度写 |
| `description` | `string` | 否 | 关系补充说明或状态（来自可读记忆或关系表） |
| `tie_strength` | `enum` | 否 | `me → 他人` 且记忆可读时带亲疏层级 |
| `source` | `enum` | 是 | `user` / `imported` / `memory` / `inferred` |

### LifeTimelineStatus

人生叙事一个周期的生产状态（[`POST /v1/memories/life_timeline:status`](api.md#post-v1memorieslife_timelinestatus)）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `period` | `string` | 是 | 同请求，如 `2026-11-09` |
| `level` | `enum` | 是 | `day` / `month` / `year`，由 `period` 的格式决定 |
| `state` | `enum` | 是 | `none`：没有叙事，也没有待处理的新素材；`pending`：有新素材，等着生成或重写；`ready`：已生成，没有待处理的新素材 |
| `waiting_material` | `boolean` | 条件 | 只有 `day`：这一天还有没收完的素材线（如录音还在继续），叙事要等它们收完才写或更新，最多等 3 小时 `【初值】` |
| `waiting_events` | `boolean` | 条件 | 只有 `day`：这一天还有段没归过事件（段闭合后约 30 分钟内归完 `【初值】`），叙事要等它们归完才写 |
| `memory_id` | `string` | 条件 | 已有叙事时：这一周期的叙事 ID；`pending` 时指向现有的旧版本 |
| `version` | `integer` | 条件 | 已有叙事时：当前版本 |
| `updated_at` | `time` | 条件 | 已有叙事时：最近一次内容变化的时间 |

```json
{
  "memory_id": "mem_20", "memory_type": "life_timeline", "version": 2,
  "content": "上午和张三开周会，定下了混合检索的方案；晚上……", "content_template": "上午和 {{p_3}} 开周会，定下了混合检索的方案；晚上……",
  "data": { "level": "day", "period": "2026-11-10", "title": "定下方向的一天", "mood": "忙碌里带着笃定",
            "themes": ["职业上的自我证明"], "moments": [{ "text": "散会时张三说了句“这次靠你了”", "segment_ids": ["seg_7"] }],
            "heat": 0.72, "highlights": [{ "segment_id": "seg_7", "title": "周会定下检索方案" }] },
  "time_range": ["2026-11-10T10:00:00+08:00", "2026-11-10T21:30:00+08:00"],
  "mentions": [{ "person_id": "p_3", "name": "张三", "confirmed": true }], "identity_confirmed": true,
  "sources": [{ "segment_id": "seg_7", "title": "周会定下检索方案", "time_range": ["2026-11-10T10:00:00+08:00", "2026-11-10T10:15:00+08:00"],
                "items": [{ "item_id": "itm_31", "item_version": 1, "owner_app_id": "glasses", "owner_app_name": "眼镜", "locator": { "time_ms": [0, 900000] } }] }],
  "sources_total": 3, "visibility": "app",
  "created_at": "2026-11-10T11:00:00+08:00", "updated_at": "2026-11-10T22:00:00+08:00"
}
```

---

## ContextPackage

一次 [`POST /v1/context:query`](api.md#post-v1contextquery) 组装出的上下文包（用这次读取的票据取回时也是这个结构）。规则见[概念 §6.8](concepts.md#68-上下文包-contextpackage)。样例：[context-query.json](examples/responses/context-query.json)

按记忆类型分组：每种被请求的记忆类型一组。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `recipe` | `string` | 是 | 用的是哪套组合规则 |
| `sections` | [ContextSection](#contextsection)`[]` | 是 | 每种记忆类型一组，按这次使用的记忆类型的顺序排列；被请求的类型即使没有内容也返回一个空组 |
| `segments` | [Segment](#segment)`[]` | 条件 | 组合规则的 `include_segments` 为 `true` 时有：各组记忆引用到的、读取方能读的 Segment（含多模态 `entries`），去重 |
| `conflict_segments` | [Segment](#segment)`[]` | 条件 | 组合规则的 `conflict_segments` 为 `true` 且本轮跨渠道去重检测到同一个 `Segment` 产出了数值/极性矛盾的记忆时返回：仅包含发生同段脑裂且读取方有权读的 `Segment`，供下游仲裁 |
| `fusion` | `object` | 条件 | 带 `query` 且组合规则开启了 `dedup` 或 `max_hits` 时返回：跨记忆切面的去重、多源共识与同段冲突统计（`raw_hits`、`lexical_merged`、`semantic_merged`、`guardrail_kept`、`same_segment_conflicts`、`conflict_segment_ids`、`selected_hits`、`by_type`、`merged_pairs`） |
| `generated_at` | `time` | 是 | 组装时间 |

响应外层另有 `complete` 和 `withheld`（[读取响应](api.md#15-读取响应)）。`withheld` 不分组：票据按数据类别发，一张票据可能同时放行几种记忆。

### ContextSection

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `memory_type` | `enum` | 是 | 记忆类型，同 [Memory](#memory) |
| `memories` | [Memory](#memory)`[]` | 是 | 这一类里能读的记忆，最多为这一类的 `limit` 条。不带 `query` 时按该类型的顺序（人生叙事按时间从早到晚）；带 `query` 时按相关度从高到低 |
| `complete` | `boolean` | 是 | `false` 表示这一类有记忆需要确认，具体在外层 `withheld` |

---

## Locator

指向原文中的粗粒度位置，初版采用通用场景枚举（按内容类型填写对应字段；整条原文即本段或无页码概念时不返回）：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `message_id` | `string` | 条件 | 对话单条消息定位，如 `"m1"` |
| `message_ids` | `[string, string]` | 条件 | 对话多条消息起止范围，如 `["m1", "m12"]` |
| `time_ms` | `[integer, integer]` | 条件 | 音视频起止毫秒，如 `[120000, 135000]` |
| `pages` | `[integer, integer]` | 条件 | 分页文件起止页码（从 1 开始），如 `[23, 24]`，单页为 `[3, 3]` |
| `file_index` | `integer` | 条件 | 单条 `media` 含多文件 `files` 时指向第几个文件（从 0 开始） |

---

## Person

社交图谱里的一个人物。规则见[概念与规则 §8](concepts.md#8-社交图谱以用户为中心的人物)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_id` | `string` | 是 | 代号，前缀 `p_`，永不改变。用户本人在接口里也可以写成 `me` |
| `person_type` | `enum` | 是 | `user` 用户本人 / `human` 人 / `agent` 和用户对话的 agent |
| `name` | `string` | 否 | 名字；服务还不知道时不返回 |
| `aliases` | `string[]` | 是 | 别名、称呼，如“三哥”“张总”；可以为空数组 |
| `spoken_names` | `string[]` | 否 | 名字常被听成的写法、英文名，如 `["Owen", "欧雯"]`；没有时不返回。名字和别名的拼音服务自己会算，不用写在这里 |
| `description` | `string` | 否 | 描述，如“A 项目的产品经理，戴眼镜” |
| `relation_to_user` | `string` | 否 | 和用户的关系，如“同事”“妈妈”；更细的关系见 [Relation](#relation) |
| `source` | `enum` | 是 | `user` 用户创建或确认过 / `imported` 调用方提供 / `memory` 社交图谱记忆提取 / `inferred` 服务判断 |
| `confidence` | `number` | 条件 | `source` 为 `inferred` 时有：这个人物身份的置信度，0 到 1 |
| `appearance` | `string` | 否 | 外貌：发型、脸型、身形、常有的表情（用户写的，或服务从样本写的）|
| `voice_traits` | `string` | 否 | 声音特点：音色、口音、语速、说话习惯 |
| `profile` | `PersonProfile` | 否 | 人物画像：上层几项 + 信号，见 [PersonProfile](#personprofile)；还没有画像时不返回 |
| `interpretation` | `PersonInterpretation` | 否 | 画像的第二层（解读）的当前一份，见 [PersonInterpretation](#personinterpretation)；只在[读一个人物](api.md#get-v1personperson_id)时返回，人物列表、图谱里没有；还没有、或者每一项都证据不足时不返回 |
| `samples` | `SampleCount` | 是 | 各类样本的数量：`{ voice: integer, face: integer, body: integer }`，只数能作为锚点的 |
| `sample_counts` | `object` | 是 | 各类样本按种类的数量：`{ voice: { anchor, observed }, face: {…}, body: {…} }`；`anchor` 含质量不够、没成为锚点的（所以可能比 `samples` 大），`observed` 是比对时留下的观察样本 |
| `appearance_count` | `integer` | 是 | 在多少条原文里出现过 |
| `created_at` | `time` | 是 | 创建时间 |
| `updated_at` | `time` | 是 | 最近修改时间 |

```json
{
  "person_id": "p_3", "person_type": "human", "name": "张三", "aliases": ["三哥"], "spoken_names": ["Sam"],
  "description": "A 项目的产品经理", "relation_to_user": "同事", "source": "user",
  "appearance": "短发，个子高，说话时习惯向前倾", "voice_traits": "声音偏低，语速快，句尾收得干脆",
  "profile": {
    "core": { "value": "把组里的事都当成自己的事，宁可自己多做，也不愿意开口让别人留下来。……",
              "value_template": "把组里的事都当成自己的事……", "source": "inferred", "updated_at": "2026-11-11T22:10:00+08:00" },
    "signs": { "value": [
                 { "day": "2026-11-10", "kind": "choice", "what": "周会上当面说排期排不下，散会后一个人把方案改到晚上九点", "source": "life_timeline", "unit": "day:2026-11-10" },
                 { "day": "2026-11-11", "kind": "gap", "what": "嘴上说方案大家定，最后用的还是他自己那一版", "source": "life_timeline", "unit": "day:2026-11-11" } ],
               "source": "inferred", "updated_at": "2026-11-11T22:10:00+08:00" }
  },
  "samples": { "voice": 1, "face": 1, "body": 0 },
  "sample_counts": { "voice": { "anchor": 1, "observed": 3 }, "face": { "anchor": 1, "observed": 0 }, "body": { "anchor": 0, "observed": 0 } },
  "appearance_count": 12,
  "created_at": "2026-11-01T16:00:00+08:00", "updated_at": "2026-11-07T18:00:00+08:00"
}
```

### PersonSample

描述一个人物的样本：照片、声音、形体。注册或确认后成为识别用的锚点（[规则](concepts.md#84-认错的防护宁可不认也不认错)）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `sample_id` | `string` | 是 | ID，前缀 `smp_` |
| `modality` | `enum` | 是 | `voice` 声音 / `face` 人脸 / `body` 形体 |
| `kind` | `enum` | 是 | `anchor` 用户注册或确认过的锚点 / `observed` 比对时留下的观察样本（下次比对拿来比，不显示给用户）|
| `ref` | [FileRef](#fileref) | 条件 | 单独上传的样本文件（照片、一段录音），和 `from` 二选一 |
| `from` | `SampleFrom` | 条件 | 从已有原文里截取，和 `ref` 二选一；`locator` 里可带 `region` 画框 |
| `quality` | `number` | 是 | 质量分，0 到 1；低于 0.6 `【初值】` 的不作为锚点。上传的声音文件不检查音频内容，质量由调用方保证 |
| `usable` | `boolean` | 是 | 是否作为识别锚点 |
| `reason` | `string` | 条件 | `usable` 为 `false` 时有：如“太短”“有多人说话”“没有检测到人脸” |
| `created_at` | `time` | 是 | 添加时间 |
| `download` | `SampleDownload` | 条件 | 只在[样本列表](api.md#get-v1personperson_idsamples)里、样本是上传的文件（有 `ref.blob_id`）时有：`{ url, expires_at, bucket, object_key }`，前两项同[文件下载地址](api.md#get-v1blobsblob_id)，后两项供同桶受信服务直接读取对象 |

**SampleFrom**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item_id` | `string` | 是 | 哪条原文 |
| `locator` | [Locator](#locator) | 是 | 原文中的位置，如 `{ "time_ms": [12000, 18000] }`；图片、视频可加 `region` 画框：`{ "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4 }`（0–1 的相对坐标）|

### PersonProfile

用户本人（`me`）的深度心理画像，也就是他的**人生快照**（最新一版）：基础部分回答“他是个什么样的人，正在变成什么样的人”；
供料的记忆类型另外负责几节（人生叙事：人生经历、正在经历的事）。身边其他角色的刻画与共同经历在 [SocialGraphData](#socialgraphdata)。底层是信号（有信号的时刻），基础部分从全部信号里蒸馏出来。
每天一版（同一天覆盖），历史版本用 [`GET /v1/person/{person_id}/snapshots`](api.md#get-v1personperson_idsnapshots)、
[`POST /v1/person/snapshots:list`](api.md#post-v1personsnapshotslist) 取。基础部分用户也可以自己写。规则见[概念与规则 §8.7](concepts.md#87-人物画像)。

结构是「项 → 内容 + 元数据」的对象。**模型写的项只在材料足以判断时才有：还看不出来的项不返回**——不是空串，也不会写成“目前只看到……”“看不出来”这类说明，调用方拿到的每一项都是真实的画像内容。


| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `value` | `string` \| `object[]` | 是 | 模型写的项是一段话；`signs` 是信号的数组（下表）；代码算的节是对象数组（如 `life_timeline_ongoing`）。提到的人已换成现在的名字（本人是他的名字，没有名字时是“你”；身份未确认的是“某人”）|
| `value_template` | `string` | 条件 | 上层项的内容里提到了人时有：人物用代号的原文（同记忆的 `content_template`），改名、合并后可以重新渲染 |
| `source` | `enum` | 是 | `user` 用户写的 / `imported` 调用方写的 / `inferred` 服务用模型写的 / `derived` 记忆类型用代码从自己的数据里算的（不能改） |
| `locked` | `boolean` | 否 | 用户写过就是 `true`，服务不再覆盖这一项 |
| `updated_at` | `time` | 是 | 这一项最近一次变化 |

| 项 | 类型 | 谁有 | 说明 |
|---|---|---|---|
| `situation` | text | 本人 | 处境：人生阶段、在哪、做什么、身边最重要的人、生活节奏 |
| `disposition` | text | 本人 | 性情：怎么说话、怎么对人对事、压力下怎样（只认反复出现的行为） |
| `pursuits` | text | 本人 | 在意与追求：目标、看重的东西、担忧，把他做的事串起来的那个想要 |
| `core` | text | 本人 | 人物内核：他在把自己活成什么样的人，什么是他丢了就不是他的 |
| `self_story` | text | 本人 | 他的说法：他怎么解释自己，这套说法让他不必面对什么 |
| `tension` | text | 本人 | 张力：内核里拧着的那一处，两头各是什么 |
| `emotional_state` | text | 本人 | 情绪与压力：最近这段时间的状态（会波动，和上一版比在加重还是缓和）；面对压力的底色写在 `disposition` |
| `stress_index` | `object` | 本人 | 压力指数：`{ "score": 0–100 的整数, "level": "轻松 / 平和 / 略有压力 / 压力较大 / 严重透支" }`，最近这段时间的压力，越大越接近 100；档位按分数换算：0–20 轻松、21–40 平和、41–60 略有压力、61–80 压力较大、81–100 严重透支（锚点含义见 `domain/graph/profile.STRESS_LEVELS`）|
| `flaws` | text | 本人 | 弱点与盲区：反复让他吃亏或伤到别人、他自己没意识到或不承认的模式（多是长处推过了头）；要有实际代价 |
| `relating` | text | 本人 | 关系模式：对工作伙伴、朋友、家人、伴侣分别怎么相处，靠近还是保持距离、冲突时怎样 |
| `arc` | text | 本人 | 弧光：人的变化（不是事情的先后）；还没看到变化时照实说 |
| `mbti` | [MbtiType](#mbtitype) | 本人 | MBTI 人格类型：按日常言行推测的四个偏好和类型，**推测，仅供参考，不是测评结果**；四个维度都判断得出来才有，有一个看不出来整项不返回 |
| `life_timeline_experience` | text | 本人 | 人生经历：按阶段写走过的路和关键转折（人生叙事负责，模型写） |
| `life_timeline_ongoing` | `object[]` | 本人 | 正在经历的事：那天还没结束的事件，最多 5 件，每件 `{ "event_id", "title", "status", "since", "latest", "latest_day" }`（人生叙事负责，代码从事件线算） |
| `signs` | `Sign[]` | 本人 | 上面几项的依据。只由服务写，不能用接口改；按日期从早到晚，最多 40 条 `【初值】` |
| `_meta` | object | 本人 | 这一版的来路：`{ "trigger": { "memory_type", "unit" }, "changed": [项] }` |

#### MbtiType

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | `string` | 四个字母，如 `INTJ` |
| `name` | `string` | 类型名，如“架构师”（参照 16Personalities 中文版的叫法） |
| `group` | `string` | 分组：分析家（NT）/ 外交家（NF）/ 守卫者（SJ）/ 探索者（SP） |
| `summary` | `string` | 这一类人的特点，固定说明，不是针对这个人写的 |
| `axes[]` | `object[]` | 四个维度，固定顺序 EI、SN、TF、JP：`{ "axis": "EI", "pick": "I", "word": "Introversion", "name": "内向", "meaning": "…", "why": "…" }`。`word`、`name`、`meaning` 是这个字母的固定含义；`why` 是对这个人的判断依据，提到人时用代号（同 `value_template` 的规则渲染） |

四个维度的含义参照 Myers & Briggs Foundation 对偏好的定义：E/I 是精力从哪来、注意力朝外还是朝内（不等于日常说的健谈或害羞），S/N 是更信具体事实还是更看整体和可能，T/F 是做决定更看客观逻辑还是人和价值，J/P 是喜欢定下来还是保持开放。

项是**可扩展的**：服务端新增一项、记忆类型新增一节都不改协议；记忆类型的节键名带记忆类型前缀。顺序是基础部分、各记忆类型的节、`signs`、`_meta`。
用户能写、能锁定的只有基础部分。

**Sign**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `day` | `string` | 是 | 哪一天，`YYYY-MM-DD`（用户时区） |
| `kind` | `enum` | 是 | `choice` 选择（两样只能要一样时要了什么）/ `repeat` 反复（一再出现的话、反应）/ `unusual` 反常（和平时不一样的一刻）/ `unsaid` 没说的（绕开的问题、抢先的解释）/ `gap` 言行之差 |
| `what` | `string` | 是 | 发生了什么，一句话，只有事实；提到的人已换成名字 |
| `what_template` | `string` | 条件 | `what` 里提到了人时有：人物用代号的原文 |
| `source` | `string` | 是 | 这条信号来自哪种记忆类型的材料，如 `life_timeline` |
| `unit` | `string` | 是 | 来自那种记忆的哪个单元，如 `day:2026-11-10`；这个单元重写后，它名下的信号整体替换 |

### PersonInterpretation

画像的第二层：基于画像的解读（规则见[概念与规则 §8.8](concepts.md#88-画像的第二层解读)）。只由服务写，不能用接口改；第一期只有用户本人有。
`GET /v1/person/{person_id}` 返回当前的解读：每一项各自最近一次写出内容的那一版（三项可能来自不同的日子，看各自的 `based_on`）；`snapshots:list` 每一版快照带同一天写出的项。没有内容的项不返回（不是空串）；一项都没有时整个对象不返回。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `growth` | `InterpretationItem` | 否 | 成长与变化（含认知迭代）：不同时间的你放在一起对照，变了什么、想法怎么更新、什么始终没变 |
| `parallel` | `InterpretationItem` | 否 | 平行时空：在一个真实面临过的重大岔口上推演另一条路，再回到现在 |
| `letter` | `InterpretationItem` | 否 | 人生来信：写给你的一封信，心里话和建议 |

**InterpretationItem**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `value` | `string` | 是 | 正文，对本人说“你”；提到的人已换成现在的名字 |
| `value_template` | `string` | 条件 | 正文里提到了别人时有：人物用代号的原文（同 PersonProfile 的 `value_template`） |
| `updated_at` | `time` | 是 | 这一项写成的时间（同一天写了多次时是最后一次写出内容的那次）；调用方比较它就知道有没有新内容 |
| `based_on` | `string` | 是 | 这一项依据的画像快照日期，`YYYY-MM-DD`（用户时区），也是它写成的那一天 |

```json
{
  "growth": { "value": "九月的你，把这份工作当成给交易攒子弹的地方……", "updated_at": "2026-11-20T21:10:00+08:00", "based_on": "2026-11-20" },
  "letter": { "value": "见字如面。上周四晚上你一个人把方案改到九点……", "updated_at": "2026-11-22T22:40:00+08:00", "based_on": "2026-11-22" }
}
```

### IdentifySubject

[身份比对](api.md#post-v1personidentify)里的一个待识别对象：录音里的一个说话人、照片里的一张脸、视频里的一个人。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `key` | `string` | 是 | 调用方给它的标识，如 ASR 的 `spk1`、人脸检测的 `face_2`，原样返回 |
| `samples` | `IdentifySample[]` | 是 | 代表片段，1–5 段 `【初值】`，见下表 |
| `hint` | `object` | 否 | 调用方已知的线索：`name` 显示名、`role`（`user` 表示用户本人）。线索只是线索，和样本矛盾时以样本为准 |

**IdentifySample**：`ref`、`from` 二选一。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ref` | [FileRef](#fileref) | 条件 | 上传好的音频、视频、图片 |
| `range_ms` | `[integer, integer]` | 否 | 音视频里的区间（毫秒）；视频不给区间时抽一帧 |
| `region` | `object` | 否 | 图片、视频里的框 `{ x, y, w, h }`，0–1 的相对坐标；不给是整张 |
| `from` | `SampleFrom` | 条件 | 已写入的原文里的一处 |
| `modality` | `enum` | 否 | `voice` / `face` / `body`；不给时用请求的 `modality` |

### IdentifyResult

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `key` | `string` | 是 | 同请求 |
| `status` | `enum` | 是 | `matched` 认出是已有人物 / `candidate` 可能是（置信度中档，不显示名字）/ `created` 认不出，新建了未知人物 / `unknown` 认不出且没有新建 |
| `person_id` | `string` | 条件 | `unknown` 时没有 |
| `person_type` | `enum` | 条件 | 有 `person_id` 时有：这个人物的类型，同 [Person](#person)（`user` 用户本人 / `human` / `agent`）。`matched` 且为 `user` 的就是用户本人，写转写时这个 `key` 的话写 `role: user`；`candidate` 只是“可能是”，不要据此当成本人 |
| `name` | `string` | 条件 | `matched` 且人物有名字时有 |
| `confidence` | `number` | 条件 | `matched`、`candidate` 时有，0 到 1 |
| `samples_added` | `string[]` | 条件 | `matched`、`created` 时有：这次留下的观察样本 ID（下次比对拿来比）|
| `reused` | `boolean` | 否 | `true`：这个 `key` 在这个场景（请求的 `thread_id`）里已经认出过，直接沿用了上次的结果，没有重新比对（[规则](api.md#post-v1personidentify)）|

### Identification

一张比对单：[`:identify`](api.md#post-v1personidentify) 提交后返回，结果按它取。保留 24 小时 `【初值】`，只有提交它的用户能取。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `identification_id` | `string` | 是 | ID，前缀 `idn_` |
| `status` | `enum` | 是 | `pending` 比对中 / `done` 完成 / `failed` 失败（文件截不出片段、模型反复失败），可以重提 |
| `results` | `IdentifyResult[]` | 条件 | `done` 时有，每个对象一条，顺序同请求 |
| `error` | `string` | 条件 | `failed` 时有：原因 |
| `created_at` | `time` | 是 | 提交时间 |
| `updated_at` | `time` | 是 | 最近变化时间 |

### Relation

两个人物之间的关系。和用户本人的关系也是一条 Relation（`from_person_id` 为用户本人）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `relation_id` | `string` | 是 | ID，前缀 `rel_` |
| `from_person_id` | `string` | 是 | 关系的一方 |
| `to_person_id` | `string` | 是 | 关系的另一方 |
| `type` | `string` | 是 | 关系，如“同事”“上级”“家人”“朋友”，按 `from` 看 `to` 的角度写：`from` 是用户、`to` 是张三、`type` 是“上级”，表示张三是用户的上级 |
| `description` | `string` | 否 | 补充说明 |
| `source` | `enum` | 是 | 同 Person |
| `confidence` | `number` | 条件 | `source` 为 `inferred` 时有 |
| `created_at` | `time` | 是 | 创建时间 |

### Attribution

原文里某一处归属到哪个人物：谁说的、提到了谁、画面里有谁。服务识别后写入，读原文时随 Item 返回。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `locator` | [Locator](#locator) | 是 | 原文中的位置：对话是 `message_id`，音视频是 `time_ms` |
| `role` | `enum` | 是 | `speaker` 说话人 / `mentioned` 被提到 / `present` 出现在画面里 |
| `person_id` | `string` | 是 | 归属到的人物 |
| `name` | `string` | 否 | 人物当前的名字；置信度为中档时不返回 |
| `source` | `enum` | 是 | 同 Person |
| `confidence` | `number` | 条件 | `source` 为 `inferred` 时有 |

```json
[
  { "locator": { "message_id": "m1" }, "role": "speaker", "person_id": "p_1", "name": "我", "source": "user" },
  { "locator": { "message_id": "m1" }, "role": "mentioned", "person_id": "p_3", "name": "张三", "source": "inferred", "confidence": 0.93 },
  { "locator": { "message_id": "m2" }, "role": "speaker", "person_id": "p_2", "name": "Claude Code", "source": "imported" }
]
```

### Mention

记忆正文、Segment 里提到的人物。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_id` | `string` | 是 | 人物 |
| `name` | `string` | 否 | 当前的名字；身份未确认时不返回，正文里显示为“某人” |
| `confirmed` | `boolean` | 是 | 这个人物的身份是否已确认 |

---

## Withheld

需要确认的一组数据。每组是“一个写入方 × 一个 subtype”，一张票据。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kind` | `enum` | 是 | 这组数据的 kind |
| `subtype` | `string` | 是 | 这组数据的 subtype |
| `owner_app_id` | `string` | 是 | 这组数据写入方的 `app_id`。读取方用它判断自己能不能批准：第三方 app 不能批准别的 app 的数据，只能引导用户去写入方 app 授权 |
| `owner_app_name` | `string` | 是 | 写入方的显示名，弹窗里告诉用户“这是哪个 app 的数据” |
| `count` | `integer` | 是 | 这组被挡住的数据（Item）条数，覆盖这次读取的全部匹配项，不限于当前页（人生叙事列表按页统计，见[接口](api.md#post-v1memorieslife_timelinelist)）。对话只挡住了几条消息时也按 1 条 Item 计。被挡住的是记忆时，数的是这一组里记忆来源的原文，不是记忆条数 |
| `by_visibility` | `map<string, integer>` | 是 | 按数据本身的密级统计条数，如 `{ "once": 80, "app": 20 }`，合计等于 `count`。不管是被密级还是被权限设置挡住，都按数据的密级计。对话只挡住了几条消息时，按这些消息里最严的密级计 |
| `time_range` | `[time, time]` | 是 | 这组数据的起止时间 |
| `items` | [WithheldItem](#withhelditem)`[]` | 是 | 被挡住的数据，按 `occurred_at` 从新到旧，最多 200 条 `【初值】`；全部列表用 `GET /v1/tickets/{ticket_id}/items` 从头翻页。被挡住的是记忆时，列的是这一组里记忆来源的原文 |
| `ticket` | `string` | 是 | 票据 ID，前缀 `tk_` |

### WithheldItem

只有 ID 和时间，不给内容。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item_id` | `string` | 是 | 被挡住的数据 |
| `occurred_at` | `local_time` | 是 | 这条 Item 的发生时间（Item 的 `occurred_at`，原样返回） |

---

## Permission

权限设置：写入方的某些数据 × 一个读取方 × 一个级别。弹窗批准、首次使用时授权、设置页调整、写入方共享，写入的都是它。规则见[概念与规则](concepts.md#55-权限设置)。样例：[permission.json](examples/responses/permission.json)（服务返回的完整对象）；写入用的请求见 [permission-put.json](examples/requests/permission-put.json)

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `permission_id` | `string` | 是 | ID，前缀 `perm_` |
| `owner_app_id` | `string` | 是 | 数据写入方的 `app_id` |
| `owner_app_name` | `string` | 是 | 写入方的显示名 |
| `target` | [PermissionTarget](#permissiontarget) | 是 | 哪些数据 |
| `grantee_app_id` | `string` | 是 | 读取方的 `app_id`；`level` 为 `domain` 时为 `"*"`，表示账号域内所有 app |
| `grantee_app_name` | `string` | 条件 | 读取方的显示名；`grantee_app_id` 为 `"*"` 时不返回 |
| `level` | `enum` | 是 | `deny` 禁止 / `once` 每次询问 / `session` 指定会话内允许 / `app` 一直允许 / `domain` 账号域内都允许。没有有效期 |
| `session_id` | `string` | 条件 | `level` 为 `session` 时才有：读取方当前会话的 `external_id`，在这个会话内永久有效。每个会话各一条设置 |
| `set_by` | `enum` | 是 | `ticket` 弹窗批准 / `settings` 设置页或首次使用时授权 / `owner` 写入方共享 |
| `updated_at` | `time` | 是 | 最近修改时间 |

`owner_app_id`、`target`、`grantee_app_id` 都相同的设置只有一条，再次设置就是修改；`session` 级别再加上 `session_id`，每个会话各一条。`item_ids` 不同就是不同的设置：要授权超过 1000 条，分几次提交，每次生成一条设置；数据多到这个程度，一般应改用 `scope` 授权一类数据。

### PermissionTarget

`scope` 和 `item_ids` 二选一：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `scope` | `string` | 条件 | 一类数据：`kind/subtype`，支持前缀，如 `event/health.heart_rate`、`event/health.*`。覆盖以后新写入的数据 |
| `item_ids` | `string[]` | 条件 | 指定的几条数据，最多 1000 条 `【初值】`，必须都是 `owner_app_id` 写入的、属于同一用户的数据。比较两个设置是否相同时按集合比较，与顺序无关 |

---

## AppProfile

样例：[app-profile.json](examples/requests/app-profile.json)

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `context` | [Context](#context) | 否 | 全 app 通用的说明 |
| `types` | `map<string, TypeConfig>` | 否 | 本 app 对某类数据的配置，键是完整的 `kind/subtype`（不支持前缀），如 `media/screen.screenshot` |
| `memory_types` | `string[]` | 否 | 本 app 的数据交给哪些记忆类型（[规则](concepts.md#63-记忆层按类型垂直建模)）：只能填部署里已启用的类型，填了没启用的返回 422；`[]` 表示都不交；不写交给全部启用的类型 |
| `context_recipes` | `map<string, ContextRecipe>` | 否 | 上下文包的组合规则，键是规则名，如 `default`、`daily_letter`（小写字母、数字、下划线）。没配 `default` 时使用平台的默认规则：全部记忆类型、各用默认值（[ContextRecipe](#contextrecipe)） |

**`types` 和[类型注册](#typedefinition)的区别**：

| | AppProfile 的 `types` | 类型注册 TypeDefinition |
|---|---|---|
| 回答什么 | **本 app** 写这类数据时的习惯：背景说明、默认密级 | 这类数据**本身**长什么样：结构、字段含义、哪些字段交给模型 |
| 谁来配 | 每个 app 配自己的，互不影响 | 标准类型由平台，`x.<app_id>.*` 由该 app，全局只有一份 |
| 能配哪些类型 | 任何本 app 能写入的类型，标准的或自己的 `x.<app_id>.*` 都行 | 只能注册自己能管的 |
| 例子 | Mac 助理：“截图每 30 秒一张，锁屏画面忽略，默认密级 `app`” | 平台：“`health.heart_rate` 的 payload 有 `value`、`unit`，`unit` 固定为 `bpm`” |

两者都是可选的。`types` 里没配的类型照常写入，只是没有这一层说明和默认密级（密级按默认的 `app`）。

**写入时 subtype 的几种情况**：

| subtype | 结果 |
|---|---|
| 标准名字，在平台清单里 | 写入，payload 按平台定义的结构校验 |
| 标准名字，不在平台清单里（如自己编的 `health.mood`） | 拒绝，`schema_invalid`。要么向平台申请加入清单，要么改用 `x.<app_id>.mood` |
| `x.<本 app 的 app_id>.*`，已注册 | 写入，按注册的 `schema` 校验 |
| `x.<本 app 的 app_id>.*`，未注册 | 写入，不校验，LLM 只能靠字段名理解 |
| `x.<别的 app 的 app_id>.*` | 拒绝，`forbidden`。自定义类型只有它的 app 能写；多个 app 要写同一类数据，升级成标准 subtype |

上面每种情况都和 AppProfile 的 `types` 无关：`types` 只影响说明和默认密级，不决定能不能写。

### TypeConfig


| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `context` | [Context](#context) | 否 | 这类数据的说明 |
| `default_visibility` | `enum` | 否 | 单条没传 `visibility` 时使用，视为调用方已声明。取值同密级；不配置时默认 `app` |

### ContextRecipe

一套上下文包的组合规则：默认用哪些记忆类型、每种要多少、怎么取。规则见[概念 §6.8](concepts.md#68-上下文包-contextpackage)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `description` | `string` | 否 | 这套规则用在什么场景 |
| `memory_types` | `enum[]` | 否 | 默认用哪些记忆类型，按顺序组装；不配时用全部记忆类型（按平台的类型顺序）。请求里的 `memory_types` 优先于它 |
| `types` | `map<string, TypeRecipe>` | 否 | 每种记忆的条数和参数，键是 `memory_type`；没配的类型用该类型的默认值 |
| `include_segments` | `boolean` | 否 | 是否附上记忆引用到的 Segment（带多模态附件），默认 `false` |
| `dedup` | `boolean` | 否 | 带 `query` 时是否对多外部记忆类型的命中执行跨渠道混合去重（字面切片 + 多语言向量余弦 + 数字/极性护栏，并在合并项记录 `corroborated_by` 共识来源），默认 `false` |
| `conflict_segments` | `boolean` | 否 | 带 `query` 且开启 `dedup` 时，若检测到不同记忆切面对同一个 `Segment` 抽出了数值或极性冲突，是否按需附上冲突 `Segment` 原文供仲裁，默认 `false` |
| `max_hits` | `integer` | 否 | 带 `query` 时跨全部外部记忆类型全局保留的最高分命中总条数上限（1–200）；不配时仅按各类型的 `limit` 独立截断 |

平台的默认规则 `default` 是 `{}`：全部记忆类型、各用默认值。

### TypeRecipe

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `limit` | `integer` | 否 | 这一类最多几条，默认 20，最大 100 `【初值】` |
| `params` | `object` | 否 | 类型专属参数：`life_timeline` 见下表 |

`life_timeline` 的 `params`：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `levels` | `enum[]` | 否 | 要哪几级：`day` / `month` / `year` / `event`（人生事件的梗概，`data` 是 [LifeEvent](#lifeevent) 的卡片字段），默认 `["day"]`；带问题读取时由规划决定（问一件事的进展会选上 `event`） |
| `lookback_days` | `integer` | 否 | 请求没给时间范围时，往回看多少天，默认 7 `【初值】` |

---

## TypeDefinition

样例：[type-registration.json](examples/requests/type-registration.json)

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `version` | `string` | 是 | 类型版本，内容每改一次就要换一个新值，如 `"1"` → `"2"` |
| `schema` | `object` | 否 | payload 的 JSON Schema（和 OpenAI 工具调用的参数定义是同一种写法，支持嵌套）；注册后写入时校验 |
| `memory_fields` | `string[]` | 否 | 清洗成观察、构建记忆时交给模型的字段路径白名单；不配就是整个 payload。路径指向对象或数组时，包含它下面的全部内容 |
| `context` | [Context](#context) | 否 | 字段含义、枚举值等；`fields` 的键是字段路径 |

**字段路径**：`.` 进入对象，`[]` 表示数组的每个元素，如 `article.author.name`、`highlights[].score`。`memory_fields`、`context.fields` 用这种写法；Locator 的 `field` 指向具体某一处，数组写下标（从 0 开始），如 `highlights[1].text`。

**服务怎么用注册信息**（以[样例](examples/requests/type-registration.json)的阅读笔记为例）：

| 环节 | 用到什么 | 做什么 |
|---|---|---|
| 写入 | `schema` | 校验 payload：缺了必填的 `highlights`、`score` 写成了字符串，这条就被拒绝（`schema_invalid`，`details.path` 指出位置），同批其他条目不受影响。没注册 `schema` 时不校验 |
| 清洗：挑字段 | `memory_fields` | 只把白名单里的字段交给模型。样例里 `internal_id` 不在白名单，模型看不到 |
| 清洗：说明字段 | `context`、`schema` 里的 `description` 和 `enum` | 和字段一起交给模型，让它知道 `score: 5` 是“最重要”、`status: done` 是“读完”。同一个字段两处都写了，以 `context.fields` 为准 |
| 清洗成观察 | 以上全部 | 生成 Segment 的条目和理解结果，来源记到具体字段：`{ "field": "highlights[0].text" }`；记忆再从 Segment 构建 |
| 溯源 | — | 原文按写入时的样子返回，不受 `memory_fields` 影响 |

不用于：聚合（`custom` 不做数值聚合）、筛选和检索、权限判断。`custom` 接入观察层的时间见[概念 §6.2](concepts.md#62-观察层item--segment--observation)。

- `context.fields` 只帮模型理解，不是白名单：没写说明的字段，模型也能看到。不想发给模型的字段，用 `memory_fields` 排除。
- 服务记下每条 Item 写入时对应的类型版本（调用方用 `type_version` 声明，不声明就是当时的默认版本）。注册新版本只影响之后写入的数据：老数据不按新 `schema` 重新校验；要按新的 `memory_fields` 和说明重新生成，调用[重新处理接口](api.md#post-v1itemsitem_idreprocess)。

---

## App

样例：[admin-register-app.json](examples/requests/admin-register-app.json)

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app_id` | `string` | 是 | app 的唯一标识，由平台注册时指定，小写字母、数字、连字符，如 `macos-assistant`；注册后不可修改。其他对象里的 `<角色>_app_id` 存的都是它 |
| `name` | `string` | 是 | 显示名，如“Mac 助理”，给用户看，可以修改。其他对象返回的 `<角色>_app_name` 就是它 |
| `owner` | `string` | 是 | 负责人 |
| `account_domain` | `string` | 否 | 默认和 `app_id` 相同，即单独一个域；有数据后不可修改 |
| `read_scopes` | `string[]` | 否 | 能读别的 app 的哪类数据，每项是 `kind/subtype`，支持前缀，最宽为 `*/*`；默认为空。只放开类型，不放开密级；任何权限设置都突破不了它 |
| `trust` | `enum` | 否 | `first_party` 第一方（内部 app）/ `third_party` 第三方（默认）。只有第一方 app 能批准、修改别的 app 写入的数据的权限设置 |
| `status` | `enum` | 否 | `active`（默认）/ `disabled` |

---

## Change

一条变更通知：某条数据、记忆或权限设置发生了什么。调用方用 [`GET /v1/changes`](api.md#get-v1changes) 按游标拉取，知道异步处理的进展，不用逐条查询。样例：[changes.json](examples/responses/changes.json)

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `seq` | `integer` | 是 | 序号，在本 app 的变更流内递增，可能不连续。用于排序和去重 |
| `type` | `enum` | 是 | 发生了什么，取值见下表 |
| `at` | `time` | 是 | 发生时间 |
| `user_id` | `string` | 是 | 这条变更属于哪个用户 |
| `item_id` | `string` | 条件 | `item.*`、`processing.*`、`attribution.updated` 时有 |
| `version` | `integer` | 条件 | Item 的版本：`item.created`、`item.updated`、`processing.*` 时有 |
| `stage` | `enum` | 条件 | `processing.*` 时有：`segmenting` 进入观察层 |
| `memory_id` | `string` | 条件 | `memory.*` 时有 |
| `memory_type` | `enum` | 条件 | `memory.*` 时有 |
| `permission_id` | `string` | 条件 | `permission.*` 时有 |
| `person_id` | `string` | 条件 | `person.*` 时有（`person.identified` 除外） |
| `identification_id` | `string` | 条件 | `person.identified` 时有：哪张[比对单](#identification) |
| `status` | `enum` | 条件 | `person.identified` 时有：比对单的结果 `done` / `failed` |
| `merged_into` | `string` | 条件 | `person.merged` 时有 |
| `relation_id` | `string` | 条件 | `relation.*` 时有 |

| `type` | 什么时候产生 |
|---|---|
| `item.created` | Item 首次写入 |
| `item.updated` | Item 被覆盖、对话合并了消息，或只改了密级（这时 `version` 不变） |
| `item.deleted` | Item 被删除（已进入观察层的，相关的段和记忆随后异步更新，产生各自的 `memory.*` 变更） |
| `processing.completed` | Item 某个版本的某个处理阶段完成（覆盖后会重新处理，所以同一条 Item 会有多次） |
| `processing.failed` | 某个处理阶段失败 |
| `memory.created` | 产生新记忆，如人生叙事新的一天 |
| `memory.updated` | 记忆内容更新，如那一天有了新素材 |
| `memory.deleted` | 记忆不再存在，如那一天的素材全部作废 |
| `life_event.updated` | 人生事件新建或更新（带 `event_id`）；事件的梗概、叙事不发 `memory.*` |
| `life_event.deleted` | 人生事件不再存在（它的记录都作废了） |
| `permission.updated` | 权限设置新增或修改 |
| `permission.deleted` | 权限设置被删除 |
| `person.created` / `person.updated` / `person.deleted` | 人物新增 / 内容或样本变化 / 被删除 |
| `person.merged` | 人物被合并，`person_id` 是被合并掉的，`merged_into` 是保留的 |
| `person.identified` | 一张身份比对单比完了（成功或失败），按 `identification_id` [取结果](api.md#get-v1personidentificationsidentification_id)，不用轮询 |
| `relation.updated` / `relation.deleted` | 关系新增或修改 / 被删除 |
| `attribution.updated` | 某条原文里的归属变了（如用户确认“这段是张三”），重新读这条原文或它的记忆即可拿到新结果 |

只给 ID，不给内容。需要内容时用 ID 去读，照常走权限判定。

---

## AuditRecord

一条访问记录：哪个 app、什么时候、为什么、对哪个用户的哪些数据做了什么，结果如何。和 [Change](#change) 的区别：Change 记“数据发生了什么”，审计记“谁动了数据”。只记 ID，不存内容。样例：[audit.json](examples/responses/audit.json)

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `audit_id` | `string` | 是 | ID，前缀 `aud_` |
| `at` | `time` | 是 | 操作时间 |
| `account_domain` | `string` | 是 | 数据所属的账号域 |
| `user_id` | `string` | 是 | 数据所属的用户 |
| `actor_app_id` | `string` | 是 | 执行这次操作的 app 的 `app_id` |
| `actor_app_name` | `string` | 是 | 执行方的显示名 |
| `action` | `enum` | 是 | 做了什么操作，取值见下表 |
| `purpose` | `string` | 否 | 调用方在 `access.purpose` 里声明的用途，只留痕，不作为放行依据 |
| `session_id` | `string` | 否 | 调用方在 `access.session_id` 里声明的会话 |
| `decision` | `enum` | 是 | `allow` 全部放行 / `partial` 部分放行，其余进了 `withheld` / `deny` 拒绝，见下表 |
| `permission_ids` | `string[]` | 否 | 这次放行依据的权限设置，一次读取可能命中多条；全部按密级放行时不返回 |
| `resources` | `string[]` | 是 | 涉及的 ID，含义随 `action` 不同，见下表；可以为空数组 |
| `withheld` | [Withheld](#withheld)`[]` | 否 | 读取类操作中被挡住、需要确认的汇总；没有时不返回 |

**`action` 和 `resources`**：只有下面这些操作写审计。普通写入不写审计，写入的变化由 Change 记录。

| 类别 | `action` | `resources` 记什么 |
|---|---|---|
| 读取 | `context.query`、`memories.life_timeline.list`、`memories.life_timeline.get`、`items.get`、`blobs.get`、`tickets.read` | 实际返回了内容的 Memory、Segment、Item、Blob ID。被挡住的不在这里，在 `withheld`。对话只有部分消息被挡住时，这个 Item 两边都有：返回了其余消息，所以在 `resources`；被挡住的消息记在 `withheld` |
| 授权 | `tickets.approve` | 批准涉及的 Item ID；整类授权时为空数组，看 `permission_ids` |
| | `permissions.put`、`permissions.delete` | 空数组；被修改或删除的设置在 `permission_ids` |
| | `items.set_visibility` | 被修改的 Item ID |
| 人物 | `persons.create`、`persons.update`、`persons.delete`、`persons.merge`、`persons.samples`、`persons.relations`、`persons.assign` | 涉及的人物、样本、关系 ID，以及被改归属的 Item ID |
| | `persons.identify` | 比对单的 `identification_id` |
| 删除 | `items.delete` | 被删除的 Item ID |
| | `data.delete` | 删除任务的 `deletion_id`。删除是异步的、数量可能很大，不逐条列出 |
| | `users.delete` | 注销的 `deletion_id`（app 发起的注销；平台发起的不写审计）。`user_id` 是被注销的用户 |

**`decision` 什么时候是什么**：

| `decision` | 情况 |
|---|---|
| `allow` | 全部放行；授权、删除类操作成功 |
| `partial` | 读取时部分返回，其余进了 `withheld` |
| `deny` | 被拒绝：没有资格（403），或审计写入失败而拒绝读取（503，异步补记）。因为不在 `read_scopes` 里返回 404 的读取也记作 `deny`，不记录更多信息 |

记录保留 180 天 `【初值】`。
