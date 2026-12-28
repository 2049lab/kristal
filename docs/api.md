# HTTP 接口文档

本文定义 Kristal 作为独立 HTTP 服务运行（`kristal serve`）时的全部接口契约，按“先看全流程与场景选型，再看每个接口”组织。若以嵌入式 Python 库模式（`from kristal import Kristal`）或官方签名客户端（`KristalClient`）集成，请同时参考 **[Python SDK 核心 API 文档](sdk.md)**。字段类型、必填写法见[数据结构 · 类型约定](data-model.md#类型约定)，对象定义见[数据结构](data-model.md)，领域规则见[概念与规则](concepts.md)。

每个接口都按同一个顺序写：**用途与使用场景 → 认证 → 请求（参数、字段表、真实样例）→ 响应（字段表、真实样例）→ 错误 → 规则**

- [0. 全流程](#0-全流程)
- [1. 通用约定](#1-通用约定)
- [2. 令牌](#2-令牌) · [3. 文件](#3-文件) · [4. 写入](#4-写入) · [5. 溯源与纵切面检索](#5-溯源与纵切面检索) · [6. 删除](#6-删除) · [7. 上下文包](#7-上下文包)
- [8. 人物](#8-人物) · [9. 人生叙事](#9-人生叙事) · [9.5 社交图谱记忆](#95-社交图谱记忆)
- [10. 授权](#10-授权) · [11. 配置](#11-配置) · [12. 观测](#12-观测) · [13. 管理接口](#13-管理接口) · [14. 记忆工作台](#14-记忆工作台只读浏览与排查)

## 接口一览

**所有路径都在根路径之下**（[§1.2](#12-基本约定)，默认为空，部署时可用 `KRISTAL_BASE_PATH` 配置，如 `/api/mem`）：下文写的 `POST /v1/items:batch`，根路径为 `/api/mem` 时实际请求是 `POST https://<host>/api/mem/v1/items:batch`。

“认证”一列：**AK/SK** 只接受后端签名调用；**令牌或 AK/SK** 两种都行，用令牌时需要令牌带上该 scope。“用户”一列：用 AK/SK 调用时要不要带 `X-User-Id`（用令牌时用户已绑定在令牌里）。

| 分组 | 接口 | 用途 | 认证（令牌 scope） | 用户 |
|---|---|---|---|---|
| 令牌 | [`POST /v1/tokens`](#post-v1tokens) | 换短期令牌 | AK/SK | 必带 |
| 文件 | [`POST /v1/blobs`](#post-v1blobs) | 申请上传 | 令牌或 AK/SK（`blobs:write`） | 必带 |
| | [`POST /v1/blobs:batch`](#post-v1blobsbatch) | 批量申请上传 | 令牌或 AK/SK（`blobs:write`） | 必带 |
| | [`POST /v1/blobs/{blob_id}:complete`](#post-v1blobsblob_idcomplete) | 通知上传完成 | 令牌或 AK/SK（`blobs:write`） | 必带 |
| | [`POST /v1/blobs:register`](#post-v1blobsregister) | 登记已在对象存储上的对象（不上传） | 令牌或 AK/SK（`blobs:write`） | 必带 |
| | [`GET /v1/blobs/{blob_id}`](#get-v1blobsblob_id) | 文件信息和下载地址 | 令牌或 AK/SK（`blobs:read`） | 必带 |
| 写入 | [`POST /v1/items:batch`](#post-v1itemsbatch) | 批量写入 | 令牌或 AK/SK（`items:write`） | 必带 |
| | [`POST /v1/items/{item_id}:set-visibility`](#post-v1itemsitem_idset-visibility) | 修改密级 | 令牌或 AK/SK（`items:write`） | 必带 |
| | [`POST /v1/items/{item_id}:reprocess`](#post-v1itemsitem_idreprocess) | 重新处理 | 令牌或 AK/SK（`items:write`） | 必带 |
| | [`GET /v1/items:lookup`](#get-v1itemslookup) | 用 `external_id` 换 `item_id` | 令牌或 AK/SK（`items:write` 或 `items:read`） | 必带 |
| 溯源与原文 | [`GET /v1/items/{item_id}`](#get-v1itemsitem_id) | 读原文详情 | 令牌或 AK/SK（`items:read`） | 必带 |
| | [`POST /v1/items:get`](#post-v1itemsget) | 批量读原文 | 令牌或 AK/SK（`items:read`） | 必带 |
| | [`POST /v1/items:list`](#post-v1itemslist) | 按类型、来源、会话线与时间范围分页查原文 | 令牌或 AK/SK（`items:read`） | 必带 |
| 观察段 | [`POST /v1/segments:list`](#post-v1segmentslist) | 按类型、人物、素材线与时间范围分页查成段信息 | 令牌或 AK/SK（`segments:read`） | 必带 |
| | [`POST /v1/segments:get`](#post-v1segmentsget) | 按 ID 批量读成段信息详情 | 令牌或 AK/SK（`segments:read`） | 必带 |
| 删除 | [`DELETE /v1/items/{item_id}`](#delete-v1itemsitem_id) | 删除一条 | 令牌或 AK/SK（`items:write`） | 必带 |
| | [`POST /v1/data:delete`](#post-v1datadelete) | 按条件删除 | AK/SK | 必带 |
| | [`GET /v1/data/deletions/{deletion_id}`](#get-v1datadeletionsdeletion_id) | 删除进度 | AK/SK | 必带（查注销进度时不带） |
| | [`POST /v1/users:delete`](#post-v1usersdelete) | 注销用户（平台开通的 app） | AK/SK | 必带 |
| 上下文包 | [`POST /v1/context:query`](#post-v1contextquery) | 通用入口：按问题和组合规则，跨记忆类型组装上下文 | 令牌或 AK/SK（`memories:read`） | 必带 |
| 人生叙事 | [`POST /v1/memories/life_timeline:list`](#post-v1memorieslife_timelinelist) | 按时间范围和层级列出 | 令牌或 AK/SK（`memories:read`） | 必带 |
| | [`POST /v1/memories/life_timeline:get`](#post-v1memorieslife_timelineget) | 按 ID 或周期取（逐级下钻） | 令牌或 AK/SK（`memories:read`） | 必带 |
| | [`POST /v1/memories/life_timeline:status`](#post-v1memorieslife_timelinestatus) | 生产状态：写好了没有、还会不会更新 | 令牌或 AK/SK（`memories:read`） | 必带 |
| | [`POST /v1/memories/life_timeline/events:list`](#post-v1memorieslife_timelineeventslist) | 列出人生事件 | 令牌或 AK/SK（`memories:read`） | 必带 |
| | [`POST /v1/memories/life_timeline/events:get`](#post-v1memorieslife_timelineeventsget) | 取人生事件：记录时间线、关系、叙事 | 令牌或 AK/SK（`memories:read`） | 必带 |
| 社交图谱记忆 | [`POST /v1/memories/social_graph:list`](#post-v1memoriessocial_graphlist) | 按亲疏与活跃度列出角色社交记忆 | 令牌或 AK/SK（`memories:read`） | 必带 |
| | [`POST /v1/memories/social_graph:get`](#post-v1memoriessocial_graphget) | 按人物代号或记忆 ID 批量取角色社交记忆 | 令牌或 AK/SK（`memories:read`） | 必带 |
| | [`POST /v1/memories/social_graph:graph`](#post-v1memoriessocial_graphgraph) | 取以用户为中心的完整属性图（节点与关系边） | 令牌或 AK/SK（`memories:read`） | 必带 |
| 人物 | [`POST /v1/person`](#post-v1person) | 注册人物（名字、描述、照片、声音） | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`GET /v1/person/list`](#get-v1personlist) | 人物列表 | 令牌或 AK/SK（`persons:read`） | 必带 |
| | [`GET /v1/person/graph`](#get-v1persongraph) | 人物图谱 | 令牌或 AK/SK（`persons:read`） | 必带 |
| | [`GET /v1/person/{person_id}`](#get-v1personperson_id) | 读一个人物 | 令牌或 AK/SK（`persons:read`） | 必带 |
| | [`GET /v1/person/{person_id}/snapshots`](#get-v1personperson_idsnapshots) | 人生快照的版本列表 | 令牌或 AK/SK（`persons:read`） | 必带 |
| | [`POST /v1/person/samples:list`](#post-v1personsampleslist) | 批量取样本（转写前取本人和周围人的声纹） | 令牌或 AK/SK（`persons:read`） | 必带 |
| | [`POST /v1/person/snapshots:list`](#post-v1personsnapshotslist) | 批量取人生快照（含历史） | 令牌或 AK/SK（`persons:read`） | 必带 |
| | [`PATCH /v1/person/{person_id}`](#patch-v1personperson_id) | 修改、确认人物 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`DELETE /v1/person/{person_id}`](#delete-v1personperson_id) | 删除人物 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`GET /v1/person/{person_id}/samples`](#get-v1personperson_idsamples) | 样本列表，带下载地址（如取本人的声音样本） | 令牌或 AK/SK（`persons:read`） | 必带 |
| | [`POST /v1/person/{person_id}/samples`](#post-v1personperson_idsamples) | 补充样本 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`DELETE /v1/person/{person_id}/samples/{sample_id}`](#delete-v1personperson_idsamplessample_id) | 删除样本 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`POST /v1/person/{person_id}:merge`](#post-v1personperson_idmerge) | 合并人物 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`POST /v1/person/relations`](#post-v1personrelations) | 新增关系 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`PATCH /v1/person/relations/{relation_id}`](#patch-v1personrelationsrelation_id) | 修改关系 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`DELETE /v1/person/relations/{relation_id}`](#delete-v1personrelationsrelation_id) | 删除关系 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`POST /v1/person/attributions:assign`](#post-v1personattributionsassign) | 订正归属 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`POST /v1/person:identify`](#post-v1personidentify) | 身份比对（异步）：代表片段换人物代号，返回比对单 | 令牌或 AK/SK（`persons:write`） | 必带 |
| | [`GET /v1/person/identifications/{identification_id}`](#get-v1personidentificationsidentification_id) | 取比对结果 | 令牌或 AK/SK（`persons:read`） | 必带 |
| | [`POST /v1/person:resolve`](#post-v1personresolve) | 代号换名字（合并过的给保留的人）| 令牌或 AK/SK（`persons:read`） | 必带 |
| 授权 | [`POST /v1/tickets:approve`](#post-v1ticketsapprove) | 批准票据 | 令牌或 AK/SK（`tickets:approve`） | 必带 |
| | [`GET /v1/tickets/{ticket_id}/items`](#get-v1ticketsticket_iditems) | 被挡住的数据 ID 翻页 | 令牌或 AK/SK（`tickets:approve`） | 必带 |
| | [`POST /v1/tickets/{ticket_id}:read`](#post-v1ticketsticket_idread) | 取回已批准的数据 | 令牌或 AK/SK（同原读取接口） | 必带 |
| | [`GET /v1/catalog`](#get-v1catalog) | 用户名下有哪些类别的数据 | 令牌或 AK/SK（`permissions:manage`、`items:read`、`segments:read`、`memories:read` 之一） | 必带 |
| | [`GET /v1/permissions`](#get-v1permissions) | 列出权限设置 | 令牌或 AK/SK（`permissions:manage`） | 必带 |
| | [`PUT /v1/permissions`](#put-v1permissions) | 新增或修改权限设置 | 令牌或 AK/SK（`permissions:manage`） | 必带 |
| | [`DELETE /v1/permissions/{permission_id}`](#delete-v1permissionspermission_id) | 删除设置，恢复默认 | 令牌或 AK/SK（`permissions:manage`） | 必带 |
| 配置 | [`GET /v1/apps`](#get-v1apps) | 账号域内的 app | 令牌或 AK/SK（任意 scope） | 不带 |
| | [`GET /v1/apps/me/profile`](#get-v1appsmeprofile) | 读 App Profile | AK/SK | 不带 |
| | [`PUT /v1/apps/me/profile`](#put-v1appsmeprofile) | 覆盖 App Profile | AK/SK | 不带 |
| | [`GET /v1/types`](#get-v1types) | 类型清单 | 免认证（带凭证亦不强制校验） | 不带 |
| | [`GET /v1/origins`](#get-v1origins) | 标准 origin 清单 | 免认证（带凭证亦不强制校验） | 不带 |
| | [`GET /v1/memories/types`](#get-v1memoriestypes) | 当前启用的记忆类型及其消费范围 | 免认证（带凭证亦不强制校验） | 不带 |
| | [`PUT /v1/types/{kind}/{subtype}`](#put-v1typeskindsubtype) | 注册自定义类型 | AK/SK | 不带 |
| 观测 | [`GET /v1/changes`](#get-v1changes) | 拉取变更 | 令牌或 AK/SK（`items:read`、`memories:read`、`permissions:manage`、`persons:read` 之一） | 可选，见接口 |
| | [`GET /v1/audit`](#get-v1audit) | 查询审计 | AK/SK | 必带 |
| 管理 | [`/admin/v1/*`](#13-管理接口) | 平台使用：注册和管理 app、密钥、标准类型、标准 origin，用户注销 | 平台管理凭证 | — |
| 工作台 | [`/v1/workbench/*`](#14-记忆工作台只读浏览与排查) | 只读浏览与排查：各记忆类型、社交图谱、人生事件、人物画像、观察段 | 第一方 AK/SK 或平台管理凭证 | 查询参数 `user_id` |

---

## 0. 全流程

### 0.1 总览

```mermaid
flowchart LR
  A["① 接入<br/>平台注册 app<br/>配置 Profile、注册类型"] --> B["② 写入<br/>上传文件<br/>批量写入 Item"]
  B --> C["③ 异步处理<br/>判定密级 → 分段清洗成观察 → 构建记忆"]
  C --> D["④ 观测<br/>拉取变更"]
  C --> E["⑤ 读取上下文包<br/>按组合规则组装记忆"]
  E -->|有数据需要确认| F["⑥ 授权<br/>弹窗 → 批准票据 → 取回"]
  E --> G["⑦ 溯源<br/>记忆 → Segment → 原文、文件"]
  H["⑧ 管理<br/>设置页、写入方共享、改密级、审计"] -.-> E
  P["⑨ 社交图谱<br/>人物表、订正"] -.-> C
```

| 阶段 | 谁做 | 用到的接口 | 详见 |
|---|---|---|---|
| ① 接入 | 平台、业务方后端，一次性 | `POST /admin/v1/apps`、`PUT /v1/apps/me/profile`（含上下文包的组合规则）、`GET /v1/types`、`GET /v1/origins`、`PUT /v1/types/...` | [0.2](#02-接入) |
| ② 写入 | 业务方后端或客户端，持续 | `POST /v1/tokens`、`POST /v1/blobs`、`:complete`、`POST /v1/items:batch` | [0.3](#03-写入)、[0.8](#08-录音到人生叙事) |
| ③ 异步处理 | 服务 | 无，服务自动进行 | [概念 §6.9](concepts.md#69-什么时候生成) |
| ④ 观测 | 业务方后端 | `GET /v1/changes` | [0.4](#04-观测异步处理) |
| ⑤⑥ 读取与授权 | 读取方 app | `POST /v1/context:query`、`tickets:approve`、`tickets/{ticket_id}:read` | [0.5](#05-读取与用到时确认) |
| ⑦ 溯源 | 读取方 app | `POST /v1/items:get`、`GET /v1/items/{item_id}`、`GET /v1/blobs/{blob_id}` | [0.5](#05-读取与用到时确认) |
| ⑨ 社交图谱 | 产品、用户 | `/v1/person/*` | [0.9](#09-社交图谱与订正) |
| ⑧ 管理 | 第一方 app、写入方 | `GET /v1/apps`、`GET /v1/catalog`、`/v1/permissions`、`:set-visibility`、删除接口、`GET /v1/audit` | [0.6](#06-其他授权入口)、[0.7](#07-删除与注销) |

### 0.2 接入

```mermaid
sequenceDiagram
  participant P as 平台
  participant B as 业务方后端
  participant S as Kristal
  P->>S: PUT /admin/v1/types/...、PUT /admin/v1/origins/...（维护标准类型和标准 origin）
  P->>S: POST /admin/v1/apps（app_id、read_scopes、trust）
  S-->>P: app + AK/SK（SK 只显示一次）
  P-->>B: 线下交付 AK/SK
  B->>S: PUT /v1/apps/me/profile（业务背景、按类型的说明和默认密级、上下文包的组合规则）
  B->>S: PUT /v1/types/custom/x.a2k.reading_note（可选：注册自定义类型）
  B->>S: GET /v1/types、GET /v1/origins（查看能用哪些 subtype 和 origin）
```

### 0.3 写入

后端直接写：用 AK/SK 签名，带 `X-User-Id`。客户端直连：先由后端换令牌下发。有文件时先上传文件，再在 Item 里引用 `blob_id`。

```mermaid
sequenceDiagram
  participant C as 客户端
  participant B as 业务方后端
  participant S as Kristal
  participant O as 对象存储
  C->>B: 登录后请求令牌
  B->>S: POST /v1/tokens（AK/SK + X-User-Id）
  S-->>B: token
  B-->>C: token
  C->>S: POST /v1/blobs（sha256、size、mime_type）
  alt status = pending
    S-->>C: blob_id + 上传地址
    C->>O: PUT 文件
    C->>S: POST /v1/blobs/{blob_id}:complete
    S-->>C: status = ready
  else status = ready（本 app 已传过相同文件）
    S-->>C: blob_id，直接引用
  end
  C->>S: POST /v1/items:batch（Item 里引用 blob_id）
  S-->>C: 逐条结果 accepted / updated / duplicate / rejected
  Note over S: 异步：判定密级 → 分段清洗成观察 → 构建记忆
```

### 0.4 观测异步处理

```mermaid
sequenceDiagram
  participant B as 业务方后端
  participant S as Kristal
  B->>S: GET /v1/changes（首次不带 cursor，从最新位置开始）
  S-->>B: changes = []，next_cursor = c_1
  loop 定期拉取
    B->>S: GET /v1/changes?cursor=c_1
    S-->>B: item.created → processing.completed（segmenting）→ memory.updated（life_timeline），next_cursor = c_2
    B->>B: 保存 next_cursor，按 seq 去重
  end
  Note over B,S: 游标过期返回 410 cursor_expired：按需对账后不带 cursor 重新开始（见 GET /v1/changes 的错误说明）
```

### 0.5 读取与用到时确认

读取方按自己的组合规则读上下文包，需要时按记忆的来源溯源。读到需要确认的数据时，服务把能读的直接返回，需要确认的按组放进 `withheld`，每组一张票据。读原文时流程相同。

```mermaid
sequenceDiagram
  participant U as 用户
  participant R as 读取方 app
  participant S as Kristal
  R->>S: POST /v1/context:query（recipe、time_range、access.session_id）
  S-->>R: 能读的记忆 + complete = false + withheld[{ticket: tk_1, owner_app_name: 手表, count: 120}]
  alt 读取方是第一方，或数据是自己写入的
    R->>U: 弹窗：“手表的 120 条心率，允许吗？”
    U-->>R: 范围（整类 / 其中几条）+ 级别（仅一次 / 本会话 / 本 app / 账号域）
    R->>S: POST /v1/tickets:approve
    S-->>R: approved（非“仅一次”时生成 permission_id）
    R->>S: POST /v1/tickets/tk_1:read
    S-->>R: 刚才被挡住的记忆
  else 第三方读别的 app 的数据
    R->>U: 引导用户去写入方 app 授权（见 0.6 写入方共享）
  else 用户拒绝
    R->>R: 什么都不调用，票据 10 分钟后自动作废；要长期禁止，用 PUT /v1/permissions 设为 deny
  end
  R->>S: POST /v1/items:get、GET /v1/blobs/{blob_id}（按记忆 sources 里的原文溯源，需要时）
```

### 0.6 其他授权入口

```mermaid
sequenceDiagram
  participant U as 用户
  participant F as 第一方 app
  participant W as 写入方 app
  participant S as Kristal
  Note over U,S: 首次使用时授权（第一方 app）
  F->>S: GET /v1/catalog（这个用户有哪些类别的数据）
  F->>U: 授权页：“需要读取心率、睡眠”
  U-->>F: 勾选心率
  F->>S: PUT /v1/permissions（watch 的 health.heart_rate → macos-assistant，app）
  Note over U,S: 设置页（一般在第一方 app 里）
  F->>S: GET /v1/apps、GET /v1/catalog、GET /v1/permissions（app × 类别 × 当前设置）
  F->>S: GET /v1/audit（“谁看过我的数据”）
  U-->>F: 把心率改成“每次询问”
  F->>S: PUT /v1/permissions（level = once）
  U-->>F: 撤销某条授权
  F->>S: DELETE /v1/permissions/{permission_id}
  Note over U,S: 写入方共享（任何 app 授权自己的数据）
  U-->>W: 打开“允许 B 读取心率”
  W->>S: PUT /v1/permissions（watch 的 health.heart_rate → partner-b，app）
  W->>S: POST /v1/items/{item_id}:set-visibility（visibility = domain，共享给整个账号域）
```

### 0.7 删除与注销

```mermaid
sequenceDiagram
  participant B as 业务方后端
  participant P as 平台
  participant S as Kristal
  B->>S: DELETE /v1/items/{item_id}（删一条还没进入观察层的原文）
  S-->>B: code 0；已进入观察层的返回 409
  B->>S: POST /v1/data:delete（按条件删本 app 还没进入观察层的数据）
  S-->>B: 202 deletion_id
  loop 直到 done / failed
    B->>S: GET /v1/data/deletions/{deletion_id}
  end
  Note over B,S: 用户注销（平台开通了注销的账号服务）
  B->>S: POST /v1/users:delete（X-User-Id = 要注销的用户）
  S-->>B: 202 deletion_id
  B->>S: GET /v1/data/deletions/{deletion_id}（不带 X-User-Id）
  Note over P,S: 用户注销（平台兜底）
  P->>S: POST /admin/v1/users:delete（删账号域内全部数据）
  S-->>P: 202 deletion_id
  P->>S: GET /admin/v1/deletions/{deletion_id}
```

谁能注销用户见[概念 · 身份](concepts.md#3-身份)。

### 0.8 录音到人生叙事

当前观察层已全量支持第一期 **8 种公开标准类型**（`conversation/{transcript.ambient, agent.session}`、`document/{note, doc}`、`media/{image, audio, video, file}`，[规则](concepts.md#62-观察层item--segment--observation)）。
其中音频（`media/audio`）既支持调用方自带 `transcript`（合法时直接采信并跳过服务端 ASR），也支持直接上传裸音频由服务端 `[asr]` 说话人分离模型自动转写并标出 `spk1`、`spk2` 代号；人物身份仍严格遵循“服务不自己建人”原则（`role: user` 为本人，带 `person_id` 为已知人物，未关联人物的分离代号保留 `spk1` / `spk2`，外部无分离标签的转写标 `unknown`）。
下面是调用方拿用户本人的声音样本比对出本人说话轮次后写入的流程：

```mermaid
sequenceDiagram
  participant A as 业务方（如录音 app）
  participant O as 对象存储（共用的桶）
  participant S as Kristal
  participant R as 读取方 app
  Note over A,S: 一次性：登记用户本人的声音样本
  A->>O: 上传本人录的参考音频
  A->>S: POST /v1/blobs:register（对象 key）
  S-->>A: blob_id
  A->>S: POST /v1/person/me/samples（modality: voice，ref.blob_id）
  S-->>A: sample_id
  Note over A,S: 每次录音
  A->>S: GET /v1/person/me/samples?modality=voice
  S-->>A: 样本和带签名的下载地址（没有样本时是空数组）
  Note over A: ASR 拿参考音频比对 → 每句话是不是本人说的
  A->>S: POST /v1/items:batch（conversation/transcript.*，同一 thread_id；本人 role: user，其余 role: participant）
  S-->>A: accepted
  Note over S: 异步：判定密级 → 归入 Observation → 切段、清洗、理解 → 叙事增量更新
  S-->>A: 变更 processing.completed（segmenting）
  S-->>R: 变更 memory.created / memory.updated（life_timeline）
  R->>S: POST /v1/memories/life_timeline:status（periods = 这一天，需要时）
  S-->>R: ready / pending（还在等素材或正在重写）
  R->>S: POST /v1/memories/life_timeline:get（periods = 这一天，或变更里的 memory_id）
  S-->>R: 这一天的日叙事，来源列到 Segment 和录音原文
  R->>S: POST /v1/context:query（agent 回答前带上下文，recipe = default）
  Note over A,S: 用户在产品里改了人物名字 → 下次读取所有内容自动显示新名字，不用重新生成
```

调用方能确认更多说话人的身份时（如经[身份比对](#post-v1personidentify)），在转写里带上 `person_id` 即可，见 0.9。

### 0.9 社交图谱与订正

> 服务不自己建人、不自己判断说话人是谁（[规则](concepts.md#83-人物从哪来)）：人物由调用方注册、身份比对或用户订正时建，说话人身份由调用方在写入时给出。

```mermaid
sequenceDiagram
  participant U as 用户
  participant A as 产品（如录音 app）
  participant S as Kristal
  Note over S: 用户第一次出现时，服务已自动建好本人 p_1（只有代号）
  U->>A: 引导页：录一段自己的声音；再注册张三：名字 + 照片
  A->>S: PATCH /v1/person/me、POST /v1/person/me/samples、POST /v1/person
  S-->>A: p_1（我）补全，新建 p_3（张三），样本质量检测结果
  U->>A: 录了一场会
  Note over A: 业务方 ASR + 说话人分离 → spk1、spk2、spk3
  A->>S: POST /v1/person:identify（每个说话人的代表音段）
  S-->>A: spk1 = p_3（张三），spk2 = p_1（我），spk3 认不出 → 新建 p_4（create_unknown 为 false 时不建）
  A->>S: POST /v1/items:batch（transcript 带 person_id；不带的说话人按“其他人”处理）
  U->>A: 在人物列表里看到“未知的人 p_4”，听了一段：“这是李四”
  A->>S: POST /v1/person/attributions:assign（item_id、time_ms、new_person: 李四）
  S-->>A: 23 处归属一起改；这段成为李四的声纹样本
  S-->>A: 变更 attribution.updated、person.updated
  Note over A,S: 之后再读这场会的转写和相关记忆，说话人都是“李四”
```

---

## 1. 通用约定

### 1.1 认证

两种方式可以同时使用（[场景说明](concepts.md#3-身份)）。

**AK/SK 签名**：后端调用，SK 不能放在客户端。

| 请求头 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `X-App-Key` | `string` | 是 | AK |
| `X-Timestamp` | `integer` | 是 | Unix 秒；与服务器相差超过 5 分钟 `【初值】` 拒绝 |
| `X-Nonce` | `string` | 是 | 随机串，时间窗内不可重复 |
| `X-Signature` | `string` | 是 | 签名，算法见下 |
| `X-User-Id` | `string` | 条件 | 这次操作的是哪个用户的数据，按[接口一览](#接口一览)的“用户”一列 |

```
canonical = METHOD + "\n" + PATH + "\n" + QUERY + "\n" + USER_ID + "\n" + TIMESTAMP + "\n" + NONCE + "\n" + hex(sha256(BODY))
signature = hex(hmac_sha256(SK, canonical))
```

- `PATH`：请求行里实际发送的路径（已编码的形式），**包含根路径**（配置了的话），不含查询串，如 `/v1/types/custom/x.a2k.reading_note`、`/v1/items:batch`。
- `QUERY`：参数名和值都按 RFC 3986 编码（空格编码为 `%20`，逗号编码为 `%2C`），按参数名升序、同名参数按值升序，`name=value` 用 `&` 连接；没有参数时为空字符串。
- `USER_ID`：`X-User-Id` 的值，不带时为空字符串。它参与签名，防止被篡改成别的用户。
- `BODY`：原始请求体字节；为空时取空字符串的哈希。
- 各语言 SDK 内置签名实现，附带测试向量。

**短期令牌**：客户端直连。请求头 `Authorization: Bearer <token>`，令牌里已绑定 app 和用户，不用再带 `X-User-Id`。获取方式见 [`POST /v1/tokens`](#post-v1tokens)。

**令牌 scope**：

| scope | 能调用 |
|---|---|
| `items:write` | 写入、修改密级、重新处理、删除一条；`items:lookup` |
| `memories:read` | 读上下文包、各记忆类型的专属接口（如[人生叙事](#9-人生叙事)）；`catalog`；拉取 `memory.*` 变更 |
| `segments:read` | 按条件或 ID 读取成段信息（`/v1/segments:list`、`/v1/segments:get`）；`catalog` |
| `items:read` | 原文按 ID 溯源读取、按条件列表查询（`/v1/items:list`）、`items:lookup`、`catalog`；拉取 `item.*`、`processing.*` 变更 |
| `blobs:write` | 申请上传、通知完成 |
| `blobs:read` | 读文件 |
| `tickets:approve` | 批准票据，票据翻页 |
| `permissions:manage` | 数据目录；列出、修改、删除权限设置；拉取 `permission.*` 变更 |
| `persons:read` | 人物列表、图谱、读人物、代号换名字、取身份比对的结果；拉取 `person.*`、`relation.*`、`attribution.updated` 变更 |
| `persons:write` | 注册、修改、删除、合并人物，样本，关系，订正归属，提交身份比对 |

### 1.2 基本约定
- **根路径**（`KRISTAL_BASE_PATH`，默认为空）：服务的全部路径都在它之下，包括 `/v1/*`、`/admin/v1/*`，网关可以按这个前缀把请求转给本服务。本文省略前缀，写作 `/v1/...`。
- HTTPS，`Content-Type: application/json`，UTF-8；时间用 ISO 8601，分两种（[类型约定](data-model.md#类型约定)、[规则](concepts.md#时间和时区)）：
  - **发生时间**（写入的 `occurred_at`、消息的 `at` 等，类型 `local_time`）：必须写成带数字偏移的 `2026-11-17T20:00:00+08:00`，偏移是用户当时所在地的时区；`Z`、不带偏移的整条拒收（`schema_invalid`）。`occurred_at` 所有 kind 必填。
  - **时刻**（查询范围、审计的 `from` / `to` 等，类型 `time`）：必须带时区，`Z` 或 `±HH:MM` 都可以；不带时区返回 400 `invalid_request`。
  - 服务返回的时间一律是 UTC（`+00:00`）。
- 路径里的 `{item_id}` 等是对应对象的 ID。ID 前缀：`itm_` Item、`blob_` Blob、`obs_` Observation、`seg_` Segment、`mem_` Memory、`p_` 人物、`smp_` 人物样本、`rel_` 人物关系、`idn_` 身份比对单、`tk_` 票据、`perm_` 权限设置、`aud_` 审计、`del_` 删除任务。
- **链路 ID `trace_id`**：可传请求头 `trace_id`（`string`，1–128 个字母、数字或 `_` `-` `.` `:`），服务沿用它；不传或写法不对时服务生成一个（32 位小写十六进制）。响应头 `trace_id` 和响应体的 `trace_id` 都是这次用的 ID。这次请求引发的后台处理（观察、记忆生成、人物任务）沿用同一个 ID，在公司日志中心和大模型调用日志里按它能查到整条链路，排查问题时提供它。
- 下文的“参数”指 URL 查询参数，“请求”指 JSON 请求体。
- 请求体里**不认识的字段会被拒绝**（整个请求 400 `invalid_request`；批量写入里单条为 `schema_invalid`），避免字段名拼错却静默不生效。`payload`、`metadata`、`context_info` 等本来就由调用方定结构的字段除外。
- 样例里的 ID、时间都是示意。

### 1.3 版本
`schema_version` 是信封版本，`kind_version` 是某个 kind 的 payload 版本。调用方写当前版本即可，服务按版本解析。

| 变化 | 版本 | 影响 |
|---|---|---|
| 新增可选字段 | `1.0` → `1.1` | 老客户端不受影响 |
| 删字段、改含义 | `1.x` → `2.0` | 服务在过渡期内同时支持新旧版本 |

三种版本各管一层：

| 版本 | 管什么 | 谁来升 |
|---|---|---|
| `schema_version` | Item 信封（公共字段） | 平台 |
| `kind_version` | 某个 kind 的 payload 公共结构（如 `conversation` 的 `messages`） | 平台 |
| `type_version` | 某个 subtype 注册的结构（[TypeDefinition](data-model.md#typedefinition) 的 `version`） | 标准类型由平台，自定义类型由注册它的 app |

### 1.4 读取上下文 access
读接口都可以带，告诉服务“当前在哪段会话、为什么读”。POST 接口放在请求体的 `access` 字段，GET 接口放在同名查询参数。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `session_id` | `string` | 否 | 读取方当前会话的 `external_id`。不传时，密级为 `session` 的消息和绑定在会话上的权限设置都用不了，对应数据进入 `withheld`（[会话规则](concepts.md#54-会话)） |
| `purpose` | `string` | 否 | 本次读取的用途，写入审计。不作为放行依据 |

```json
{ "access": { "session_id": "claude-code-f9431ed6", "purpose": "查看记忆的出处" } }
```

### 1.5 读取响应
读原文和上下文包的接口都是**部分返回**：能读的直接给，需要用户确认的按组放进 `withheld`（[规则](concepts.md#57-需要确认的数据怎么返回withheld)，判定步骤见[读取判定](concepts.md#56-读取判定)）。这些接口的响应都包含：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| 数据字段 | 视接口而定 | 是 | 能读的数据，如 `item`、`memories` |
| `complete` | `boolean` | 是 | `false` 表示有数据需要确认，结果不完整。做统计、聚合前必须检查 |
| `withheld` | [Withheld](data-model.md#withheld)`[]` | 是 | 需要确认的数据，按组给出；没有时为空数组 |

**列表接口分页时**：`withheld` 和 `complete` 只在第一页（不带 `cursor` 的那次）返回，统计的是这次读取全部匹配项，票据覆盖后续所有页；后续页的 `withheld` 为空数组，`complete` 沿用第一页的值。例外：[人生叙事列表](#post-v1memorieslife_timelinelist)按页统计，每页只报这一页时间段内被挡住的记忆。

```json
{
  "item": null,
  "complete": false,
  "withheld": [{
    "kind": "event", "subtype": "health.heart_rate",
    "owner_app_id": "watch", "owner_app_name": "手表",
    "count": 1, "by_visibility": { "app": 1 },
    "time_range": ["2026-11-05T16:00:00+08:00", "2026-11-05T16:00:00+08:00"],
    "items": [{ "item_id": "itm_101", "occurred_at": "2026-11-05T16:00:00+08:00" }],
    "ticket": "tk_1"
  }]
}
```

### 1.6 分页
列表接口通用：

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `limit` | `integer` | 否 | 每页条数，默认 50，最大 200 `【初值】` |
| `cursor` | `string` | 否 | 上一页返回的 `next_cursor`；不传从第一页开始 |

| 响应字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `next_cursor` | `string` | 是 | 下一页游标；没有下一页时为 `null` |

`GET /v1/changes` 的游标含义不同，见该接口。

### 1.7 响应结构和错误

**所有响应都包一层 `{code, msg, data}`**，HTTP 状态码同时保留语义（成功 200 / 202，错误 4xx / 5xx），网关、监控、重试可以只看状态码，业务代码看 `code`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `code` | `integer` | 是 | `0` 成功；非 0 是错误码，见下表 |
| `msg` | `string` | 是 | 成功时为 `"ok"`；错误时是给人看的说明，不要用它做判断 |
| `data` | `json` | 是 | 成功时是接口的返回内容，**下文每个接口“响应”一节写的都是 `data` 里的字段**，样例也只写 `data`；没有返回内容的接口为 `null`；错误时见下 |
| `trace_id` | `string` | 是 | 链路 ID，同响应头 `trace_id`（[§1.2](#12-基本约定)），排查问题时提供 |

```json
{ "code": 0, "msg": "ok", "data": { "item_id": "itm_1", "visibility": "domain", "visibility_source": "declared" }, "trace_id": "4f1c2a9d8e7b46a0b3c5d6e7f8091a2b" }
```

错误时 `data` 是：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `error` | `string` | 是 | 错误标识，和 `code` 一一对应，如 `schema_invalid`，便于日志和排查 |
| `details` | `object` | 否 | 附加信息，如 `schema_invalid` 时的 `path` |

```json
{ "code": 42201, "msg": "occurred_at 必填", "data": { "error": "schema_invalid", "details": { "path": "$.occurred_at" } }, "trace_id": "9a0b1c2d3e4f405162738495a6b7c8d9" }
```

**批量接口里单条的错误**（`items:batch` 的 WriteResult、`tickets:approve` 的 ApproveResult）用同一套码，放在那一条的 `error` 字段里：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `code` | `integer` | 是 | 错误码 |
| `msg` | `string` | 是 | 说明 |
| `error` | `string` | 是 | 错误标识 |
| `details` | `object` | 否 | 附加信息 |

```json
{ "external_id": "bad-1", "status": "rejected", "error": { "code": 42201, "msg": "occurred_at 必填", "error": "schema_invalid", "details": { "path": "$.occurred_at" } } }
```

**错误码**：前三位是 HTTP 状态码，后两位是序号。

| `code` | HTTP | `error` | 含义 |
|---|---|---|---|
| `0` | 200 / 202 | — | 成功 |
| `40001` | 400 | `invalid_request` | 请求格式错误、缺必填字段、有不认识的字段 |
| `40101` | 401 | `invalid_signature` | 签名校验失败、AK 不存在、缺少认证信息 |
| `40102` | 401 | `invalid_token` | 令牌无效 |
| `40103` | 401 | `token_expired` | 令牌已过期 |
| `40104` | 401 | `timestamp_out_of_range` | `X-Timestamp` 与服务器时间相差过大 |
| `40105` | 401 | `nonce_reused` | `X-Nonce` 在时间窗内重复 |
| `40301` | 403 | `forbidden` | 无权执行此操作，如令牌缺 scope、第三方 app 授权别的 app 的数据 |
| `40401` | 404 | `not_found` | 不存在，或读取方无权知道它存在 |
| `40901` | 409 | `conflict` | 状态冲突，如文件哈希不一致、同一条数据正在被并发修改 |
| `41001` | 410 | `ticket_expired` | 票据已过期或已用完 |
| `41002` | 410 | `cursor_expired` | 变更流的游标已过期 |
| `41301` | 413 | `payload_too_large` | 超过大小或数量限制 |
| `42201` | 422 | `schema_invalid` | 不符合协议，`details.path` 指明位置 |
| `42202` | 422 | `out_of_read_scopes` | 被授权的 app 没有读取这类数据的资格 |
| `42203` | 422 | `segmenting_not_supported` | 查询的 `kind/subtype` 未配置观察层清洗切段规则（仅保存在 Item 层），`details` 返回 `unsupported` 与 `supported_scopes` |
| `42901` | 429 | `rate_limited` | 限流（如同一用户写入太多，[concepts §6.9](concepts.md#69-什么时候生成)），按 `Retry-After` 响应头（秒）重试 |
| `50001` | 500 | `internal` | 服务内部错误 |
| `50101` | 501 | `not_implemented` | 这个部署没有启用这项能力（如没有配置多模态模型时的[身份比对](#post-v1personidentify)） |
| `50301` | 503 | `audit_unavailable` | 审计写入失败，读取被拒绝 |

下文每个接口只列它特有的错误，写的是错误标识（如 `forbidden`）；认证、限流等通用错误不重复。

### 1.8 限制 `【初值】`

| 项 | 限制 |
|---|---|
| 单次批量写入 | 100 条，20 MiB（内联 Base64 媒体块在校验大小前自动剥离存入 Blob；剥离后的单条 Item 正文上限 2 MiB） |
| 单次批量申请上传（`blobs:batch`） / 单条 `media` 的 `files` 列表 | 20 个 |
| 单个媒体文件体积上限（`media/*`） | 图片 `20 MiB` · 可解析文件（`media/file`）`100 MiB` · 音频/视频 `200 MiB` |
| 同一用户每分钟写入（所有 app 合计） | 超过 200 条：照常保存、后续处理延后；超过 5000 条：返回 `rate_limited`（[concepts §6.9](concepts.md#69-什么时候生成)） |
| 单条 Item | 2 MiB（大内容走 Blob） |
| 单条 `context` | 8 KiB |
| 单条 event 的 `attributes` | 4 KiB |
| App Profile | 64 KiB |
| 令牌有效期 | 默认 1 小时，最长 24 小时 |
| 票据有效期 | 10 分钟 |
| `withheld.items` 每组 | 200 条，其余翻页 |
| 上下文包 | 每种记忆类型最多 100 条；记忆的 `sources` 最多列 20 段 |
| 单条权限设置的 `item_ids` | 1000 条 |
| 变更保留时间 | 7 天 |
| 审计保留时间 | 180 天 |

---

## 2. 令牌

### `POST /v1/tokens`
后端用 AK/SK 换一个绑定 app 和用户的短期令牌，下发给客户端，客户端用它直连。用户由 `X-User-Id` 指定。令牌不绑定会话：同一张令牌可以用在这个用户的任何会话里。

**认证**：AK/SK，带 `X-User-Id`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ttl_seconds` | `integer` | 否 | 有效期，秒。默认 3600，最长 86400 |
| `scopes` | `string[]` | 否 | 这张令牌能调用哪些接口，取值见[令牌 scope](#11-认证)。默认 `["items:write", "blobs:write"]`，即只能写 |

```json
{ "ttl_seconds": 3600, "scopes": ["items:write", "blobs:write"] }
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `token` | `string` | 是 | 令牌，放在 `Authorization: Bearer <token>` |
| `expires_at` | `time` | 是 | 过期时间。过期后调用返回 401 `token_expired`，向后端重新申请 |
| `scopes` | `string[]` | 是 | 实际授予的 scope |

```json
{ "token": "tok_8f2c…", "expires_at": "2026-11-05T17:00:00+08:00", "scopes": ["items:write", "blobs:write"] }
```

**错误**：`scopes` 里有不存在的取值返回 400；`ttl_seconds` 超过上限返回 400。

---

## 3. 文件

文件（截图、录音、附件）不放在 Item 里，先变成 Blob，Item 里用 `{ "ref": { "blob_id": … } }` 引用。两种方式：

| 方式 | 接口 | 文件存在哪 |
|---|---|---|
| 上传 | 申请上传 → 调用方直接 `PUT` 到对象存储 → 通知完成，流程见 [0.3](#03-写入) | 服务的对象存储，由服务管理 |
| 登记 | [`POST /v1/blobs:register`](#post-v1blobsregister)：告诉服务文件在对象存储上的对象 key | 调用方自己的对象，服务只读、不拷贝、不删除，生命周期由调用方决定 |

### `POST /v1/blobs`
申请上传一个文件，拿到 `blob_id` 和临时上传地址。

**认证**：令牌或 AK/SK（`blobs:write`），带用户。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `sha256` | `string` | 是 | 文件内容的 SHA-256，十六进制小写 |
| `size` | `integer` | 是 | 字节数 |
| `mime_type` | `string` | 是 | 如 `image/png`、`audio/mp4` |
| `name` | `string` | 否 | 文件名 |

```json
{ "sha256": "9f86d081884c7d65…", "size": 482133, "mime_type": "image/png", "name": "screenshot.png" }
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `blob_id` | `string` | 是 | 文件 ID，写入 Item 时引用 |
| `status` | `enum` | 是 | `pending` 需要上传 / `ready` 本 app 已为这个用户传过相同文件，可以直接引用，不用再传 |
| `upload` | `UploadTarget` | 条件 | `status` 为 `pending` 时有 |

**UploadTarget**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `method` | `string` | 是 | 固定为 `PUT` |
| `url` | `string` | 是 | 临时上传地址，直接把文件内容 PUT 到这里 |
| `headers` | `map<string, string>` | 是 | 上传时必须带的请求头 |
| `expires_at` | `time` | 是 | 上传地址的过期时间，过期后重新申请 |

```json
{
  "blob_id": "blob_shot_1",
  "status": "pending",
  "upload": {
    "method": "PUT",
    "url": "https://oss.example.com/…?signature=…",
    "headers": { "Content-Type": "image/png" },
    "expires_at": "2026-11-05T16:15:00+08:00"
  }
}
```

**规则**：去重范围是 `(账号域, user_id, app)`，不跨 app，否则别的 app 能用哈希探测某个文件是否存在。文件已经在调用方的对象存储 上时，用 [`:register`](#post-v1blobsregister) 登记，不用再传。

**错误**：`size` 超过上限返回 413。

### `POST /v1/blobs:batch`
一次为多个文件批量申请上传（最多 20 个 `【初值】`），用于多图、多附件列表上传前一次性拿到各文件的 `blob_id` 与临时上传地址。去重与校验规则同 [`POST /v1/blobs`](#post-v1blobs)。

**认证**：令牌或 AK/SK（`blobs:write`），带用户。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `blobs` | `BlobCreateRequest[]` | 是 | 要申请上传的文件列表，`1`–`20` 个，每项字段同 [`POST /v1/blobs`](#post-v1blobs) |

```json
{
  "blobs": [
    { "sha256": "535c551e423c1274d316ca2b8ce1d9fa8a46111c8679b3abc3e5e422e726e1c5", "size": 482133, "mime_type": "image/png", "name": "slide-1.png" },
    { "sha256": "b49cce4def77254c04f2846c276977a18ba802104ac8e4584da7cc49bde4a2d5", "size": 1048576, "mime_type": "application/pdf", "name": "spec.pdf" }
  ]
}
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `results` | `BlobCreateResponse[]` | 是 | 与 `blobs` 顺序一一对应；状态为 `pending` 的逐个 `PUT` 后调用 `:complete`，状态为 `ready` 的表示秒传复用可直接引用；同一批次内哈希相同的条目自动复用同一个 `blob_id` |

```json
{
  "results": [
    {
      "blob_id": "blob_0mxq1t6kfuphly6m0dl",
      "status": "pending",
      "upload": {
        "method": "PUT",
        "url": "https://oss.example.com/…?signature=…",
        "headers": { "Content-Type": "image/png" },
        "expires_at": "2026-11-05T16:15:00+08:00"
      }
    },
    {
      "blob_id": "blob_0mxq1t6kfkmvnaw2yyi",
      "status": "ready"
    }
  ]
}
```

**错误**：超过 20 个或单个文件 `size` 超过 200 MiB 返回 413 `payload_too_large`；`blobs` 为空返回 400 `invalid_request`。

### `POST /v1/blobs/{blob_id}:complete`
文件 PUT 到对象存储 后调用，服务校验哈希和大小，通过后文件变为可用。

**认证**：令牌或 AK/SK（`blobs:write`），带用户。只有申请上传的 app 能调用。

**请求**：无请求体。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `blob_id` | `string` | 是 | 文件 ID |
| `status` | `enum` | 是 | `ready` |

```json
{ "blob_id": "blob_shot_1", "status": "ready" }
```

**错误**：哈希或大小和申请时不一致返回 409 `conflict`，需要重新申请上传；对象存储上没有找到文件返回 409。

**规则**：Item 只能引用 `ready` 的文件，引用 `pending` 的文件这条 Item 会被拒绝。重复调用幂等。

### `POST /v1/blobs:register`
登记一个调用方已经放在对象存储上的对象，拿到 `blob_id`，不用再上传。服务登记时读一次对象的元信息确认它存在，不下载内容、不拷贝；
之后读文件（身份比对截片段、样本、下载地址）都直接读这个对象。

**认证**：令牌或 AK/SK（`blobs:write`），带用户。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `key` | `string` | 是 | 对象在服务所用 bucket 里的完整 key，如 `wearable/audio/2026/11/16/rec-001.m4a`；最长 1024，不能含 `..` 段 |
| `mime_type` | `string` | 是 | 如 `audio/mp4` |
| `name` | `string` | 否 | 文件名 |

```json
{ "key": "wearable/audio/2026/11/16/rec-001.m4a", "mime_type": "audio/mp4", "name": "rec-001.m4a" }
```

**响应**：[Blob](data-model.md#blob)，`status` 一定是 `ready`；登记的文件没有 `sha256`。

```json
{ "blob_id": "blob_31", "status": "ready", "size": 482133, "mime_type": "audio/mp4", "name": "rec-001.m4a" }
```

**错误**：`key` 落在服务自己的存储前缀下返回 403 `forbidden`；对象不存在或读不到返回 422 `schema_invalid`（`details.path` 为 `$.key`）；
超过大小上限（200 MiB `【初值】`）返回 413；这个部署没有启用登记返回 501 `not_implemented`。

**规则**

| 项 | 规则 |
|---|---|
| 只支持一个 bucket | 对象必须在服务配置的同一个 bucket 里 |
| 去重 | 同一个 app、同一个用户登记同一个 `key`，返回原来的 `blob_id` |
| 生命周期 | 对象归调用方管：服务不删它（删原文、注销用户时只删服务这边的记录）。调用方删了、覆盖了对象，之后用到这个文件的地方（如身份比对）会失败，已经做完的不受影响 |
| 归属 | 服务不校验这个对象属于哪个用户，按调用方的声明归到 `X-User-Id` 指定的用户 |

### `GET /v1/blobs/{blob_id}`
获取文件信息和临时下载地址，溯源时用来查看原始截图、录音等。

**认证**：令牌或 AK/SK（`blobs:read`），带用户。

**能不能读**：引用这个文件的 Item 中，至少有一条对读取方是“返回”（[读取判定](concepts.md#56-读取判定)），文件就能读；否则返回 404。需要确认的，先读 Item、通过票据授权后再读文件。没被任何 Item 引用的文件，只有上传它的 app 能读。文件不会因为没被引用而过期。

**参数**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `session_id`、`purpose` | `string` | 否 | [读取上下文](#14-读取上下文-access) |

**响应**：[Blob](data-model.md#blob) 的全部字段，再加：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `download` | `DownloadTarget` | 是 | 下载地址 |

**DownloadTarget**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `url` | `string` | 是 | 临时下载地址 |
| `expires_at` | `time` | 是 | 过期时间，过期后重新调用本接口 |

```json
{
  "blob_id": "blob_shot_1", "status": "ready",
  "sha256": "9f86d081884c7d65…", "size": 482133, "mime_type": "image/png", "name": "screenshot.png",
  "download": { "url": "https://oss.example.com/…?signature=…", "expires_at": "2026-11-05T17:10:00+08:00" }
}
```

---

## 4. 写入

### `POST /v1/items:batch`
写入数据，单条写入就是一批只有一条。同一个 `external_id` 再次写入时按 kind 的规则去重或更新（[规则](concepts.md#kind数据形态固定-5-种)），重试安全。

**认证**：令牌或 AK/SK（`items:write`），带用户。写入方由认证信息确定，不用在 Item 里填。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `items` | [Item](data-model.md#item)`[]` | 是 | 要写入的数据，最多 100 条 |
| `defaults` | `object` | 否 | 这批 Item 共用的字段，可以是 Item 的任意调用方字段 |

**`defaults` 怎么合并**：每条 Item 缺的顶层字段从 `defaults` 补上；某条自己写了的字段，整个字段以它为准，不和 `defaults` 里的同名字段深度合并（如某条写了 `source`，就完全用它的 `source`）。合并后每条都必须是完整的 Item。

样例一：一次上报 3 次应用自有运动心率事件，公共字段放进 `defaults`：

```json
{
  "defaults": {
    "schema_version": "1.0", "kind": "event", "kind_version": "1", "subtype": "x.watch.heart_rate",
    "source": { "origin": "apple_watch", "device_id": "sha256-3f9a1c0e" }, "visibility": "app"
  },
  "items": [
    { "external_id": "hr-20261105-0800", "occurred_at": "2026-11-05T16:00:00+08:00", "payload": { "value": 72, "unit": "bpm" } },
    { "external_id": "hr-20261105-0801", "occurred_at": "2026-11-05T16:01:00+08:00", "payload": { "value": 75, "unit": "bpm" } },
    { "external_id": "hr-20261105-0802", "occurred_at": "2026-11-05T16:02:00+08:00", "payload": { "value": 74, "unit": "bpm" } }
  ]
}
```

样例二：一次批量写入多图组图（`media/image` 的 `files` 列表）、独立原始文件（`media/file`）与随手笔记（`document/note`）：

```json
{
  "defaults": {
    "schema_version": "1.0",
    "kind_version": "1",
    "occurred_at": "2026-12-18T10:00:00+08:00"
  },
  "items": [
    {
      "kind": "media",
      "subtype": "image",
      "external_id": "album-whiteboard-01",
      "source": { "origin": "ios" },
      "payload": {
        "media_type": "image",
        "title": "白板架构草图组图",
        "files": [
          { "ref": { "blob_id": "blob_0mxq1t6kfuphly6m0dl" }, "mime_type": "image/png", "name": "slide-1.png", "width": 1920, "height": 1080 },
          { "ref": { "blob_id": "blob_0mxq1t6kfx91ab23cde" }, "mime_type": "image/png", "name": "slide-2.png", "width": 1920, "height": 1080 }
        ]
      }
    },
    {
      "kind": "media",
      "subtype": "file",
      "external_id": "raw-spec-pdf",
      "source": { "origin": "macos" },
      "payload": {
        "media_type": "file",
        "ref": { "blob_id": "blob_0mxq1t6kfkmvnaw2yyi" },
        "mime_type": "application/pdf",
        "title": "spec.pdf",
        "description": "架构评审原件"
      }
    },
    {
      "kind": "document",
      "subtype": "note",
      "external_id": "note-sqlite-wal",
      "source": { "origin": "obsidian" },
      "payload": {
        "title": "SQLite WAL 调优笔记",
        "content": [
          { "type": "text", "format": "markdown", "text": "> `synchronous=NORMAL` 在 WAL 下兼顾安全与吞吐。" }
        ]
      }
    }
  ]
}
```

样例三：其他 kind 的完整 Item 见 [examples/items/](examples/items/)，放进 `items` 数组即可，如 [Agent 会话](examples/items/conversation-agent-session.json)、[截图](examples/items/media-screen-screenshot.json)、[网页](examples/items/document-web-article.json)、[阅读笔记](examples/items/custom-reading-note.json)。

**响应**：请求本身合法时一律 200，结果逐条给出，顺序和请求一致；一条被拒绝不影响同批其他条目。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `results` | `WriteResult[]` | 是 | 和 `items` 一一对应 |

**WriteResult**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `external_id` | `string` | 是 | 对应请求里的哪一条 |
| `status` | `enum` | 是 | `accepted` 新写入 / `updated` 已存在，内容被覆盖、合并了消息，或只改了密级 / `duplicate` 内容和密级都没变，或重复的 event，未改动 / `rejected` 不合格 |
| `item_id` | `string` | 条件 | `rejected` 时没有 |
| `version` | `integer` | 条件 | 当前的修改次数，`rejected` 时没有 |
| `visibility` | `enum` | 条件 | 实际生效的密级，`rejected` 时没有。没声明时是 `app` |
| `visibility_source` | `enum` | 条件 | 取值同 [Item](data-model.md#item)，`rejected` 时没有 |
| `messages` | `MessageCounts` | 条件 | 只有 `conversation` 且 `status` 为 `updated` 时有 |
| `error` | `object` | 条件 | `rejected` 时有，结构见[批量接口里单条的错误](#17-响应结构和错误) |

**MessageCounts**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `added` | `integer` | 是 | 新增的消息数 |
| `updated` | `integer` | 是 | 内容变化、被覆盖的消息数 |
| `unchanged` | `integer` | 是 | 内容相同、跳过的消息数 |

样例：为了展示每种 `status`，混合了多种数据，不对应上面的请求（[items-batch.json](examples/responses/items-batch.json)）：

```json
{
  "results": [
    { "external_id": "hr-20261105-0800", "status": "accepted", "item_id": "itm_101", "version": 1, "visibility": "app", "visibility_source": "declared" },
    { "external_id": "shot-declared-session", "status": "accepted", "item_id": "itm_103", "version": 1, "visibility": "once", "visibility_source": "adjusted" },
    { "external_id": "hr-20261105-0801", "status": "duplicate", "item_id": "itm_102", "version": 1, "visibility": "app", "visibility_source": "declared" },
    { "external_id": "claude-code-f9431ed6", "status": "updated", "item_id": "itm_1", "version": 4, "visibility": "app", "visibility_source": "declared", "messages": { "added": 2, "updated": 0, "unchanged": 3 } },
    { "external_id": "bad-1", "status": "rejected", "error": { "code": 42201, "msg": "occurred_at 必填", "error": "schema_invalid", "details": { "path": "$.occurred_at" } } }
  ]
}
```

**整个请求的错误**：超过 100 条或 20 MiB 返回 413；请求体不是合法 JSON、没有 `items` 返回 400；这个用户这一分钟写入的条数（含本批）超过上限返回 429 `rate_limited`，整批都没保存，`Retry-After` 是到下一分钟的秒数（[concepts §6.9](concepts.md#69-什么时候生成)）。

**单条的错误**（`rejected`）：

| 错误标识 | 情况 |
|---|---|
| `schema_invalid` | 缺必填字段（如 `occurred_at`、对话消息的 `at`、空的 `document.content: []`）；发生时间不是带数字偏移的 `local_time`；`subtype` 与 `payload.media_type` 不匹配、标准 `subtype` 不在第一期公开清单里；引用的 `blob_id` 不存在、未上传完成、0 字节、文件头魔数与媒体模态不符；`media/file` 上传了不支持的格式（如 `.zip/.tar/.7z/.rar` 压缩包、`.exe/.dll/.so` 可执行文件、原始数据库或未知二进制）；`thread_id` 超过 128 字符 |
| `conflict` | 同一 `thread_id` 里已有 kind 或 subtype 不同的数据；同一 `external_id` 再次写入时 `thread_id` 和原来的不同（`details.path` 为 `$.thread_id`） |
| `forbidden` | 写别的 app 的自定义类型 `x.<别的 app>.*`；引用别的 app 或别的用户的文件 |
| `payload_too_large` | 单条超过 2 MiB、`context` 超过 8 KiB、`attributes` 超过 4 KiB、单条 `media.files` 超过 20 个、或媒体文件超过分模态上限（图 `20 MiB` / 文件 `100 MiB` / 音视频 `200 MiB`） |

**规则**

| 项 | 规则 |
|---|---|
| 幂等 | 幂等键是 `(账号域, user_id, app, kind, external_id)`，网络重试安全 |
| 发生时间 | `occurred_at` 必填，所有发生时间都写用户当时所在地的时区偏移，如 `2026-11-17T20:00:00+08:00`、`2026-11-17T12:00:00+00:00`；不能写 `Z`，不能不带偏移。这条数据算用户的哪一天按它的偏移算（[规则](concepts.md#时间和时区)） |
| 标的物归组 | 同一写入方、同一 `thread_id` 的 Item 归入同一条 Observation；不传时按 kind 取默认值。同一 thread 内 kind、subtype 必须相同，写入后不能改（[规则](concepts.md#62-观察层item--segment--observation)） |
| 再次写入 | `document`、`media`、`custom`：整条覆盖，旧内容不保留。“内容”指除 `visibility` 以外的全部调用方字段（`payload`、`metadata`、`context`、`source`、`occurred_at` 等），有任何变化就覆盖，`item_id` 不变、`version` 加 1（例如更新同一段音视频或文件时，先上传新 Blob，再用相同的 `kind` 与 `external_id` 写入且保持 `thread_id` 不变或不传即可）。`event`：内容不修改。`conversation`：见下一行 |
| 对话合并 | 全量重传或只传增量都可以。消息：新 `id` 追加；已有 `id` 内容相同则跳过，变化则覆盖这条消息；请求里没出现的消息保持不变；不支持删除单条消息。消息以外的字段（`title`、`context_info`、`metadata`、`context`、`source`）：传了就用新值替换，没传就保留原值。有任何变化 Item 的 `version` 加 1 |
| Code Agent 采集转换 | 服务统一接收标准 [Message](data-model.md#message) 协议，不直接解析各厂商私有日志块：调用方需在写入前将 Anthropic / Claude Code 的 `thinking`、`tool_use` 及伪装在 `role: "user"` 下的 `tool_result`（或 OpenAI / Codex 的 `reasoning`、`function_call`、`function_call_output`）映射为标准 `thinking`、`tool_calls` 与 `role: "tool"`（`tool_call_id`），并将 UTC `Z` 时间换算为用户当地偏移 `±HH:MM`；接近 `2 MiB` 的超长编程会话可换新 `external_id` 并共用同一 `thread_id` 分片续写（详见 [data-model · conversation](data-model.md#conversation)） |
| 密级 | 传了 `visibility` 直接采信；没传时用 App Profile 的 `default_visibility`；都没有就是 `app`（[规则](concepts.md#53-密级由谁决定)）。非 `conversation` 声明 `session` 时仍写入，收紧为 `once`，`visibility_source` 为 `adjusted` |
| 覆盖后的记忆 | 来源包含这条原文的 Segment 按新内容重新生成，记忆随之增量更新（[规则](concepts.md#67-原文和身份变化时)）。进度看[变更](#get-v1changes)里的 `processing.*`、`memory.*` |
| 改密级 | 再次写入时带了不同的 `visibility`，以新值为准（`event` 也一样），`version` 不变；只改了密级时 `status` 为 `updated`。和 `set-visibility` 一样写一条 `items.set_visibility` 审计 |
| 异步处理 | 写入成功只代表原文已保存；判定密级、进入观察层、构建记忆都是异步的，进度看 Item 的 `processing` 或[拉取变更](#get-v1changes) |
| 多模态与文件处理 | 第一期全部 **8 种公开标准类型**均进入观察层切段：<br>• `media/{image,audio,video}`：若调用方已提供结构合法的非空 `description` / `transcript` / `script`，直接采信免调模型；未提供时分别由服务端 `[multimodal]`（看图、视频分镜）与 `[asr]`（语音转写 + `spk1/spk2` 说话人分离）自动生成；<br>• `media/file`：前置白名单强校验后，统一解包 PDF、Office（Word/Excel/PPT/ODF）、HTML/EPUB/邮件、CSV、主流代码与配置文件及图音视频为有序 `ContentBlock[]` + 页码 `pages` 坐标（自动过滤 `<64px` 装饰碎图与跨页重复水印，有效插图存派生 `Blob`），后置与 `document/{note,doc}` 共用同一套块级切段管线；<br>• 空壳防护：若独立媒体或文件损坏无法提取出任何有效文本，记 `processing.segmenting = failed` 并发 `processing.failed` 变更，绝不生成空壳 `Segment`；<br>• 记忆消费边界：当前仅 `conversation/transcript.ambient` 与 `media/audio` 默认进入下游 `life_timeline` / `social_graph` 记忆切面，其余 6 种标准类型第一期截止于 `Segment` 层 |
| 说话人 | 服务不自己建人物：`role: user` 为用户本人（渲染为 `"我"`），带 `person_id` 的为对应图谱人物；音频中经 `[asr]` 分离或调用方传入 `sender.id` 的未关联说话人保留代号 **`spk1`、`spk2`...**（不入 `mentions`）；调用方自带转写但完全未传说话人标识时标为 **`unknown`**（[规则](concepts.md#83-人物从哪来)） |
| 说话人身份变了 | 同一个 `thread_id` 里同一个 `sender.id` 永远是同一个人，以时间线上最新的文件（比 `occurred_at`，同一时间再比写入先后）里声明的 `person_id` 为准，更早的文件声明的不生效：和之前声明的不一样时，服务把这条素材线里之前这个标签的句子回填成新身份并回刷叙事；显式 `null` 改回“其他人”；不带 `person_id` 沿用之前的身份。不需要另调接口（[规则](concepts.md#83-人物从哪来)） |
| 切段范围 | 只在同一个 `thread_id` 里按时间切段；不同 `thread_id` 的原文即使时间上首尾相接也各自成段。同一次连续录音拆成的多条原文要带同一个 `thread_id`（[规则](concepts.md#62-观察层item--segment--observation)） |

### `POST /v1/items/{item_id}:set-visibility`
修改一条数据的密级，可以放宽也可以收窄。`version` 不变，立即生效。

**认证**：令牌或 AK/SK（`items:write`），带用户。只有写入它的 app 能调用。写一条 `items.set_visibility` 审计。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `visibility` | `enum` | 是 | 新密级：`once` / `session` / `app` / `domain`。`session` 只对 `conversation` 有效 |
| `reason` | `string` | 否 | 写入审计 |
| `apply_to_messages` | `boolean` | 否 | 只对 `conversation`：默认 `false`，单独设过密级的消息不变；`true` 时所有消息一并改成新密级 |

```json
{ "visibility": "domain", "reason": "用户打开了“共享运动数据”" }
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item_id` | `string` | 是 | Item ID |
| `visibility` | `enum` | 是 | 修改后的密级 |
| `visibility_source` | `enum` | 是 | 固定为 `declared` |

```json
{ "item_id": "itm_201", "visibility": "domain", "visibility_source": "declared" }
```

**错误**：数据对调用方“不存在”时返回 404；能读但不是写入方返回 403；非 `conversation` 设为 `session` 返回 400（写入时会收紧，这里直接拒绝，避免调用方误以为改成功了）。

**规则**：消息的密级只能比 Item 更严。Item 收窄后，原来比新密级宽的消息跟着收窄到 Item 的密级。已有的权限设置不受影响，它们优先于密级（[规则](concepts.md#55-权限设置)）。由它生成的 Segment 和记忆：收窄立即生效，放宽要等异步重新生成后才生效（[规则](concepts.md#67-原文和身份变化时)）。

### `POST /v1/items/{item_id}:reprocess`
Profile、类型注册或单条 `context` 改了之后，让历史数据按新规则重新处理。改动默认只影响之后写入的数据。

**认证**：令牌或 AK/SK（`items:write`），带用户。只有写入它的 app 能调用。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `stages` | `enum[]` | 是 | 要重做的阶段：`segmenting` 重新生成来源包含它的 Segment。记忆随 Segment 增量更新 |

```json
{ "stages": ["segmenting"] }
```

**响应**：202，`data` 为 `null`。进度看 Item 的 `processing`，完成时产生 `processing.completed` 变更。

**错误**：数据对调用方“不存在”时返回 404；能读但不是写入方返回 403。

**规则**：重新处理不改密级（密级只由写入方声明或 `set-visibility` 修改）；处理失败（`processing.segmenting` 为 `failed`）的原文也用它重做。

### `GET /v1/items:lookup`
用本 app 自己的 `external_id` 换服务的 `item_id`。用于调用方只记得自己的 ID（如会话 ID），想改密级、重新处理、删除时。只能查本 app 写入的数据，是精确换 ID，不是搜索。

**认证**：令牌或 AK/SK（`items:write` 或 `items:read`），带用户。

**参数**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kind` | `enum` | 是 | `external_id` 在同一 kind 内唯一，所以要带上 |
| `external_id` | `string` | 是 | 写入时用的 ID |

```
GET /v1/items:lookup?kind=conversation&external_id=claude-code-f9431ed6
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item_id` | `string` | 是 | Item ID |
| `kind` | `enum` | 是 | 同请求 |
| `subtype` | `string` | 是 | 这条数据的 subtype |
| `external_id` | `string` | 是 | 同请求 |
| `version` | `integer` | 是 | 当前版本号 |

```json
{ "item_id": "itm_1", "kind": "conversation", "subtype": "agent.session", "external_id": "claude-code-f9431ed6", "version": 4 }
```

**错误**：没有这条，或不是本 app 写入的，返回 404。

---

## 5. 溯源与纵切面检索

Kristal 将上下文消费划分为三个**纵向信息层级**（`Item 原始信息 ← Segment 成段观察 ← Memory 知识提炼`）与多个**横向记忆切面**。接入方可根据业务对保真度与概括度的要求，直接选择对应层级的接口：

| 业务场景 | 推荐使用的纵/横切面接口 | 为什么选这一层 |
|---|---|---|
| 先探知平台支持哪些 `kind/subtype`、数据源及当前开启的记忆切面 | [`GET /v1/types`](#get-v1types)、[`GET /v1/origins`](#get-v1origins)、[`GET /v1/memories/types`](#get-v1memoriestypes) | 免认证元数据发现，无需用户上下文即可获取协议定义与切面路由 |
| 先查看某个用户名下实际存有哪些 `kind/subtype` 数据及时间跨度 | [`GET /v1/catalog`](#get-v1catalog) | 按 `(写入方, kind, subtype)` 汇总条数与时间窗，不含正文，适合看板导航与 Agent 查询前探路 |
| 消费**原始保真数据**（如心率/运动 `event/*`、笔记 `document/*`、自定义业务单据 `custom/*`），或读取完整原始消息与附件引用 | [`POST /v1/items:list`](#post-v1itemslist)、[`POST /v1/items:get`](#post-v1itemsget)、[`GET /v1/items/{item_id}`](#get-v1itemsitem_id) | **Item 层原样进、原样出**（保留全部 `payload`、嵌套 JSON、原始时区偏移与多模态 `blob_id`），覆盖暂未切段的全部数据类型 |
| 消费**规整后的成段对话/会议切片**（如查某天与某人的当面对话片段、拿摘要目录或按 `range_ms` 播放会议原声切片） | [`POST /v1/segments:list`](#post-v1segmentslist)、[`POST /v1/segments:get`](#post-v1segmentsget) | **Segment 层黄金中间粒度**：碎消息已聚合、长录音已切分、人物代号已渲染成当前名字，比日叙事保留原话细节与原声毫秒区间 |
| 消费**跨段提炼的长期知识**（人生叙事、事件脉络、社交关系网、外部记忆事实） | [`POST /v1/context:query`](#post-v1contextquery) 或各切面接口（[§9](#9-人生叙事)、[§9.5](#95-社交图谱记忆)） | **Memory 层知识提炼**：支持带自然语言问题跨切面召回、精排与冲突去重 |
| **自顶向下逐跳溯源**（从一条记忆追查原话段、原始报文及多模态原文件） | `Memory.sources` → [`POST /v1/segments:get`](#post-v1segmentsget) → [`POST /v1/items:get`](#post-v1itemsget) → [`GET /v1/blobs/{blob_id}`](#get-v1blobsblob_id) | 每层保留精确血缘（`segment_id`、`item_id`、`item_version`、`locator`），权限统一校验并写入审计 |

原文只保留最新内容；来源的 `item_version` 比原文当前的 `version` 小时，说明原文后来被覆盖过，衍生段与记忆正在按新内容更新。所有读取接口均按[读取判定](concepts.md#56-读取判定)或[配料表](concepts.md#65-记忆的权限配料表)判断权限，响应均为[部分返回](#15-读取响应)。

### `GET /v1/items/{item_id}`
读一条原文的详情。

**认证**：令牌或 AK/SK（`items:read`），带用户。审计 `items.get`。

**参数**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `session_id`、`purpose` | `string` | 否 | [读取上下文](#14-读取上下文-access) |

```
GET /v1/items/itm_1?session_id=claude-code-f9431ed6&purpose=查看记忆的出处
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item` | [Item](data-model.md#item) | 是 | 调用方字段加服务返回的字段。整条需要确认时为 `null` |
| `complete` | `boolean` | 是 | 见[读取响应](#15-读取响应) |
| `withheld` | [Withheld](data-model.md#withheld)`[]` | 是 | 见[读取响应](#15-读取响应) |

几种结果：

| 情况 | `item` | `withheld` |
|---|---|---|
| 能读 | 完整 Item | 空数组 |
| 整条需要确认 | `null` | 一组，包含这条 |
| 对话里部分消息需要确认 | 照常返回，被挡住的消息只保留占位（[Message](data-model.md#message)） | 一组，包含这条 |
| 不存在，或对读取方“不存在” | 404 | — |

样例：会话里 `m3` 的密级是 `session`，读取时没带 `session_id`，于是被挡住（[item-get-partial.json](examples/responses/item-get-partial.json)，下面省略了 `m1`、`m2` 的内容）：

```json
{
  "item": {
    "item_id": "itm_1", "owner_app_id": "macos-assistant", "owner_app_name": "Mac 助理", "version": 4,
    "schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "agent.session",
    "external_id": "claude-code-f9431ed6", "occurred_at": "2026-11-05T11:13:40+08:00",
    "visibility": "app", "visibility_source": "declared",
    "created_at": "2026-11-05T11:13:40+08:00", "updated_at": "2026-11-05T11:16:10+08:00", "thread_id": "claude-code-f9431ed6",
    "processing": { "segmenting": "done" }, "attributions": [],
    "payload": {
      "title": "修复登录页报错",
      "messages": [
        { "id": "m1", "role": "user", "content": [{ "type": "text", "text": "这张截图里的报错帮我看下" }] },
        { "id": "m2", "role": "assistant", "content": [{ "type": "text", "text": "报错是 helper 未定义，我先找一下引用。" }] },
        { "id": "m3", "role": "user", "at": "2026-11-05T11:16:10+08:00", "content": [], "withheld": true, "ticket": "tk_2" }
      ]
    }
  },
  "complete": false,
  "withheld": [{
    "kind": "conversation", "subtype": "agent.session", "owner_app_id": "macos-assistant", "owner_app_name": "Mac 助理",
    "count": 1, "by_visibility": { "session": 1 },
    "time_range": ["2026-11-05T11:13:40+08:00", "2026-11-05T11:13:40+08:00"],
    "items": [{ "item_id": "itm_1", "occurred_at": "2026-11-05T11:13:40+08:00" }],
    "ticket": "tk_2"
  }]
}
```

### `POST /v1/items:get`
一次读多条原文，用于一条记忆的来源原文有很多条时一起溯源。权限和单条读取完全一样，逐条判断。

**认证**：令牌或 AK/SK（`items:read`），带用户。审计 `items.get`，一次请求一条审计。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item_ids` | `string[]` | 是 | 要读哪些，最多 50 条 `【初值】` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

```json
{
  "item_ids": ["itm_1", "itm_101", "itm_999"],
  "access": { "purpose": "查看记忆 mem_40 的出处" }
}
```

**响应**：[部分返回](#15-读取响应)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `items` | [Item](data-model.md#item)`[]` | 是 | 能读的 Item，顺序和请求一致。对话里部分消息需要确认时照常返回，那些消息只保留占位 |
| `not_found` | `string[]` | 是 | 不存在，或对读取方“不存在”的 `item_id`；没有时为空数组 |
| `complete` | `boolean` | 是 | 见[读取响应](#15-读取响应) |
| `withheld` | [Withheld](data-model.md#withheld)`[]` | 是 | 整条或部分需要确认的数据，按“写入方 × subtype”合并分组 |

样例：`itm_1` 能读，`itm_101` 需要确认，`itm_999` 不存在（`itm_1` 的内容省略，同[读一条](#get-v1itemsitem_id)）：

```json
{
  "items": [{ "item_id": "itm_1", "version": 4, "kind": "conversation", "subtype": "agent.session", "owner_app_id": "macos-assistant", "owner_app_name": "Mac 助理" }],
  "not_found": ["itm_999"],
  "complete": false,
  "withheld": [{
    "kind": "event", "subtype": "health.heart_rate", "owner_app_id": "watch", "owner_app_name": "手表",
    "count": 1, "by_visibility": { "app": 1 },
    "time_range": ["2026-11-05T16:00:00+08:00", "2026-11-05T16:00:00+08:00"],
    "items": [{ "item_id": "itm_101", "occurred_at": "2026-11-05T16:00:00+08:00" }],
    "ticket": "tk_3"
  }]
}
```

**错误**：超过 50 条返回 413；`item_ids` 为空返回 400。

### `POST /v1/items:list`
按条件和时间范围分页查询原始信息（[Item](data-model.md#item)）。

**典型使用场景**
- 按时间窗与 `origins` 查询未接入切段的原始结构化数据（如 Apple Watch / Garmin 上报的 `event/health.*` 运动与心率记录、个人笔记 `document/note`、自定义业务记录 `custom/x.<app>.*`）；
- 按 `thread_ids` 拉取某次连续录音或长会话下的全部原始分片；
- 列表页传 `include_payload = false` 先快速拉取元信息目录（服务端不读取大字段 `payload`），用户点开某条后再调 [`POST /v1/items:get`](#post-v1itemsget) 读取完整内容。

**认证**：令牌或 AK/SK（`items:read`），带用户。审计 `items.list`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kinds` | `enum[]` | 否 | 只看这些 `kind` |
| `subtypes` | `string[]` | 否 | 只看这些 `subtype`，支持精确匹配与前缀 `health.*`、`recording.*` |
| `owner_app_ids` | `string[]` | 否 | 只看这些写入方 app |
| `origins` | `string[]` | 否 | 只看这些 `source.origin`（如 `apple_watch`、`claude_code`） |
| `device_ids` | `string[]` | 否 | 只看这些 `source.device_id` |
| `thread_ids` | `string[]` | 否 | 只看这些 `thread_id` 素材线下的原文 |
| `external_ids` | `string[]` | 否 | 只看这些 `external_id` |
| `time_range` | [TimeRange](#post-v1datadelete) | 否 | `occurred_at` 时刻落在 `[from, to)` 内（两端带时区，跨时区偏移按真实物理时刻比较） |
| `include_payload` | `boolean` | 否 | 默认 `true`；为 `false` 时只返回元信息，省略大体积 `payload` 与 `attributions` |
| `order` | `enum` | 否 | 按 `occurred_at` 物理时刻排序：`desc`（默认，最新在前）或 `asc` |
| `page` | `integer` | 否 | 页码，从 `1` 开始，默认 `1` |
| `page_size` | `integer` | 否 | 每页条数，`1`–`100`，默认 `20` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

```json
{
  "kinds": ["event"],
  "subtypes": ["health.*"],
  "origins": ["apple_watch"],
  "time_range": {
    "from": "2026-12-16T00:00:00+08:00",
    "to": "2026-12-17T00:00:00+08:00"
  },
  "include_payload": true,
  "order": "desc",
  "page": 1,
  "page_size": 10,
  "access": { "purpose": "展示今日运动与健康记录" }
}
```

**响应**：[部分返回](#15-读取响应) + 页码分页信息。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `items` | [Item](data-model.md#item)`[]` | 是 | 当前页能读的 Item（`include_payload = false` 时不含 `payload` 和 `attributions`） |
| `page` | `integer` | 是 | 当前页码 |
| `page_size` | `integer` | 是 | 每页条数 |
| `total` | `integer` | 是 | 满足过滤条件的可读与部分可读 Item 总数 |
| `has_more` | `boolean` | 是 | 是否还有下一页（`page * page_size < total`） |
| `complete`、`withheld` | `boolean`、[Withheld](data-model.md#withheld)`[]` | 是 | 当前页时间窗内被挡住、需要用户确认的数据（按“写入方 × subtype”分组签发票据） |

```json
{
  "items": [
    {
      "item_id": "itm_0mxpz46ji8t8ugcr8hs",
      "owner_app_id": "glasses-app",
      "owner_app_name": "智能助手",
      "version": 1,
      "schema_version": "1.0",
      "kind": "event",
      "kind_version": "1",
      "subtype": "health.workout",
      "external_id": "wk-20261216-run",
      "occurred_at": "2026-12-16T07:30:00+08:00",
      "payload": {
        "value": 5.2,
        "unit": "km",
        "attributes": { "sport": "running", "avg_hr": 148 }
      },
      "source": { "origin": "apple_watch", "device_id": "aw-ultra" },
      "metadata": { "sync_batch": "morning" },
      "visibility": "app",
      "visibility_source": "declared",
      "created_at": "2026-12-16T10:14:23+00:00",
      "updated_at": "2026-12-16T10:14:23+00:00",
      "thread_id": "auto:health.workout",
      "processing": { "segmenting": "skipped" },
      "attributions": []
    }
  ],
  "page": 1,
  "page_size": 10,
  "total": 1,
  "has_more": false,
  "complete": true,
  "withheld": []
}
```

**错误与规则**
- `page < 1`、`page_size` 超出 `1..100`、或 `time_range` 未带时区 / `from >= to` 返回 400 `invalid_request`；缺少 `items:read` 令牌 scope 返回 403。
- 跨时区写入的 `occurred_at`（如东京 `+09:00` 与新加坡 `+08:00`）一律换算成真实物理时刻排序和筛选，返回值仍原样保留写入时的 `occurred_at` 字符串。
- 对读取方无资格或被 `deny` 的条目自动排除，不计入 `total`；整条或部分消息需要确认的条目按当前页时间窗聚合进 `withheld`，批准票据后可调 [`POST /v1/tickets/{ticket_id}:read`](#post-v1ticketsticket_idread) 取回。

---

### `POST /v1/segments:list`
按条件和时间范围分页查询观察层成段信息（[Segment](data-model.md#segment)），只返回当前有效的段（不含已被覆盖替代的旧段）。

**典型使用场景**
- **Agent 渐进式上下文检索**：先传 `include_entries = false` 拉取某天或某段时间的成段目录（仅含段序号 `seq`、一句话 `title`、客观 `summary`、`tags`、出场人物 `mentions` 与来源 `sources`，体积小、无长正文噪音），挑中相关 `segment_id` 后再调 [`POST /v1/segments:get`](#post-v1segmentsget) 取完整多模态 `entries` 与 `text`；
- **按人物查共现片段**：传 `person_ids: ["p_xxx"]` 直接找出某个人物参与说话或出场的所有录音/对话片段（合并过的人物会自动包含历史旧代号）；
- **还原整份文档/长会话切片**：传 `thread_ids` + `order: "asc"` 按 `(start_ms, seq, segment_id)` 严格保序拉出整条素材线切出的所有段。

**认证**：令牌或 AK/SK（`segments:read`），带用户。审计 `segments.list`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kinds` | `enum[]` | 否 | 只看这些 `kind` |
| `subtypes` | `string[]` | 否 | 只看这些 `subtype`，支持精确匹配与前缀 `transcript.*`、`agent.*` |
| `owner_app_ids` | `string[]` | 否 | 只看这些写入方 app |
| `thread_ids` | `string[]` | 否 | 只看这些 `thread_id` 素材线切出的段 |
| `observation_ids` | `string[]` | 否 | 只看这些 `observation_id` 下的段 |
| `person_ids` | `string[]` | 否 | 只看包含这些人物出场/说话的段（支持 `me` 或 `p_xxx`，自动包含合并进该人物的旧代号） |
| `time_range` | [TimeRange](#post-v1datadelete) | 否 | 只要与 `[from, to)` 时间区间有交集的段（`end_at >= from` 且 `start_at < to`） |
| `include_entries` | `boolean` | 否 | 默认 `true`；为 `false` 时只返回序号、标题、摘要、标签、时间、人物与来源等轻字段，省略 `entries` 和 `text` |
| `order` | `enum` | 否 | 按 `(start_at, seq)` 排序：`desc`（默认，最新在前）或 `asc` |
| `page` | `integer` | 否 | 页码，从 `1` 开始，默认 `1` |
| `page_size` | `integer` | 否 | 每页条数，`1`–`100`，默认 `20` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

```json
{
  "subtypes": ["audio"],
  "person_ids": ["p_0mxpz46jcz9yqqqrnot"],
  "include_entries": false,
  "order": "desc",
  "page": 1,
  "page_size": 10
}
```

**响应**：[部分返回](#15-读取响应) + 页码分页信息。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `segments` | [Segment](data-model.md#segment)`[]` | 是 | 当前页能读的 Segment（人物代号已渲染为当前最新名字） |
| `page`、`page_size`、`total`、`has_more` | `integer`、`boolean` | 是 | 页码分页元数据 |
| `complete`、`withheld` | `boolean`、[Withheld](data-model.md#withheld)`[]` | 是 | 当前页时间窗内需要确认的段，批准票据后可经 `tickets/{ticket_id}:read` 取回 |

```json
{
  "segments": [
    {
      "segment_id": "seg_978b0e0239000823251e3dd2",
      "observation_id": "obs_d6be416e87d66e85786a903f",
      "seq": 0,
      "owner_app_id": "glasses-app",
      "owner_app_name": "智能眼镜",
      "kind": "media",
      "subtype": "audio",
      "time_range": ["2026-12-16T02:00:05+00:00", "2026-12-16T02:00:23+00:00"],
      "utc_offset": "+08:00",
      "title": "与陈明对齐多端同步压测与文件流式接口",
      "source_context": { "roles": ["participant", "user"] },
      "summary": "陈明提议下周跑完多端上下文同步压测，我答应当天先把本地文件流式接口定下来。",
      "points": ["陈明提议下周跑完多端上下文同步的压测", "我打算今天先把本地文件流式接口定下来"],
      "tags": ["接口设计", "压测"],
      "mentions": [
        { "person_id": "p_0mxpz46jcz9yqqqrnot", "confirmed": true, "name": "陈明" },
        { "person_id": "p_c5ebc273033cc52619cf", "confirmed": true, "name": "我" }
      ],
      "sources": [
        {
          "item_id": "itm_0mxpz46jiqbyqqn2t3i",
          "item_version": 1,
          "owner_app_id": "glasses-app",
          "owner_app_name": "智能眼镜",
          "locator": { "time_ms": [5000, 23000] }
        }
      ],
      "visibility": "domain",
      "created_at": "2026-12-16T10:14:25+00:00"
    }
  ],
  "page": 1,
  "page_size": 10,
  "total": 1,
  "has_more": false,
  "complete": true,
  "withheld": []
}
```

**错误与规则**
- **未配置观察层切段的类型拒绝查询（`42203 segmenting_not_supported`）**：第一期公开的 **8 种标准类型**（`conversation/agent.session`、`conversation/transcript.ambient`、`document/doc`、`document/note`、`media/audio`、`media/file`、`media/image`、`media/video`）均已接入观察层切段；若请求传入尚未接入切段的类型（如 `event/*`、`custom/*` 或未开放的 `subtype`），接口直接返回 HTTP `422`（`code: 42203`, `error: "segmenting_not_supported"`），并在 `details` 中明确列出不支持的范围 `unsupported` 以及当前已启用切段的 `supported_scopes`，提示改用 [`POST /v1/items:list`](#post-v1itemslist) 查询原文层：
  ```json
  {
    "code": 42203,
    "msg": "查询的 kind/subtype（custom/*）未配置观察层清洗切段规则（仅保存在 Item 层），请改用 items:list 查询",
    "data": {
      "error": "segmenting_not_supported",
      "details": {
        "unsupported": ["custom/*"],
        "supported_scopes": [
          "conversation/agent.session", "conversation/transcript.ambient",
          "document/doc", "document/note",
          "media/audio", "media/file", "media/image", "media/video"
        ]
      }
    },
    "trace_id": "7f3c91a04d2e4b8ca1029384756ab123"
  }
  ```
- 权限与记忆层一样按段的配料表（`label_id`）及指定条目设置（`item_level_blocks`）判断；需要确认的段签发 `read_kind = "segment"` 的票据，批准后用 `segments:read` 调用 `tickets/{ticket_id}:read` 直接取回。

### `POST /v1/segments:get`
按 `segment_id` 批量读取完整成段信息详情（始终包含自包含多模态 `entries`、纯文本表达 `text` 与来源 `sources`）。

**典型使用场景**
- 从 `Memory.sources[].segment_id` 或 `segments:list`（轻模式）选定目标段后，批量拉取完整多模态内容块（`text` / `image` / `audio` / `video`）及精确时间戳定位。

**认证**：令牌或 AK/SK（`segments:read`），带用户。审计 `segments.get`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `segment_ids` | `string[]` | 是 | 要读哪些段，最多 50 条 `【初值】` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

```json
{
  "segment_ids": ["seg_8b09c3f9364ef3f9a5ee945a", "seg_nonexistent"],
  "access": { "purpose": "查看助手会话段的完整对话与白板图片引用" }
}
```

**响应**：[部分返回](#15-读取响应)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `segments` | [Segment](data-model.md#segment)`[]` | 是 | 能读的完整 Segment，顺序和请求一致 |
| `not_found` | `string[]` | 是 | 不存在、已作废，或对读取方“不存在”的 `segment_id` |
| `complete`、`withheld` | `boolean`、[Withheld](data-model.md#withheld)`[]` | 是 | 需要用户确认的段对应的票据分组 |

```json
{
  "segments": [
    {
      "segment_id": "seg_8b09c3f9364ef3f9a5ee945a",
      "observation_id": "obs_bc6278e8f1dde70ccf1dbdfe",
      "seq": 0,
      "owner_app_id": "glasses-app",
      "owner_app_name": "智能眼镜",
      "kind": "conversation",
      "subtype": "agent.session",
      "time_range": ["2026-12-16T06:10:00+00:00", "2026-12-16T06:10:08+00:00"],
      "utc_offset": "+08:00",
      "entries": [
        {
          "at": "2026-12-16T06:10:00+00:00",
          "end_at": "2026-12-16T06:10:00+00:00",
          "speaker": "我",
          "role": "user",
          "content": [
            { "type": "text", "text": "这是刚拍的白板草图，帮我记一下重点" },
            { "type": "image", "ref": { "blob_id": "blob_0mxpz46jgoenpgeqv9w" }, "mime_type": "image/png", "name": "whiteboard.png", "description": "白板架构草图：列出了缓存 TTL 与流式文件读写接口" }
          ],
          "source": { "item_id": "itm_0mxpz46jlxcy53ez3eq", "locator": { "message_id": "m1" } }
        },
        {
          "at": "2026-12-16T06:10:08+00:00",
          "end_at": "2026-12-16T06:10:08+00:00",
          "speaker": "智能眼镜",
          "role": "assistant",
          "content": [{ "type": "text", "text": "已记录白板架构草图与待办。" }],
          "source": { "item_id": "itm_0mxpz46jlxcy53ez3eq", "locator": { "message_id": "m2" } }
        }
      ],
      "text": "[14:10:00] 我：这是刚拍的白板草图，帮我记一下重点 [图片：白板架构草图：列出了缓存 TTL 与流式文件读写接口]\n[14:10:08] 智能眼镜：已记录白板架构草图与待办。",
      "title": "记录白板架构草图重点",
      "source_context": { "roles": ["user", "assistant"] },
      "summary": "我上传了一张白板架构草图，请助手记下重点；助手记录了草图里的缓存 TTL 和流式文件读写接口。",
      "points": ["我上传白板架构草图请助手记录重点，草图列出了缓存 TTL 和流式文件读写接口"],
      "tags": ["架构草图"],
      "mentions": [
        { "person_id": "p_c5ebc273033cc52619cf", "confirmed": true, "name": "我" },
        { "person_id": "p_c9e3b5bdb5b02be55336", "confirmed": true, "name": "智能眼镜" }
      ],
      "sources": [
        {
          "item_id": "itm_0mxpz46jlxcy53ez3eq",
          "item_version": 1,
          "owner_app_id": "glasses-app",
          "owner_app_name": "智能眼镜",
          "locator": { "message_ids": ["m1", "m2"] }
        }
      ],
      "visibility": "app",
      "created_at": "2026-12-16T10:14:25+00:00"
    }
  ],
  "not_found": ["seg_nonexistent"],
  "complete": true,
  "withheld": []
}
```

**错误**：`segment_ids` 为空返回 400；超过 50 条返回 413 `too_large`。

---

## 6. 删除

删除只能删本 app 写入的原文。记忆由服务生成，不能单独删除。用户注销例外：删除这个用户在账号域内的全部数据（[`POST /v1/users:delete`](#post-v1usersdelete)）。

**进入观察层的原文（证据）也能删除，按“覆盖成空”级联更新**（[规则](concepts.md#67-原文和身份变化时)）：

- **立即生效**：接口返回时原文已经对所有读取方消失：[`GET /v1/items/{item_id}`](#get-v1itemsitem_id)、[`items:get`](#post-v1itemsget)、[`items:list`](#post-v1itemslist)、[`items:lookup`](#get-v1itemslookup)、溯源、数据目录都读不到它；它的归属、不再被任何 Item 引用的文件一并删除。
- **异步级联**：来源包含它的 Segment 随后作废，同一素材线（同一个 `thread_id`）里其余原文的内容和相邻的段一起重切；各记忆类型按段的变化增量更新，只剩它做证据的记忆会被删除。时效和覆盖、新写入相同（按各记忆类型的防抖）；需要立即生效时，删除后调 [`POST /v1/memories:flush`](#post-v1memoriesflush)。
- **正在录音的素材线**：还在尾部缓冲里（`processing.segmenting` 为 `running`）的原文同样能删，它的内容不会进入之后闭合的段。
- **删除后再写**：用同一个 `external_id` 再写入是一条全新的数据（`status: accepted`，新分配 `item_id`、`version` 从 1 开始），按新内容重新生成。

用户注销时由平台开通了注销的 app 调用 [`users:delete`](#post-v1usersdelete)，或由平台调用 [`/admin/v1/users:delete`](#post-adminv1usersdelete)，全部删除。

### `DELETE /v1/items/{item_id}`
删除一条 Item：内容、归属一并删除，不再被任何 Item 引用的文件一并清理；已进入观察层的，相关的段和记忆随后异步更新（见上）。

**认证**：令牌或 AK/SK（`items:write`），带用户。只有写入它的 app 能删。审计 `items.delete`，产生 `item.deleted` 变更。

**请求**：无请求体。

**响应**：202，`data` 为 `null`。返回时原文已经读不到；段和记忆在后台更新。

**错误**：已删除、不存在，或对调用方“不存在”时返回 404；能读但不是写入方返回 403；同一条正在被并发修改、重试后仍冲突返回 409 `conflict`，稍后重试即可。

### `POST /v1/data:delete`
异步删除 `X-User-Id` 指定用户在本 app 的数据，可以按条件删。每一条的处理同 [`DELETE /v1/items/{item_id}`](#delete-v1itemsitem_id)：已进入观察层的也删除，相关的段和记忆随后异步更新。

**认证**：AK/SK，带用户。审计 `data.delete`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `filter` | `Filter` | 否 | 删哪些；不传就是这个用户在本 app 的全部数据 |

**Filter**：字段都可选，多个字段之间是“且”，同一字段的多个值之间是“或”。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kinds` | `enum[]` | 否 | 如 `["event"]` |
| `subtypes` | `string[]` | 否 | 支持前缀，如 `["health.*"]` |
| `origins` | `string[]` | 否 | `source.origin`，精确匹配 |
| `external_ids` | `string[]` | 否 | 精确匹配 |
| `occurred_at` | `TimeRange` | 否 | 发生时间范围 |
| `metadata` | `object` | 否 | `metadata` 里这些键值都相等 |

**TimeRange**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `from` | `time` | 否 | 起始时间（含）；不填表示不限 |
| `to` | `time` | 否 | 结束时间（不含）；不填表示不限 |

TimeRange 的两端都是时刻：必须带时区（`Z` 或 `±HH:MM`），不带时区或格式不对返回 400 `invalid_request`；`from` 不早于 `to` 也返回 400。

```json
{ "filter": { "subtypes": ["health.*"], "occurred_at": { "to": "2026-10-01T00:00:00+08:00" } } }
```

**响应**：202。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `deletion_id` | `string` | 是 | 删除任务 ID，用来查进度 |

```json
{ "deletion_id": "del_1" }
```

### `GET /v1/data/deletions/{deletion_id}`
查询删除任务的进度，包括 [`users:delete`](#post-v1usersdelete) 的。

**认证**：AK/SK，带用户；查注销的进度时不带。只能查本 app 发起的任务。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `deletion_id` | `string` | 是 | 删除任务 ID |
| `status` | `enum` | 是 | `running` 进行中 / `done` 完成 / `failed` 失败，可以重新发起 |
| `deleted` | `integer` | 是 | 已删除的 Item 条数 |
| `skipped` | `integer` | 是 | 跳过的 Item 条数：删除时正在被并发修改、重试后仍冲突的，可以重新发起 |

```json
{ "deletion_id": "del_1", "status": "done", "deleted": 12, "skipped": 0 }
```

### `POST /v1/users:delete`
注销 `X-User-Id` 指定的用户：删除他在账号域内的全部数据，范围和平台的 [`/admin/v1/users:delete`](#post-adminv1usersdelete) 相同。异步执行。谁能调用见[概念 · 身份](concepts.md#3-身份)。

**认证**：AK/SK 签名（[§1.1](#11-认证)），带用户，不接受令牌；本地联调用的宽松认证（只校验 AK、不验签）下不开放。只有平台开通了注销的 app 能调用；账号域取 app 注册时的账号域，用户取签名覆盖的 `X-User-Id`。审计 `users.delete`。

**请求**：无请求体。

**响应**：202，同 [`POST /v1/data:delete`](#post-v1datadelete)。进度用 [`GET /v1/data/deletions/{deletion_id}`](#get-v1datadeletionsdeletion_id) 查，`skipped` 总是 0。

```json
{ "deletion_id": "del_9" }
```

**规则**
- 调用前先停止这个用户的写入：注销之后再写入、再带这个 `X-User-Id` 调用任何接口，都是一个新用户（会重新建好用户本人的人物，[概念 §8.1](concepts.md#81-万物皆对象)），所以查进度时不带 `X-User-Id`。
- 注销后 10 分钟 `【初值】` 内服务会再删一遍，清掉注销那一刻还在处理、之后写回来的数据；这期间不要再用这个 `X-User-Id` 写入（[规则](concepts.md#3-身份)）。
- 重复调用是安全的：每次都删一遍，返回新的 `deletion_id`。
- 审计记录不删除，按保留时间到期清理。

**错误**：app 没有开通注销、或服务处在宽松认证下返回 403；没带 `X-User-Id`、带了请求体返回 400；用令牌调用返回 401。

---

## 7. 上下文包

通用入口：读取方给出当前的问题和读取条件，按自己在 App Profile 里配置的组合规则（[ContextRecipe](data-model.md#contextrecipe)），一次拿到跨记忆类型组装好的上下文包（[ContextPackage](data-model.md#contextpackage)）。它不承载某一种记忆的参数化查询：按某种记忆自己的结构去查（如人生叙事按层级列出、逐级下钻），用这种记忆的专属接口（[§9 人生叙事](#9-人生叙事)）。规则见[概念 §6.8](concepts.md#68-上下文包-contextpackage)。记忆由服务生成，没有写入、修改、删除记忆的接口。

| 场景 | 怎么做 |
|---|---|
| agent 回答前带上用户最近的上下文 | 用 `default` 规则读，不指定类型就是全部记忆类型 |
| 只要某几种记忆 | 请求里带 `memory_types`，如 `["life_timeline"]` |
| 人生来信等玩法要某段时间的叙事 | 在 Profile 里配一套规则（如 `daily_letter`：只用人生叙事，要月、年两级），读的时候带 `time_range` |
| 按层级看人生叙事、逐级下钻、按日期取 | 用[人生叙事接口](#9-人生叙事) |
| 查看一条记忆从哪来 | 记忆的 `sources` 里列了 Segment 和原文，原文用 [`POST /v1/items:get`](#post-v1itemsget) 读 |
| 构建多模态内容（原声片段、关键帧） | 规则里打开 `include_segments`，用 Segment 的 `attachments` |

**读记忆的权限**：每条记忆按配料表判断，配料表里的每一类数据读取方都能读，才能读这条记忆。读不到的记忆不给内容，按“需要确认的那几类”的“写入方 × subtype”分组进 `withheld`，`withheld.items` 列的是记忆来源的原文（[规则](concepts.md#65-记忆的权限配料表)）。用户批准后用 [`tickets/{ticket_id}:read`](#post-v1ticketsticket_idread) 取回。

### `POST /v1/context:query`
按一套组合规则读取上下文包。

**认证**：令牌或 AK/SK（`memories:read`），带用户。审计 `context.query`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `recipe` | `string` | 否 | 用哪套组合规则，默认 `default`。规则在 [App Profile](data-model.md#appprofile) 的 `context_recipes` 里配置；没配 `default` 时用平台的默认规则（全部记忆类型、各用默认值） |
| `memory_types` | `enum[]` | 否 | 这次要哪些记忆类型，按顺序组装成 `sections`，如 `["life_timeline"]`。不传时用组合规则里的 `memory_types`；规则也没配，就用全部记忆类型 |
| `time_range` | [TimeRange](#post-v1datadelete) | 否 | 只要和这个范围有交集的记忆。不带 `query` 时不传就按每种类型的 `lookback_days` 往回看；带 `query` 时不传就由服务按问题定位时间 |
| `query` | `string` | 否 | 当前的问题，如“我和老朋友那次长谈聊了什么”。带它时由模型理解问题、定位相关的记忆并按相关度排序（见下方“带问题读取”）；不带时按时间读 |
| `conversation` | `object[]` | 否 | 当前对话的最近几轮，帮助理解 `query`（如“那次”指什么）。每项 `{ "role": "user" / "assistant", "text": "…" }`，按时间从早到晚，最多 20 条、合计 8000 字 `【初值】`；只用来理解问题，不存储、不进审计 |
| `include_segments` | `boolean` | 否 | 这次要不要附上记忆用到的 Segment；不传时用组合规则的设置 |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

每种类型的条数和参数（如人生叙事要哪几级）在组合规则的 `types` 里配，请求里不按类型覆盖；要按层级、按 ID 读某种记忆，用它的专属接口。

**带问题读取**（有 `query`）：每种记忆类型按自己的方式理解问题、召回候选（人生叙事：模型先定位相关的日期和关键词，再按日期精确取、按关键词语义检索），所有候选一起按和问题的相关度精排，每种类型取前 `limit` 条，组内按相关度从高到低，记忆带 `score`。

```json
{
  "query": "我和老朋友那次长谈，最后定下了什么？",
  "conversation": [{ "role": "user", "text": "帮我回忆一下上个月周末那次聊天" }],
  "access": { "session_id": "chat-20261112-01", "purpose": "回答用户的问题" }
}
```

样例：[context-query.json](examples/requests/context-query.json)

```json
{
  "recipe": "default",
  "memory_types": ["life_timeline"],
  "time_range": { "from": "2026-11-04T00:00:00+08:00", "to": "2026-11-11T00:00:00+08:00" },
  "access": { "session_id": "chat-20261111-01", "purpose": "回答前带上用户最近的经历" }
}
```

**响应**：[部分返回](#15-读取响应)。[ContextPackage](data-model.md#contextpackage) 的字段，再加：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `complete` | `boolean` | 是 | `false` 表示有记忆需要确认 |
| `withheld` | [Withheld](data-model.md#withheld)`[]` | 是 | 需要确认的记忆，按配料表里需要确认的类分组 |

样例：11 月 10 日的叙事能读；11 月 9 日的叙事用到了手表的血压数据（`once`），需要确认（[context-query.json](examples/responses/context-query.json)）：

```json
{
  "recipe": "default",
  "sections": [{
    "memory_type": "life_timeline",
    "complete": false,
    "memories": [{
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
    }]
  }],
  "generated_at": "2026-11-11T09:00:00+08:00",
  "complete": false,
  "withheld": [{
    "kind": "event", "subtype": "health.blood_pressure", "owner_app_id": "watch", "owner_app_name": "手表",
    "count": 3, "by_visibility": { "once": 3 },
    "time_range": ["2026-11-09T15:00:00+08:00", "2026-11-10T06:00:00+08:00"],
    "items": [{ "item_id": "itm_610", "occurred_at": "2026-11-10T06:00:00+08:00" }],
    "ticket": "tk_31"
  }]
}
```

**错误**：`recipe` 在 Profile 里没有、也不是 `default` 返回 400 `invalid_request`；`memory_types` 里有不认识的类型返回 400；`time_range` 的时间不带时区、格式不对，或 `from` 不早于 `to` 返回 400。

**规则**

| 项 | 规则 |
|---|---|
| 用哪些类型 | 请求的 `memory_types` → 组合规则的 `memory_types` → 全部记忆类型，取第一个有值的；顺序就是 `sections` 的顺序 |
| 组装 | 每种类型一组，最多这一类的 `limit` 条（组合规则的 `types` 里没配就用默认值）；没有内容也返回空组。组内顺序：不带 `query` 时按该类型的顺序（人生叙事按时间从早到晚）；带 `query` 时按相关度从高到低 |
| 相关度 | 带 `query` 时每条记忆带 `score`（0–1，只用于排序，不同请求之间不可比）；精排不可用时按各类型召回的顺序，不带 `score` |
| 延迟 | 不带 `query`：几十到一两百毫秒。带 `query`：要调模型，典型 2–4 秒，最长约 12 秒 `【初值】`；理解问题、语义检索、精排任何一步超时或失败都退回更简单的做法（按组合规则的默认参数、按时间读），结果仍然完整、权限照常 |
| 分页 | 没有分页：要更多就调大 `limit` 或缩小时间范围 |

### `POST /v1/memories:flush`
异步强制追平刷新指定类型的记忆生产：当客户端刚写完转写/对话、不想等待默认静默与防抖延迟时调用。
- 若该用户当前素材已全部闭合、指定 `memory_types` 的消费游标已追平最新段且无待构建脏单元，则**不重复生产**，直接返回 `status: "done"` 与 `already_up_to_date: true`（0 次模型调用）；
- 若存在未闭合尾部缓冲或滞后游标，则投递后台协调任务立即闭合切段、追平前置提取/归事件游标并生成最新记忆与向量索引，返回 `status: "running"` 与 `flush_id`。

**认证**：令牌或 AK/SK（`items:write` 或 `memories:read`），带用户。审计 `memories.flush`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `memory_types` | `string[]` | 否 | 要刷新的记忆类型枚举（如 `["social_graph"]`、`["life_timeline"]`）；不传或空数组默认刷新全部已启用记忆类型 |

```json
{ "memory_types": ["social_graph"] }
```

**响应**（HTTP 202）：`MemoryFlushOut`（字段同 `GET /v1/memories/flushes/{flush_id}`）。

### `GET /v1/memories/flushes/{flush_id}`
查询异步强制刷新的进度与产出结果。

**认证**：令牌或 AK/SK（`items:write` 或 `memories:read`），带用户（跨用户访问返回 404）。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `flush_id` | `string` | 是 | 刷新单号 `fls_...` |
| `status` | `enum` | 是 | `running` / `done` / `failed` |
| `already_up_to_date` | `boolean` | 是 | 触发时是否原本就已是最新进度（无需生产） |
| `memory_types` | `string[]` | 是 | 本次刷新的记忆类型列表 |
| `stage` | `enum` | 是 | `queued` / `segmenting` / `extracting` / `building` / `indexing` / `done` / `failed` |
| `progress` | `object` | 是 | `{ "target_revision": int, "closed_segments": int, "built_units": { "<memory_type>": string[] } }` |
| `error` | `string` | 否 | `failed` 时的错误信息 |
| `created_at`、`updated_at` | `time` | 是 | 创建时间与最后状态更新时间 |

```json
{
  "flush_id": "fls_1001", "status": "done", "already_up_to_date": false,
  "memory_types": ["social_graph"], "stage": "done",
  "progress": { "target_revision": 12, "closed_segments": 1, "built_units": { "social_graph": ["person:p_9"] } },
  "error": null, "created_at": "2026-12-04T15:30:00+08:00", "updated_at": "2026-12-04T15:30:18+08:00"
}
```
| 权限 | 每条记忆各自按配料表判断，组合规则不影响权限。`withheld` 不按记忆类型分组，按需要确认的数据类别分组；一条记忆有几类需要确认时，在每一组里都计入。某一类有记忆被挡住时，这一类的 `complete` 为 `false` |
| 新鲜度 | 包是读取时现组装的，不缓存；新素材进来后，叙事有短暂的生成延迟（[规则](concepts.md#69-什么时候生成)） |
| Segment | `include_segments` 为 `true` 时，`segments` 只含读取方能读的；读不到的 Segment 不单独进 `withheld`（它们对应的记忆已经在里面） |

---

## 8. 人物

社交图谱里的人物和关系（[规则](concepts.md#8-社交图谱以用户为中心的人物)），所有接口以 `/v1/person` 开头。用户本人可以用 `me` 代替 `person_id`。

**服务只自动建用户本人**（和人机对话里的 agent）：其他人物都由调用方注册、身份比对或用户订正时建，服务不会从转写里自己建人（[规则](concepts.md#83-人物从哪来)）。

**用户本人不用注册**：每个 `(账号域, user_id)` 第一次出现时，服务自动创建他的 `user` 人物（只有代号）。产品在引导页用 `PATCH /v1/person/me` 补名字、`POST /v1/person/me/samples` 补照片和声音即可，同一账号域的多个 app 补全的是同一条记录。

| 场景 | 接口 |
|---|---|
| 注册一个人：名字、描述 + 照片、声音 | [`POST /v1/person`](#post-v1person) |
| 列表 / 图谱展示 | [`GET /v1/person/list`](#get-v1personlist)、[`GET /v1/person/graph`](#get-v1persongraph) |
| 查看、修改、删除一个人 | [`GET`](#get-v1personperson_id)、[`PATCH`](#patch-v1personperson_id)、[`DELETE /v1/person/{person_id}`](#delete-v1personperson_id) |
| 补充、查询、删除样本 | [`POST /v1/person/{person_id}/samples`](#post-v1personperson_idsamples)、[`GET …/samples`](#get-v1personperson_idsamples)、[`DELETE …/samples/{sample_id}`](#delete-v1personperson_idsamplessample_id) |
| 两个人物其实是同一个人 | [`POST /v1/person/{person_id}:merge`](#post-v1personperson_idmerge) |
| 增删改关系 | [`POST /v1/person/relations`](#post-v1personrelations)、[`PATCH`](#patch-v1personrelationsrelation_id)、[`DELETE /v1/person/relations/{relation_id}`](#delete-v1personrelationsrelation_id) |
| “这段是张三说的”“这几句其实是另一个人” | [`POST /v1/person/attributions:assign`](#post-v1personattributionsassign) |
| 代号换成现在的名字 | [`POST /v1/person:resolve`](#post-v1personresolve) |
| 这些说话人分别是谁 | [`POST /v1/person:identify`](#post-v1personidentify) → [`GET …/identifications/{id}`](#get-v1personidentificationsidentification_id) |

**谁能调用**：账号域内的 app 都能读、能改这个用户的社交图谱，谁能操作由调用方自己控制（[规则](concepts.md#86-谁能读写)）。每次修改都写审计，并产生 `person.*`、`relation.*`、`attribution.updated` 变更。

**样本的写法**（[PersonSample](data-model.md#personsample)）：上传的照片、录音用 `ref`；从已有原文里截一段用 `from`。

```json
[
  { "modality": "face", "ref": { "blob_id": "blob_face_1" } },
  { "modality": "voice", "from": { "item_id": "itm_701", "locator": { "time_ms": [12000, 18000] } } }
]
```

### `POST /v1/person`
注册一个人物：名字、描述、关系，加上照片、声音等样本，任意组合都行，这些都是识别他的证据。来源默认记为 `user`；当外部转写/声纹服务自动登记尚未确认身份的未知说话人样本簇（无姓名与描述、仅带样本，或显式传 `source: "imported"`）时，来源记为 `imported`。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.create`，产生 `person.created` 变更。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_type` | `enum` | 否 | `human`（默认）/ `agent`。`user` 每个用户只有一个，由服务创建，不能再建 |
| `source` | `enum` | 否 | `user` / `imported`。不传时：给了名字或描述记为 `user`，仅给样本未给名字与描述记为 `imported` |
| `name` | `string` | 否 | 名字 |
| `aliases` | `string[]` | 否 | 别名、称呼 |
| `spoken_names` | `string[]` | 否 | 名字常被听成的写法、英文名，如 `["Owen", "欧雯"]`：按读音认人时一起比（[规则](concepts.md#84-认错的防护宁可不认也不认错)） |
| `description` | `string` | 否 | 描述 |
| `relation_to_user` | `string` | 否 | 和用户的关系，如“同事” |
| `appearance` | `string` | 否 | 外貌，最多 1000 字；用户写了的，服务不再从样本改写 |
| `voice_traits` | `string` | 否 | 声音特点，最多 1000 字；同上 |
| `profile` | `object` | 否 | 画像的上层几项：项 → 一段话，可写的项见 [PersonProfile](data-model.md#personprofile)（`signs` 只由服务写）。写了的项锁定，服务不再覆盖 |
| `samples` | `SampleInput[]` | 否 | 照片、声音、形体样本，最多 20 个 `【初值】` |

名字、描述、样本至少给一样。

**SampleInput**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `modality` | `enum` | 是 | `voice` / `face` / `body` |
| `ref` | [FileRef](data-model.md#fileref) | 条件 | 上传好的文件，只能用 `blob_id`；和 `from` 二选一 |
| `from` | `SampleFrom` | 条件 | 从已有原文截取：`{ "item_id": string, "locator": Locator }`；和 `ref` 二选一 |

```json
{
  "name": "张三", "aliases": ["三哥"], "description": "A 项目的产品经理", "relation_to_user": "同事",
  "samples": [
    { "modality": "face", "ref": { "blob_id": "blob_face_1" } },
    { "modality": "voice", "ref": { "blob_id": "blob_voice_1" } }
  ]
}
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person` | [Person](data-model.md#person) | 是 | 创建的人物 |
| `samples` | [PersonSample](data-model.md#personsample)`[]` | 是 | 每个样本的质量检测结果，顺序和请求一致 |

```json
{
  "person": {
    "person_id": "p_9", "person_type": "human", "name": "张三", "aliases": ["三哥"],
    "description": "A 项目的产品经理", "relation_to_user": "同事", "source": "user",
    "samples": { "voice": 1, "face": 1, "body": 0 }, "appearance_count": 0,
    "created_at": "2026-11-08T18:00:00+08:00", "updated_at": "2026-11-08T18:00:00+08:00"
  },
  "samples": [
    { "sample_id": "smp_1", "modality": "face", "ref": { "blob_id": "blob_face_1" }, "quality": 0.92, "usable": true, "created_at": "2026-11-08T18:00:00+08:00" },
    { "sample_id": "smp_2", "modality": "voice", "ref": { "blob_id": "blob_voice_1" }, "quality": 0.41, "usable": false, "reason": "太短，至少要 3 秒", "created_at": "2026-11-08T18:00:00+08:00" }
  ]
}
```

**错误**：名字、描述、样本都没给，或 `person_type` 为 `user`，返回 400；`profile` 里有没登记的项、不适用于这类人物的项（如给用户本人写 `with_user`）或 `signs` 返回 400；样本的 `ref`、`from` 都给或都没给返回 400；文件不存在或未上传完成返回 422 `schema_invalid`；文件属于别的用户返回 403；某种样本超过 10 个 `【初值】` 返回 409。

**规则**：创建时已经有同名的人物**不会同步强行合并**，同名不等于同一个人；客户端引导用户认领未知说话人时若直接选中已有角色，推荐直接调用 [`:merge`](#post-v1personperson_idmerge)。若用户通过 `PATCH /v1/person/{person_id}` 将未知样本簇补标为某个名字，而图谱中已有对话提取出的同名角色（或唯一无冲突角色），后台 `social_graph.tidy` 任务会结合声纹样本与同场对话共现证据自动合流。质量不合格的样本也会保存，但不作为锚点（`usable: false`），产品可以据此提示用户重录。

### `GET /v1/person/list`
人物列表，用于列表页、选择器。

**认证**：令牌或 AK/SK（`persons:read`），带用户。

**参数**（都可选）

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_type` | `string` | 否 | 逗号分隔：`user`、`human`、`agent` |
| `source` | `string` | 否 | 逗号分隔：`user`、`imported`、`inferred`；如只看待确认的，传 `inferred` |
| `q` | `string` | 否 | 按名字、别名、描述模糊匹配；名字也按读音匹配（`q=鸥文` 能找到“欧文”）|
| `limit`、`cursor` | `integer`、`string` | 否 | [分页参数](#16-分页)，按 `appearance_count` 从多到少 |

```
GET /v1/person/list?person_type=human&source=inferred
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `persons` | [Person](data-model.md#person)`[]` | 是 | 人物 |
| `next_cursor` | `string` | 是 | 下一页游标，没有下一页时为 `null` |

```json
{
  "persons": [
    { "person_id": "p_4", "person_type": "human", "aliases": [], "source": "inferred", "confidence": 0.55,
      "samples": { "voice": 0, "face": 0, "body": 0 }, "appearance_count": 5,
      "created_at": "2026-11-05T10:00:00+08:00", "updated_at": "2026-11-07T17:00:00+08:00" }
  ],
  "next_cursor": null
}
```

样例里 `p_4` 是[身份比对](#post-v1personidentify)时认不出、新建的人，调用方把他的代号写进了 5 段录音的转写，还不知道是谁，所以没有 `name`。

### `GET /v1/person/graph`
以用户为中心的人物图谱：节点是人物，边是关系，用于可视化。

**认证**：令牌或 AK/SK（`persons:read`），带用户。

**参数**（都可选）

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `center` | `string` | 否 | 从哪个人物展开，默认 `me` |
| `depth` | `integer` | 否 | 展开几层，`1`（默认）或 `2` |
| `include_inferred` | `boolean` | 否 | 是否包含服务判断、还没确认的人物和关系，默认 `true` |
| `min_confidence` | `number` | 否 | 只要置信度不低于它的推断结果，默认 `0` |

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `nodes` | [Person](data-model.md#person)`[]` | 是 | 人物，包含 `center` |
| `edges` | [Relation](data-model.md#relation)`[]` | 是 | 节点之间的关系 |

```json
{
  "nodes": [
    { "person_id": "p_1", "person_type": "user", "name": "我", "aliases": [], "source": "user",
      "samples": { "voice": 1, "face": 0, "body": 0 }, "appearance_count": 40,
      "created_at": "2026-10-01T08:00:00+08:00", "updated_at": "2026-11-01T08:00:00+08:00" },
    { "person_id": "p_3", "person_type": "human", "name": "张三", "aliases": ["三哥"], "source": "user",
      "samples": { "voice": 1, "face": 1, "body": 0 }, "appearance_count": 12,
      "created_at": "2026-11-01T16:00:00+08:00", "updated_at": "2026-11-07T18:00:00+08:00" }
  ],
  "edges": [
    { "relation_id": "rel_1", "from_person_id": "p_1", "to_person_id": "p_3", "type": "同事",
      "source": "inferred", "confidence": 0.81, "created_at": "2026-11-02T08:00:00+08:00" }
  ]
}
```

### `GET /v1/person/{person_id}`
读一个人物的完整信息：内容、样本、和他直接相关的关系。

**认证**：令牌或 AK/SK（`persons:read`），带用户。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person` | [Person](data-model.md#person) | 是 | 人物 |
| `samples` | [PersonSample](data-model.md#personsample)`[]` | 是 | 样本 |
| `relations` | [Relation](data-model.md#relation)`[]` | 是 | 一端是这个人物的关系 |

```json
{
  "person": { "person_id": "p_3", "person_type": "human", "name": "张三", "aliases": ["三哥"], "source": "user",
              "samples": { "voice": 1, "face": 1, "body": 0 }, "appearance_count": 12,
              "created_at": "2026-11-01T16:00:00+08:00", "updated_at": "2026-11-07T18:00:00+08:00" },
  "samples": [{ "sample_id": "smp_1", "modality": "face", "ref": { "blob_id": "blob_face_1" }, "quality": 0.92,
                "usable": true, "created_at": "2026-11-01T16:00:00+08:00" }],
  "relations": []
}
```

**错误**：不存在返回 404。被合并掉的人物返回 404，`details.merged_into` 给出保留的人物，调用方改用它。

`person.profile` 就是这个人最新一版的人生快照（[PersonProfile](data-model.md#personprofile)）；`person.interpretation` 是画像的第二层（解读）的当前一份：每一项各自最近一次写出内容的那一版（[PersonInterpretation](data-model.md#personinterpretation)），只有这个接口返回。`me` 可以代替本人的 `person_id`。

### `GET /v1/person/{person_id}/snapshots`
一个人的人生快照有哪些版本：每人每天一版（同一天多次更新只留最后一版），不带正文。**认证**：令牌或 AK/SK（`persons:read`），带用户。

查询参数：`from`、`to`（`YYYY-MM-DD`，含两端）、`limit`（默认 50，最大 200）、`cursor`。

**响应**：`person_id`；`versions`：每项 `{ "as_of", "mode", "trigger": { "memory_type", "unit" }, "changed": [项], "created_at" }`，按日期从早到晚；`next_cursor`。

**错误**：人物不存在返回 404；`cursor` 无效返回 400。

### `POST /v1/person/snapshots:list`
批量取人生快照（含历史版本，带正文）。**认证**：令牌或 AK/SK（`persons:read`），带用户。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_ids` | `string[]` | 否 | 1–100 个，`me` 是本人；不传 = 这个用户的全部人物 |
| `from_day`、`to_day` | `string` | 否 | `YYYY-MM-DD`，只要这段日期里的版本 |
| `latest_only` | `boolean` | 否 | 每人只要（范围内）最新的一版 |
| `limit`、`cursor` | | 否 | 默认 20、最大 100 |

**响应**：`snapshots`：每项 `{ "person_id", "as_of", "profile": PersonProfile, "interpretation"?: PersonInterpretation, "created_at" }`，按人、日期排；`interpretation` 是这一天写出的解读（[PersonInterpretation](data-model.md#personinterpretation)），只有当天写成的项，那天一项都没写出就不返回（往期的人生来信从这里取，每封只出现在写成的那一天）；`next_cursor`。

**错误**：日期格式不对、`limit` 超出范围、`cursor` 无效返回 400；指定的人物不存在返回 404。

### `PATCH /v1/person/{person_id}`
修改人物，只传要改的字段。用户在产品里改过或确认过的人物，来源变为 `user`，之后服务的自动判断不会再改它。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.update`，产生 `person.updated` 变更。

**请求**（都可选）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `name` | `string` | 否 | 名字 |
| `aliases` | `string[]` | 否 | 整体替换 |
| `spoken_names` | `string[]` | 否 | 整体替换 |
| `description` | `string` | 否 | 描述 |
| `relation_to_user` | `string` | 否 | 和用户的关系 |
| `appearance` | `string` | 否 | 外貌；给 `null` 清空，交还给服务从样本写 |
| `voice_traits` | `string` | 否 | 声音特点；给 `null` 清空 |
| `profile` | `object` | 否 | 画像的上层几项局部更新：给了的项改并锁定；值为 `null` 的项清空并解锁（交还给服务）；没给的不动（[规则](concepts.md#87-人物画像)）。`signs` 不能写 |
| `person_type` | `enum` | 否 | `human` / `agent`；用户本人不能改类型 |
| `confirm` | `boolean` | 否 | `true`：不改内容，只确认服务判断的这个人物是对的，来源变为 `user` |

```json
{ "name": "李四", "relation_to_user": "朋友" }
```

**响应**：修改后的 [Person](data-model.md#person)。

**错误**：`profile` 里有没登记或不适用的项、或 `signs` 返回 400，整个请求不生效（名字等其它字段也不会被改）；改用户本人的类型、把别人改成 `user` 返回 400；画像正被并发修改返回 409，重试即可。

**规则**：所有引用这个人物的转写、记忆，下次读取时自动显示新内容，不用重新处理。

### `DELETE /v1/person/{person_id}`
删除人物。引用它的地方变成“某人”，相关的事实保留；样本一并删除。用户本人不能删。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.delete`，产生 `person.deleted` 变更。

**响应**：`data` 为 `null`。

**错误**：删除 `me` 返回 400；不存在返回 404。

### `POST /v1/person/{person_id}/samples`
给人物补充样本：再传一张照片、一段声音，或者从已有原文里截一段。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.samples`，产生 `person.updated` 变更。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `samples` | `SampleInput[]` | 是 | 同 [`POST /v1/person`](#post-v1person) |

```json
{ "samples": [{ "modality": "voice", "from": { "item_id": "itm_701", "locator": { "time_ms": [12000, 18000] } } }] }
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `samples` | [PersonSample](data-model.md#personsample)`[]` | 是 | 每个样本一条，顺序和请求一致；已经注册过的文件返回原来那条 |

**规则**

| 项 | 规则 |
|---|---|
| 幂等 | 同一个人物、同一种模态、同一个文件（`ref.blob_id`）重复注册，返回原来那条样本，不会多出一条；重试安全。从原文截取的（`from`）不去重 |
| 换一份样本 | 没有“替换”：先注册新的，成功后再[删除](#delete-v1personperson_idsamplessample_id)旧的，中途失败时旧的还在。`sample_id` 不变、不复用，可以当这份样本的版本号 |
| 质量 | 上传的声音文件（`ref`）服务不检查音频内容：时长够不够、清不清楚、是不是只有一个人在说话由调用方保证。返回的 `quality`、`usable` 只反映文件能不能用（不存在、是空文件时不合格）|
| 截取 | 从原文截取的声音样本，等于告诉服务“这段是他说的”，效果同时包含一次 [`attributions:assign`](#post-v1personattributionsassign) |

### `GET /v1/person/{person_id}/samples`
列出一个人物的样本，上传的文件带临时下载地址。典型用法：调用方每次转写前取用户本人的声音样本（`/v1/person/me/samples?modality=voice`），交给自己的 ASR 比对哪些话是本人说的。

**认证**：令牌或 AK/SK（`persons:read`），带用户。审计 `persons.samples`。

**参数**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `modality` | `string` | 否 | 逗号分隔：`voice`、`face`、`body`；不传返回全部 |

```
GET /v1/person/me/samples?modality=voice
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `samples` | [PersonSample](data-model.md#personsample)`[]` | 是 | 这个人物的锚点样本（注册或确认过的），按添加时间从早到晚；没有时是空数组。上传的文件（有 `ref.blob_id`）另带 `download` |

```json
{
  "samples": [
    { "sample_id": "smp_7c1e", "modality": "voice", "kind": "anchor", "ref": { "blob_id": "blob_31" },
      "quality": 0.9, "usable": true, "created_at": "2026-11-16T10:00:00+08:00",
      "download": { "url": "https://oss.example.com/…?signature=…", "expires_at": "2026-11-16T12:00:00+08:00",
                    "bucket": "kristal-files", "object_key": "blobs/blob_31" } }
  ]
}
```

**错误**：人物不存在返回 404。

**规则**

| 项 | 规则 |
|---|---|
| 只有锚点 | 身份比对时留下的观察样本（`kind: observed`）只给服务自己比对用，不在这里返回；要看全部样本用[读一个人物](#get-v1personperson_id) |
| 下载地址 | 有效期 1 小时 `【初值】`，过期后重新调用本接口。从原文截取的样本（`from`）没有 `download` |
| 多条 | 一个人物每种模态最多 10 个锚点 `【初值】`。只需要一份时由调用方约定（如只保留一条，或取 `created_at` 最新的）|
| 文件被删 | [登记](#post-v1blobsregister)的文件归调用方管：调用方删了对象，下载地址会取不到内容，样本记录还在，需要调用方删掉这条样本 |

### `POST /v1/person/samples:list`
批量取锚点样本，带临时下载地址。典型用法：调用方提前注册好用户本人和周围固定角色的声纹，每次转写前一次取回全部声纹交给自己的 ASR，
ASR 把每个说话人对上人物后，写转写时在 `sender.person_id` 里带上人物 ID（[Sender](data-model.md#sender)）。

**认证**：令牌或 AK/SK（`persons:read`），带用户。审计 `persons.samples`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_ids` | `string[]` | 否 | 1–100 个，`me` 是本人。不传 = 这个用户下有这类样本的全部人物（按 `offset` / `page_size` 分页，本人在前） |
| `modality` | `string[]` | 否 | `voice` / `face` / `body`，不传返回全部 |
| `offset` | `integer` | 否 | 跳过前多少个人物，默认 0 |
| `page_size` | `integer` | 否 | 每页返回多少个人物（1–200），默认 50 |

```json
{ "modality": ["voice"], "offset": 0, "page_size": 50 }
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `persons` | `object[]` | 是 | 每个人物 `{ "person_id", "person_type", "name"?, "relation_to_user"?, "samples": PersonSample[] }`；指定 `person_ids` 时按请求顺序，没有样本的给空数组 |
| `total` | `integer` | 是 | 符合条件的人物总数 |
| `next_offset` | `integer` | 否 | 下一页的 `offset`；没有更多人物时不返回 |

```json
{ "persons": [
  { "person_id": "p_1", "person_type": "user", "samples": [
      { "sample_id": "smp_7c1e", "modality": "voice", "kind": "anchor", "ref": { "blob_id": "blob_31" }, "quality": 0.9, "usable": true,
        "created_at": "2026-11-16T10:00:00+08:00", "download": { "url": "https://…", "expires_at": "2026-11-16T11:00:00+08:00", "bucket": "kristal-files", "object_key": "blobs/blob_31" } } ] },
  { "person_id": "p_9", "person_type": "human", "name": "老周", "relation_to_user": "朋友", "samples": [ { "sample_id": "smp_8a02", "…": "同上" } ] }
], "total": 2 }
```

**错误**：指定的人物不存在返回 404；`modality` 取值不对、`person_ids` 超过 100 个返回 400。只返回锚点样本，规则同[列出样本](#get-v1personperson_idsamples)。

### `DELETE /v1/person/{person_id}/samples/{sample_id}`
删除一条样本和它形成的识别锚点。已有的归属保留。只删服务这边的样本记录，不删文件：[登记](#post-v1blobsregister)的对象归调用方管。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.samples`，产生 `person.updated` 变更。

**响应**：`data` 为 `null`。

**错误**：样本不存在（或已经删过）返回 404。

### `POST /v1/person/{person_id}:merge`
把 `{person_id}` 合并进另一个人物：两个人物其实是同一个人。保留 `into_person_id`；`{person_id}` 的样本、关系、归属都转过去，它本身变成指向保留人物的重定向。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.merge`，产生 `person.merged` 变更。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `into_person_id` | `string` | 是 | 保留的人物，可以是 `me` |

```json
{ "into_person_id": "p_3" }
```

**响应**：合并后保留的 [Person](data-model.md#person)。名字、描述以保留的人物为准，别名合并。

**错误**：合并进自己返回 400；把 `me` 合并进别人返回 400（反过来可以）。

### `POST /v1/person/relations`
新增一条关系。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.relations`，产生 `relation.updated` 变更。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `from_person_id` | `string` | 是 | 关系的一方，可以是 `me` |
| `to_person_id` | `string` | 是 | 关系的另一方 |
| `type` | `string` | 是 | 关系，按 `from` 看 `to` 的角度写，如 `from` 是 `me`、`type` 是“上级”，表示 `to` 是用户的上级 |
| `description` | `string` | 否 | 补充说明 |

```json
{ "from_person_id": "me", "to_person_id": "p_3", "type": "上级" }
```

**响应**：[Relation](data-model.md#relation)，来源为 `user`。同一对人物、同一个 `type` 已有服务推断的关系时，直接确认那一条。

### `PATCH /v1/person/relations/{relation_id}`
修改关系的 `type`、`description`，来源变为 `user`。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.relations`，产生 `relation.updated` 变更。

**请求**（都可选）：`type`（`string`）、`description`（`string`）。

**响应**：修改后的 [Relation](data-model.md#relation)。

### `DELETE /v1/person/relations/{relation_id}`
删除关系。服务之后不会再推断出同一条关系。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.relations`，产生 `relation.deleted` 变更。

**响应**：`data` 为 `null`。

### `POST /v1/person/attributions:assign`
订正归属：“这段是张三说的”“不是张三，是李四”“这是个新的人”“这两个人其实是一个人”。增、删、合并、分离都统一成
**把一组话改给一个人**：先选“哪些话”，再说“改给谁”（[规则](concepts.md#85-订正和它对历史的影响)）。
只重写“当时写错了”的内容：说话人真的变了的段重新生成，叙事随之更新，其余原样保留。

**认证**：令牌或 AK/SK（`persons:write`），带用户。审计 `persons.assign`，对受影响的每条原文产生 `attribution.updated` 变更。

**请求**：选哪些话，三选一；改给谁，二选一。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `item_id` | `string` | 条件 | 哪条原文：按位置、按说话人选时必填 |
| `locator` / `locators` | [Locator](data-model.md#locator) / `Locator[]` | 条件 | 选这几处，如 `{ "time_ms": [12000, 18000] }`、`{ "message_id": "m3" }`；`locators` 最多 500 个 |
| `cluster` | `string` | 条件 | 选这条原文里调用方的这个说话人（`sender.id`，如 `spk1`）的全部话，包括写入时没有归属的 |
| `from_person_id` | `string` | 条件 | 选这个人物的全部话，跨原文（合并进他的代号一起算）|
| `role` | `enum` | 否 | 订正哪种归属：`speaker`（默认）/ `mentioned` / `present` |
| `person_id` | `string` | 条件 | 改给已有人物，可以是 `me`；和 `new_person` 二选一 |
| `new_person` | `object` | 条件 | 改给一个新的人：字段同 [`POST /v1/person`](#post-v1person) 的请求，服务先创建再归属 |
| `scope` | `enum` | 否 | 按位置选时：`cluster`（默认）同一说话人簇（同一个 `sender.id`）的所有片段一起改 / `segment` 只改选中的这几处。选中的话没有 `sender.id`（“其他人”）时只改选中的这几处 |
| `as_sample` | `boolean` | 否 | 默认 `true`：选中的一段说话超过 3 秒 `【初值】` 时，同时作为这个人物的声音样本 |

```json
{ "item_id": "itm_701", "locators": [{ "time_ms": [12000, 18000] }], "scope": "segment", "person_id": "p_4" }
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person` | [Person](data-model.md#person) | 是 | 改给的人物 |
| `updated_count` | `integer` | 是 | 改了多少处归属 |
| `item_ids` | `string[]` | 是 | 归属变了的原文 |
| `rewrite_item_ids` | `string[]` | 是 | 要重新生成的原文（说话人真的变了的；改的是“提到”“在场”时为空）|
| `sample` | [PersonSample](data-model.md#personsample) | 条件 | `as_sample` 为 `true` 且这一段合格时有 |

```json
{
  "person": { "person_id": "p_4", "person_type": "human", "name": "李四", "aliases": [], "source": "user",
              "samples": { "voice": 2, "face": 0, "body": 0 }, "appearance_count": 9,
              "created_at": "2026-11-01T16:00:00+08:00", "updated_at": "2026-11-08T18:05:00+08:00" },
  "updated_count": 1, "item_ids": ["itm_701"], "rewrite_item_ids": ["itm_701"],
  "sample": { "sample_id": "smp_7", "modality": "voice", "kind": "anchor",
              "from": { "item_id": "itm_701", "locator": { "time_ms": [12000, 18000] } },
              "quality": 0.88, "usable": true, "created_at": "2026-11-08T18:05:00+08:00" }
}
```

**错误**：选择方式不是三选一、`person_id` 和 `new_person` 都给或都没给返回 400；选中的位置在这条原文里找不到返回 422
`schema_invalid`；人物不存在返回 404；把一个人的话改给他自己返回 400。

**规则**：
- 写入时没有身份的话（“其他人”）没有归属，同样可以选出来改给一个人：按位置、按 `cluster` 都行。
- 用户订正过的归属，之后的写入（同一条原文覆盖写入、业务方重写转写）不会覆盖；那句话在新版本里没了，订正随之作废。
- 回刷按原文防抖：2 分钟 `【初值】` 内对同一条原文的多次订正只重新生成一次。
- 改给的人物是被合并掉的，等于把他“复活”（分离错误的合并）。

### `POST /v1/person:resolve`
代号换名字：业务方拿到的代号（转写里、叙事的配角里）在展示前换成用户当前看到的名字。合并过的代号给保留的人；
删除的、身份未确认的不给名字；不是这个用户的代号是 `unknown`。

**认证**：令牌或 AK/SK（`persons:read`），带用户。

**请求**：`person_ids`：`string[]`，1–200 个，可以有 `me`。

**响应**：`persons`：代号 → `{ person_id, name?, person_type?, confirmed, status }`。`person_id` 是合并后保留的代号；
`status` 为 `active` / `merged`（请求的代号已被合并，`person_id` 是保留的那个）/ `deleted` / `unknown`。
样例：[person-resolve.json](examples/responses/person-resolve.json)

```json
{ "persons": {
  "p_3": { "person_id": "p_3", "name": "张三", "person_type": "human", "confirmed": true, "status": "active" },
  "p_9": { "person_id": "p_3", "name": "张三", "person_type": "human", "confirmed": true, "status": "merged" },
  "p_x": { "person_id": "p_x", "confirmed": false, "status": "unknown" }
} }
```

### 身份比对

业务方写入前要知道“spk1 是谁”（[0.8](#08-录音到人生叙事)）：拿每个说话人（每张脸、每个人）的代表片段来比对，换回人物代号，
再把 `person_id` 写进转写。比对是**异步**的：提交返回一张比对单，结果按单取。
比对认不出时新建的人在[人物列表](#get-v1personlist)里是 `source=inferred`、没有名字，由产品挑时机请用户确认（`PATCH` 改名或 `confirm`、`:merge`、`attributions:assign`）。

#### `POST /v1/person:identify`
身份比对：每个待识别的对象给几段代表片段，可以附上整段素材（录音、照片、视频和转写）让服务看上下文——
谁叫谁“张总”、谁在汇报。服务截出片段，连同用户已认识的人的样本一起比对（[规则](concepts.md#84-认错的防护宁可不认也不认错)）。

**认证**：令牌或 AK/SK（`persons:write`，认不出时会新建人物），带用户。审计 `persons.identify`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `modality` | `enum` | 条件 | `voice` / `face` / `body`：每段样本都自带 `modality` 时可以不填 |
| `subjects` | [IdentifySubject](data-model.md#identifysubject)`[]` | 是 | 待识别的对象，最多 20 个 `【初值】` |
| `material` | `object` | 否 | 整段素材：`ref`（[FileRef](data-model.md#fileref)，音视频取前 5 分钟 `【初值】`）、`transcript`（同录音原文的 `payload.transcript`，说话人写 `subjects` 的 `key`）、`caption` 一句说明 |
| `create_unknown` | `boolean` | 否 | 默认 `true`：认不出的新建一个未知人物（`inferred`），返回它的代号；`false` 时认不出返回 `unknown` |
| `thread_id` | `string` | 否 | 场景：同一段录音、视频拆成的多个文件给同一个 `thread_id`（和写原文时的一致）。这个场景里已经认出来的 `key` 直接沿用，只比新出现的，见下文 |
| `mode` | `enum` | 否 | `incremental`（默认）/ `full`：带 `thread_id` 时也全部重新比对，并用新结果更新场景 |

样例：[person-identify.json](examples/requests/person-identify.json)

```json
{
  "modality": "voice",
  "material": { "ref": { "blob_id": "blob_31" }, "transcript": { "segments": [
    { "time_ms": [12000, 18000], "sender": { "id": "spk1" }, "text": "大家好，今天把检索方案定下来" } ] } },
  "subjects": [
    { "key": "spk1", "samples": [{ "ref": { "blob_id": "blob_31" }, "range_ms": [12000, 18000] }], "hint": { "name": "张总" } },
    { "key": "spk2", "samples": [{ "ref": { "blob_id": "blob_31" }, "range_ms": [30000, 36000] }], "hint": { "role": "user" } }
  ]
}
```

**同一个场景只认一次**：两小时的录音切成 24 个 5 分钟的文件，调用方保证文件之间同一个 `key` 是同一个人
（文件 1 的 `spk1` 就是文件 2 的 `spk1`），每个文件都带同一个 `thread_id` 来比对。服务记住这个场景里每个 `key` 认成了谁：

| 场景里这个 `key` 上次的结果 | 这次 |
|---|---|
| 认出（`matched`）或新建（`created`）| 直接沿用，不截片段、不调模型，结果带 `reused: true`；新建的那个人这次返回 `matched` |
| 只是候选（`candidate`）或认不出（`unknown`）| 再比一次，最多 3 次 `【初值】`，之后沿用最后一次的结果 |
| 人物后来被合并了 / 被删了 | 跟到保留的那个人 / 重新比对 |
| 用户订正了这个文件里这个 `key` 的归属 | 按订正后的人沿用 |
| 没见过（新出现的说话人）| 正常比对；这个场景里已经认出的人照样在候选里（新的 `key` 可能就是他，见下文），转写里“spk1 是张三”作为上下文交给模型 |

场景按 `(用户, thread_id)` 记，各种模态（声音、人脸、形体）分开记，保留 7 天 `【初值】`。不带 `thread_id` 时和以前一样每次全量比对。
已经沿用的 `key` 如果怀疑认错了，带 `mode: "full"` 重提一次。

**几个 `key` 可以是同一个人**：调用方的说话人分离把一个人拆成了几个（`spk1`、`spk3` 都是张三）时，结果里它们的 `person_id` 相同，
写转写时照填即可。只有把握够（各自都达到 `matched`）才会这样认；只是有点像的那个仍按认不出处理（[规则](concepts.md#84-认错的防护宁可不认也不认错)）。
反过来服务不兜底：一个 `key` 里混了几个人，整个 `key` 只会认成一个人，所以分离宁可多分、不要少分。

**响应**：202，[Identification](data-model.md#identification)（`status: pending`）。服务端没接生产链路时就地比对完，直接返回 `done`。

```json
{ "identification_id": "idn_8f2", "status": "pending",
  "created_at": "2026-11-12T18:00:00+08:00", "updated_at": "2026-11-12T18:00:00+08:00" }
```

**错误**：文件不存在、不是本用户的返回 403 / 422；一段样本既没有 `modality` 请求也没有给返回 400；这个部署没有启用身份比对返回 501 `not_implemented`。
截不出片段（不是音视频、图片，或区间超出文件）的不报错，比对单 `failed` 并写明原因。

#### `GET /v1/person/identifications/{identification_id}`
取比对结果。只有提交它的用户能取，别的用户返回 404。

**认证**：令牌或 AK/SK（`persons:read`），带用户。

**响应**：[Identification](data-model.md#identification)。样例：[person-identification.json](examples/responses/person-identification.json)

```json
{ "identification_id": "idn_8f2", "status": "done", "results": [
  { "key": "spk1", "status": "matched", "person_id": "p_3", "person_type": "human", "name": "张三", "confidence": 0.93, "samples_added": ["smp_41"] },
  { "key": "spk2", "status": "matched", "person_id": "p_1", "person_type": "user", "name": "我", "confidence": 0.99 },
  { "key": "spk3", "status": "created", "person_id": "p_0mwe7x", "person_type": "human", "samples_added": ["smp_42"] }
], "created_at": "2026-11-12T18:00:00+08:00", "updated_at": "2026-11-12T18:00:21+08:00" }
```

**哪个是用户本人**：结果里 `status` 为 `matched`、`person_type` 为 `user` 的那个 `key` 就是用户本人，写转写时他的话写 `role: user`（音频是 `participants[].role`，对话是消息的 `role`），其余写 `participant` 并带上 `person_id`。服务靠用户本人的声音、人脸样本（[`POST /v1/person/me/samples`](#post-v1personperson_idsamples)）认出他；没有样本时由调用方在 `hint.role` 里给线索。

---

## 9. 人生叙事

人生叙事（`life_timeline`，[概念 §6.4](concepts.md#64-人生叙事-life_timeline)）的专属接口：按它自己的结构——年 / 月 / 日三级的时间线——列出、下钻、查看生产状态。每种记忆类型的专属接口都在 `/v1/memories/<memory_type>` 下，协议各不相同（[概念 §6.8](concepts.md#68-上下文包-contextpackage)）。第一版只读：叙事由服务从素材重写，当天有新段闭合后整天重写，没有写入、修改、删除的接口。

返回的每条记忆是 [Memory](data-model.md#memory)，`data` 是 [LifeTimelineData](data-model.md#lifetimelinedata)。读的权限和上下文包相同：每条按配料表判断，需要确认的进 `withheld`，用户批准后用 [`tickets/{ticket_id}:read`](#post-v1ticketsticket_idread) 取回（[规则](concepts.md#65-记忆的权限配料表)）。

**周期 `period`**：用户时区下的日历周期，格式决定层级：`"2026"` 年、`"2026-11"` 月、`"2026-11-09"` 日（同 LifeTimelineData 的 `period`）。

**逐级下钻**：年 → 月 → 日 → Segment → 原文。

```
1. 看全局：:list，levels = ["year"]
2. 看某几个月：年叙事的 data.children[].memory_id（或 beats[].memory_ids）→ :get
3. 看某几天：月叙事的 data.children[].memory_id → :get
4. 看素材：日叙事 → :get，带 "include_segments": true；日的 beats[].segment_ids 指向 segments 里的段
5. 看原文：Segment 的 sources[].item_id → GET /v1/items/{item_id}
```

### `POST /v1/memories/life_timeline:list`
按时间范围和层级列出叙事，游标分页。

**认证**：令牌或 AK/SK（`memories:read`），带用户。审计 `memories.life_timeline.list`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `time_range` | [TimeRange](#post-v1datadelete) | 否 | 只要和这个范围有交集的叙事；不传就是全部 |
| `levels` | `enum[]` | 否 | 要哪几级：`day` / `month` / `year`，默认 `["day"]` |
| `order` | `enum` | 否 | 按开始时间排序：`desc`（默认，最近的在前）/ `asc` |
| `limit` | `integer` | 否 | 每页条数，默认 20，最大 100 `【初值】` |
| `cursor` | `string` | 否 | 上一页返回的 `next_cursor`；翻页时其他条件要和第一页相同 |
| `include_segments` | `boolean` | 否 | 附上这一页记忆用到的、读取方能读的 Segment，默认 `false` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

样例：[life-timeline-list.json](examples/requests/life-timeline-list.json)

```json
{
  "time_range": { "from": "2026-01-01T00:00:00+08:00", "to": "2027-01-01T00:00:00+08:00" },
  "levels": ["month"],
  "order": "asc",
  "limit": 12
}
```

**响应**：[部分返回](#15-读取响应)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `memories` | [Memory](data-model.md#memory)`[]` | 是 | 这一页能读的叙事，按 `order` 排 |
| `segments` | [Segment](data-model.md#segment)`[]` | 条件 | `include_segments` 为 `true` 时有：这一页的记忆引用到的、读取方能读的 Segment，按时间排、去重 |
| `next_cursor` | `string` | 是 | 下一页游标；没有下一页时为 `null` |
| `complete` | `boolean` | 是 | `false` 表示这一页的时间段里有叙事需要确认 |
| `withheld` | [Withheld](data-model.md#withheld)`[]` | 是 | 这一页的时间段里需要确认的叙事 |

样例：[life-timeline-list.json](examples/responses/life-timeline-list.json)

```json
{
  "memories": [
    { "memory_id": "mem_40", "memory_type": "life_timeline", "version": 7, "content": "……",
      "data": { "level": "month", "period": "2026-10", "title": "……", "children": [ { "memory_id": "mem_21", "period": "2026-10-03", "title": "……" } ] },
      "time_range": ["2026-10-03T09:00:00+08:00", "2026-10-30T22:10:00+08:00"], "...": "其余字段同 Memory" }
  ],
  "next_cursor": null,
  "complete": false,
  "withheld": [{ "kind": "event", "subtype": "health.blood_pressure", "owner_app_id": "watch", "owner_app_name": "手表",
                 "count": 3, "by_visibility": { "once": 3 }, "time_range": ["2026-11-09T07:00:00+08:00", "2026-11-09T22:00:00+08:00"],
                 "items": [{ "item_id": "itm_610", "occurred_at": "2026-11-09T22:00:00+08:00" }], "ticket": "tk_31" }]
}
```

**错误**：`time_range` 的时间不带时区、格式不对，或 `from` 不早于 `to`、`levels` 取值不对、`limit` 超出范围、`cursor` 无效（或和这次的条件不匹配）返回 400 `invalid_request`。

**规则**

| 项 | 规则 |
|---|---|
| 范围 | 和 `time_range` 有交集的叙事（叙事的 `time_range` 是它的素材覆盖的时间） |
| 分页 | 游标按开始时间和 `memory_id`，翻页期间新生成的叙事不会让已翻过的页重复或错位 |
| 权限 | 每条按配料表判断；能读的进 `memories`，需要确认的进 `withheld`，对读取方不存在的不出现 |
| `withheld` 按页统计 | 和通用规则不同（[§1.5](#15-读取响应)）：每页只报**这一页时间段内**被挡住的叙事。这一页的时间段从上一页的边界（第一页是范围的一端）到这一页最后一条（最后一页是范围的另一端）；各页不重叠，同一条只在一页里报、只发一次票据，翻到哪页问哪页 |

### `POST /v1/memories/life_timeline:get`
按 ID 或周期取叙事，用于逐级下钻、按日期取。

**认证**：令牌或 AK/SK（`memories:read`），带用户。审计 `memories.life_timeline.get`。

**请求**：`memory_ids`、`periods` 二选一。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `memory_ids` | `string[]` | 条件 | 最多 50 条。下钻时把上一级的 `data.children[].memory_id` 或 `beats[].memory_ids` 直接传进来；变更里的 `memory_id` 也可以 |
| `periods` | `string[]` | 条件 | 最多 50 个，如 `["2026-11-09", "2026-11"]`（[周期](#9-人生叙事)） |
| `include_segments` | `boolean` | 否 | 附上这些记忆用到的、读取方能读的 Segment，默认 `false` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

样例：[life-timeline-get.json](examples/requests/life-timeline-get.json)

```json
{ "periods": ["2026-11-09"], "include_segments": true }
```

**响应**：[部分返回](#15-读取响应)。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `memories` | [Memory](data-model.md#memory)`[]` | 是 | 能读的叙事，按请求里的顺序；没有的、对读取方不存在的不返回（两者不区分） |
| `segments` | [Segment](data-model.md#segment)`[]` | 条件 | `include_segments` 为 `true` 时有，同 `:list` |
| `complete` | `boolean` | 是 | `false` 表示有叙事需要确认 |
| `withheld` | [Withheld](data-model.md#withheld)`[]` | 是 | 需要确认的叙事 |

**错误**：`memory_ids` 和 `periods` 都传或都不传、超过 50 个、周期格式不对返回 400 `invalid_request`。

### `POST /v1/memories/life_timeline:status`
生产状态：某天、某月、某年的叙事写好了没有，还会不会更新。不返回正文，不按读取方的权限过滤（目前接入的 app 都可信）。

**认证**：令牌或 AK/SK（`memories:read`），带用户。不写审计。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `periods` | `string[]` | 是 | 1–50 个[周期](#9-人生叙事) |

```json
{ "periods": ["2026-11-12", "2026-11-11", "2026-11"] }
```

**响应**：`units`：[LifeTimelineStatus](data-model.md#lifetimelinestatus)`[]`，按请求里的顺序。

```json
{
  "units": [
    { "period": "2026-11-12", "level": "day", "state": "pending", "waiting_material": true, "waiting_events": true },
    { "period": "2026-11-11", "level": "day", "state": "ready", "waiting_material": false, "waiting_events": false,
      "memory_id": "mem_31", "version": 3, "updated_at": "2026-11-11T23:40:00+08:00" },
    { "period": "2026-11", "level": "month", "state": "pending",
      "memory_id": "mem_40", "version": 7, "updated_at": "2026-11-11T23:45:00+08:00" }
  ]
}
```

**错误**：`periods` 为空、超过 50 个、格式不对返回 400 `invalid_request`。

**规则**：`pending` 表示有新素材、等着生成或重写（叙事有短暂的防抖，日叙事还要等这天的素材线收完，[规则](concepts.md#69-什么时候生成)）；日叙事更新后，它所在的月、年随之变成 `pending`。


### 9.4 人生事件

人生事件（[概念 §6.4.1](concepts.md#641-人生事件)）是人生叙事内部的一层：用户人生里一件件持续推进的事，有记录、状态、梗概和事件之间的关系。
字段见 [LifeEvent](data-model.md#lifeevent)。权限和叙事相同：一个事件按它的梗概的配料表判断（= 它全部记录的出处段），需要确认的进 `withheld`，
用户批准后凭票据取回（形状同 `events:get`）。梗概在事件被碰到后几分钟内写出，还没有梗概的事件不出现。只读。

### `POST /v1/memories/life_timeline/events:list`
列出事件，游标分页。**认证**：令牌或 AK/SK（`memories:read`），带用户。审计 `memories.life_timeline.events.list`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `status` | `enum[]` | 否 | `brewing` 酝酿 / `active` 进行中 / `paused` 搁置 / `ended` 结束 / `dormant` 沉寂，默认全部；进行中、搁置满 30 天没有新记录的按沉寂算 `【初值】` |
| `nature` | `enum[]` | 否 | `pursuit` 推进 / `happening` 遭遇 / `routine` 习惯 |
| `category` | `enum[]` | 否 | `work` / `growth` / `health` / `family` / `relationship` / `affairs` / `leisure` / `inner` / `other` |
| `min_importance` | `number` | 否 | 重要程度下限 0–1，默认 0 |
| `time_range` | [TimeRange](#post-v1datadelete) | 否 | 事件的活跃区间（第一条到最近一条记录）和它有交集的 |
| `order` | `enum` | 否 | `last_active_desc`（默认，最近活跃的在前）/ `first_active_asc` |
| `limit`、`cursor` | | 否 | 同 `life_timeline:list`，默认 20、最大 100 |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

**响应**：`events`（[LifeEvent](data-model.md#lifeevent) 的卡片，不带记录、关系、叙事、章节）、`next_cursor`、`complete`、`withheld`（按页统计：只报这一页扫过的事件里需要确认的）。

### `POST /v1/memories/life_timeline/events:get`
取一个或几个事件的全部。**认证**同上。审计 `memories.life_timeline.events.get`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event_ids` | `string[]` | 是 | 1–20 个；被合并的事件返回保留的那个，带 `requested_id` |
| `include` | `enum[]` | 否 | `entries` 记录时间线 / `links` 关系 / `story` 事件叙事 / `chapters` 写到它的叙事章节，默认全带 |
| `include_segments` | `boolean` | 否 | 附上记录的出处段（只给读取方能读的），默认 `false` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

**响应**：`events`（[LifeEvent](data-model.md#lifeevent)，按请求的顺序；没有的、读不到的不返回）、`segments`（`include_segments` 时）、`complete`、`withheld`。
关系的另一端读取方读不到时，这条关系不出现。

**错误**：`event_ids` 为空或超过 20 个、取值不对、`cursor` 无效返回 400 `invalid_request`。

### 9.5 社交图谱记忆

社交图谱记忆（`social_graph`，[概念 §6.4.2](concepts.md#642-社交图谱记忆-social_graph)）的专属消费接口：对外屏蔽底层角色表、关系表与线索台账细节，按每个人物节点的上层记忆卡片（[SocialGraphData](data-model.md#socialgraphdata)）或完整有向属性图（[SocialGraphView](data-model.md#socialgraphview)）返回。权限遵循[配料表规则](concepts.md#65-记忆的权限配料表)：需要确认的记忆进 `withheld`，批准后凭票据取回。只读；用户手动订正人物属性、合并或删除人物走 [§8 人物](#8-人物) 接口，社交图谱记忆自动跟随更新。

### `POST /v1/memories/social_graph:list`

按活跃时间或亲疏层级分页列出用户的社交图谱人物记忆。**认证**：令牌或 AK/SK（`memories:read`），带用户。审计 `memories.social_graph.list`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tie_strengths` | `enum[]` | 否 | 过滤亲疏层级：`core` / `close` / `familiar` / `distant`，默认全部 |
| `relation_query` | `string` | 否 | 按关系或名字模糊过滤（支持拼音模糊匹配，如搜“张三”“老板”） |
| `time_range` | [TimeRange](#post-v1datadelete) | 否 | 人物线索时间范围和它有交集的 |
| `order` | `enum` | 否 | `recent_desc`（默认，最近有互动的在前）/ `closeness_desc`（按亲疏与线索分量从高到低） |
| `limit`、`cursor` | | 否 | 默认 20、最大 100 |
| `include_segments` | `boolean` | 否 | 附上记忆引用的出处段，默认 `false` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

**响应**：`memories`（[Memory](data-model.md#memory)，`data` 为 [SocialGraphData](data-model.md#socialgraphdata)）、`segments`（`include_segments` 时）、`next_cursor`、`complete`、`withheld`。

### `POST /v1/memories/social_graph:get`

按人物代号或记忆 ID 批量读取角色社交记忆。**认证**同上。审计 `memories.social_graph.get`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `person_ids` | `string[]` | 条件 | 人物代号，1–50 个（与 `memory_ids` 至少传一个）；被合并的人物自动解析到保留的人物 |
| `memory_ids` | `string[]` | 条件 | 记忆 ID，1–50 个 |
| `include_clues` | `boolean` | 否 | 是否在 `data.clues` 附上读取方有权访问的线索时间线明细，默认 `false` |
| `include_segments` | `boolean` | 否 | 附上引用的出处段，默认 `false` |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

**响应**：`memories`（[Memory](data-model.md#memory)）、`segments`（`include_segments` 时）、`complete`、`withheld`。

### `POST /v1/memories/social_graph:graph`

返回以用户本人 `me` 为中心的完整社交关系属性图 `{ nodes, edges }`（[SocialGraphView](data-model.md#socialgraphview)），供可视化星云图或 Agent 全局关系感知使用。**认证**同上。审计 `memories.social_graph.graph`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `tie_strengths` | `enum[]` | 否 | 只保留指定亲疏层级的他人节点（及其关联边），默认全部 |
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文 |

**响应**：`nodes`（`SocialNode[]`，首项固定为用户本人 `me`）、`edges`（`SocialEdge[]`，包含 `me → 他人` 及 `他人 ↔ 他人` 的有效关系边）、`complete`、`withheld`（记忆需要确认时，节点仅保留基础身份骨架，记忆概括与关系状态进 `withheld`，批准票据后完整返回）。

---

## 10. 授权

授权有四个入口，最终都写成[权限设置](data-model.md#permission)（弹窗选“仅一次”除外）：

| 入口 | 谁用 | 接口 | 流程 |
|---|---|---|---|
| 用到时确认（弹窗） | 读取方 | `tickets:approve`、`tickets/{ticket_id}/items`、`tickets/{ticket_id}:read` | [0.5](#05-读取与用到时确认) |
| 首次使用时授权 | 第一方 app | `GET /v1/catalog`、`PUT /v1/permissions` | [0.6](#06-其他授权入口) |
| 设置页 | 第一方 app | `GET /v1/apps`、`GET /v1/catalog`、`GET`、`PUT`、`DELETE /v1/permissions`、`GET /v1/audit` | [0.6](#06-其他授权入口) |
| 写入方共享 | 写入方 | `PUT /v1/permissions`、`set-visibility` | [0.6](#06-其他授权入口) |

判定规则见[权限设置](concepts.md#55-权限设置)，完整例子见[概念 §5.9](concepts.md#59-完整例子)。

**票据**：读取时有数据被挡住，`withheld` 每组带一张票据。票据：
- 绑定这次读取和这一组数据，覆盖这次读取的所有页，不包含之后新写入的数据；
- 只有发起读取的 app 能使用；
- 10 分钟后过期 `【初值】`，过期或用完返回 410 `ticket_expired`。

### `POST /v1/tickets:approve`
用户在弹窗里同意后，读取方提交批准。一个弹窗涉及几组数据、用户对它们做了同一个选择时，一次提交多张票据；每组可以整类授权，也可以只授权其中几条。

**认证**：令牌或 AK/SK（`tickets:approve`），带用户。审计 `tickets.approve`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `level` | `enum` | 是 | 用户的选择：`once` 仅一次 / `session` 本会话 / `app` 本 app / `domain` 账号域内所有 app |
| `session_id` | `string` | 条件 | `level` 为 `session` 时必填：读取方当前会话的 `external_id`。任何数据都可以授权到会话 |
| `grants` | `TicketGrant[]` | 是 | 每张票据一项 |

**TicketGrant**（`item_ids` 和 `all` 二选一）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ticket` | `string` | 是 | 票据 ID |
| `item_ids` | `string[]` | 条件 | 只授权这几条，必须是这张票据挡住的数据 |
| `all` | `boolean` | 条件 | `true`：授权这一组的整类数据（写入方 × subtype），包括以后新写入的 |

范围和级别的组合：

| | 只授权几条（`item_ids`） | 整类（`all`） |
|---|---|---|
| `once` | 这几条只放行这一次，不生成权限设置 | 这一组被挡住的数据只放行这一次，不生成权限设置 |
| `session`、`app`、`domain` | 生成一条“指定数据”的权限设置 | 生成一条“一类数据”的权限设置（子级类型，即这一组的完整 subtype） |

样例：用户对两组数据都选了“本 app”，第一组只同意其中两条（[ticket-approve.json](examples/requests/ticket-approve.json)）：

```json
{
  "level": "app",
  "grants": [
    { "ticket": "tk_1", "item_ids": ["itm_1", "itm_3"] },
    { "ticket": "tk_2", "all": true }
  ]
}
```

**响应**：逐项给出结果，一项失败不影响其他。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `results` | `ApproveResult[]` | 是 | 和 `grants` 一一对应 |

**ApproveResult**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ticket` | `string` | 是 | 票据 ID |
| `status` | `enum` | 是 | `approved` / `rejected` |
| `permission_id` | `string` | 条件 | 生成或修改的权限设置；`level` 为 `once` 或被拒绝时没有 |
| `error` | `object` | 条件 | `rejected` 时有，结构见[批量接口里单条的错误](#17-响应结构和错误) |

```json
{
  "results": [
    { "ticket": "tk_1", "status": "approved", "permission_id": "perm_7" },
    { "ticket": "tk_2", "status": "rejected", "error": { "code": 41001, "msg": "票据已过期", "error": "ticket_expired" } }
  ]
}
```

**单项的错误**

| 错误标识 | 情况 |
|---|---|
| `forbidden` | 第三方 app 批准别的 app 写入的数据（自己写入的不受限制） |
| `invalid_request` | `item_ids` 不在票据范围内 |
| `ticket_expired` | 票据过期、已用完，或不是本 app 发起的读取 |

**整个请求的错误**：`level` 为 `session` 却没传 `session_id` 返回 400。

**规则**：批准后用 [`POST /v1/tickets/{ticket_id}:read`](#post-v1ticketsticket_idread) 取回数据。新设置会替换读取方在同一对象上的旧设置，保证用户最新的选择生效：`app` 替换旧设置并清掉会话设置；`session` 每个会话新增一条；`domain` 只留 `*` 这一条；只授权几条时，这几条从其他“指定数据”设置里移除。完整规则见[权限设置](concepts.md#55-权限设置)。

### `GET /v1/tickets/{ticket_id}/items`
`withheld.items` 每组只给前 200 条，被挡住的数据更多时用它翻页，供用户在弹窗里逐条选择。只给 ID 和时间，不给内容。

**认证**：令牌或 AK/SK（`tickets:approve`），带用户。只有发起读取的 app 能调用。

**参数**：[分页参数](#16-分页)。从头列出这张票据挡住的全部数据，包括 `withheld.items` 里已经给过的前 200 条，顺序相同。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `items` | [WithheldItem](data-model.md#withhelditem)`[]` | 是 | 被挡住的数据，按 `occurred_at` 从新到旧 |
| `next_cursor` | `string` | 是 | 下一页游标，没有下一页时为 `null` |

```json
{
  "items": [
    { "item_id": "itm_301", "occurred_at": "2026-11-05T07:59:00+08:00" },
    { "item_id": "itm_300", "occurred_at": "2026-11-05T07:58:00+08:00" }
  ],
  "next_cursor": "c_tk1_2"
}
```

**错误**：票据过期返回 410 `ticket_expired`。

### `POST /v1/tickets/{ticket_id}:read`
批准后取回这张票据挡住的数据，不重复返回最初读取时已经给过的数据。批准的级别不是“仅一次”时，也可以直接重新调用原来的读取接口。

**认证**：令牌或 AK/SK，scope 同发起读取的接口（读上下文包、各记忆类型时是 `memories:read`，读 Segment 时是 `segments:read`，读 Item 时是 `items:read`），带用户。只有发起读取的 app 能调用。审计 `tickets.read`。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `access` | [access](#14-读取上下文-access) | 否 | 读取上下文；批准级别为 `session` 时要带同一个 `session_id` |
| `limit`、`cursor` | `integer`、`string` | 否 | [分页参数](#16-分页)，原读取接口是列表时使用 |

```json
{ "access": { "session_id": "claude-code-f9431ed6", "purpose": "用户同意后取回隐藏的消息" } }
```

**响应**：结构和发起读取的接口相同，只包含这张票据挡住、并且已批准的数据。用户只批准了其中几条时，只返回这几条，其余仍在 `withheld` 里。

**一次读取有几张票据时**：一次读取的所有票据是一组。用其中任意一张**已批准**的票据 `:read`，返回这次读取中现在已经放行、还没返回过的全部数据；用到的“仅一次”批准随之用完，之后用同组其他票据再 `:read` 不会重复返回。用还没批准的票据调用返回 403，即使同组其他票据已批准。

**记忆**（上下文包、人生叙事接口）：取回时**不重新执行原来的查询**，直接读当时被挡住的那几条记忆，返回结构同发起读取的接口（上下文包按类型分组；人生叙事是 `memories`）。一条记忆的配料表可能有几类需要确认，分属几组、对应几张票据。只有**配料表里每一类都已放行**的记忆才返回（放行来自这次读取的任何票据，或已有的权限设置）；还有类没批准的记忆仍留在 `withheld`。所以一个弹窗里批准了几张票据后，调用一次 `:read` 即可。按类放行指整组批准（`all: true`）；只批准其中几条（`item_ids`）不放行记忆（[规则](concepts.md#65-记忆的权限配料表)），响应里这些记忆仍在 `withheld`。

样例：接着[读 Item 的样例](#get-v1itemsitem_id)，用户批准了 `tk_2`：

```json
{
  "item": {
    "item_id": "itm_1", "version": 4, "kind": "conversation", "subtype": "agent.session",
    "payload": { "messages": [
      { "id": "m3", "role": "user", "at": "2026-11-05T11:16:10+08:00", "visibility": "session",
        "content": [{ "type": "text", "text": "测试账号的手机号是 138****0000，用它再试一次" }] }
    ] }
  },
  "complete": true,
  "withheld": []
}
```

对话只返回被挡住的那些消息；其余字段同 Item，样例中省略。

**错误**：票据还没有批准返回 403；过期或已用完返回 410 `ticket_expired`。“仅一次”的票据读完即用完。

### `GET /v1/catalog`
列出 `X-User-Id` 指定用户名下有哪些类别的数据：“写入方 × kind/subtype”，带数量和时间范围，不含内容。设置页、授权页以及上下文消费方可用它了解该用户名下实际有哪些类别的上下文可查。

**认证**：令牌或 AK/SK（`permissions:manage`、`items:read`、`segments:read`、`memories:read` 之一），带用户。

**能看到哪些**：第一方 app 看到这个用户的全部类别；第三方 app 看到自己写入的类别，以及已被其他写入方授权放行（`allow`）的类别（其余未共享的类别对第三方不可见）。

**参数**（都可选）

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `owner_app_id` | `string` | 否 | 只看某个写入方 |
| `scope` | `string` | 否 | 只看某类数据，`kind/subtype`，支持前缀，如 `event/health.*` |
| `limit`、`cursor` | `integer`、`string` | 否 | [分页参数](#16-分页) |

```
GET /v1/catalog?owner_app_id=watch
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `entries` | `CatalogEntry[]` | 是 | 每个“写入方 × kind/subtype”一项，按写入方、subtype 排序 |
| `next_cursor` | `string` | 是 | 下一页游标，没有下一页时为 `null` |

**CatalogEntry**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `owner_app_id` | `string` | 是 | 写入方的 `app_id` |
| `owner_app_name` | `string` | 是 | 写入方的显示名 |
| `kind` | `enum` | 是 | kind |
| `subtype` | `string` | 是 | 完整的 subtype |
| `count` | `integer` | 是 | 这一类的 Item 条数 |
| `by_visibility` | `map<string, integer>` | 是 | 按密级的条数，如 `{ "app": 900, "once": 3 }` |
| `time_range` | `[time, time]` | 是 | 最早和最近的发生时间 |

```json
{
  "entries": [
    { "owner_app_id": "watch", "owner_app_name": "手表", "kind": "event", "subtype": "health.blood_pressure", "count": 64, "by_visibility": { "once": 64 }, "time_range": ["2026-09-01T15:00:00+08:00", "2026-11-05T15:00:00+08:00"] },
    { "owner_app_id": "watch", "owner_app_name": "手表", "kind": "event", "subtype": "health.heart_rate", "count": 18200, "by_visibility": { "app": 18200 }, "time_range": ["2026-09-01T08:00:00+08:00", "2026-11-05T16:02:00+08:00"] }
  ],
  "next_cursor": null
}
```

**怎么配合使用**：设置页对每个读取方 app，把 `catalog` 的类别和 `GET /v1/permissions` 的设置对上：有设置的显示设置的级别，没有的显示“默认（按密级）”。读取方的 `read_scopes`（[`GET /v1/apps`](#get-v1apps)）不包含的类别不显示开关，因为授权了也会被拒绝。

### `GET /v1/apps`
列出账号域内的 app，设置页用它显示“有哪些 app、各自能读哪些类型”。app 也可以用它查看自己的配置。

**认证**：令牌或 AK/SK（任意 scope），不需要用户。

**能看到哪些**：账号域内的全部 app，第一方和第三方都一样。第三方写入方要靠它知道能把数据共享给谁（写入方共享）。不包含负责人等内部信息。

**参数**：无。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `apps` | `AppSummary[]` | 是 | 账号域内的 app |

**AppSummary**：[App](data-model.md#app) 中可以公开给同域 app 的部分。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `app_id` | `string` | 是 | app 的唯一标识 |
| `name` | `string` | 是 | 显示名 |
| `trust` | `enum` | 是 | `first_party` / `third_party` |
| `read_scopes` | `string[]` | 是 | 能读别的 app 的哪类数据，可以为空数组 |
| `status` | `enum` | 是 | `active` / `disabled` |

```json
{
  "apps": [
    { "app_id": "macos-assistant", "name": "Mac 助理", "trust": "first_party", "read_scopes": ["event/health.*", "document/*"], "status": "active" },
    { "app_id": "partner-b", "name": "B", "trust": "third_party", "read_scopes": ["event/health.heart_rate"], "status": "active" },
    { "app_id": "watch", "name": "手表", "trust": "first_party", "read_scopes": [], "status": "active" }
  ]
}
```

### `GET /v1/permissions`
列出 `X-User-Id` 指定用户的权限设置，设置页用。

**认证**：令牌或 AK/SK（`permissions:manage`），带用户。

**能看到哪些**：第一方 app 看到这个用户的全部设置；第三方 app 只看到自己是写入方或读取方的设置。

**参数**（都可选，多个之间是“且”）

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `owner_app_id` | `string` | 否 | 写入方的 `app_id` |
| `grantee_app_id` | `string` | 否 | 读取方的 `app_id`；`*` 只看 `domain` 级别的设置 |
| `scope` | `string` | 否 | 一类数据，如 `event/health.*`：返回 `target.scope` 在这个范围内的设置（包括 `event/health.heart_rate`） |
| `item_id` | `string` | 否 | 返回 `target.item_ids` 包含这条数据的设置 |
| `limit`、`cursor` | `integer`、`string` | 否 | [分页参数](#16-分页) |

```
GET /v1/permissions?owner_app_id=watch&grantee_app_id=macos-assistant
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `permissions` | [Permission](data-model.md#permission)`[]` | 是 | 权限设置，按 `updated_at` 从新到旧 |
| `next_cursor` | `string` | 是 | 下一页游标，没有下一页时为 `null` |

```json
{
  "permissions": [{
    "permission_id": "perm_1",
    "owner_app_id": "watch", "owner_app_name": "手表",
    "target": { "scope": "event/health.*" },
    "grantee_app_id": "macos-assistant", "grantee_app_name": "Mac 助理",
    "level": "app", "set_by": "settings", "updated_at": "2026-11-05T18:00:00+08:00"
  }],
  "next_cursor": null
}
```

### `PUT /v1/permissions`
新增或修改一条权限设置，可以调高也可以调低。首次使用时授权、设置页、写入方共享都用这个接口。`owner_app_id`、`target`、`grantee_app_id` 都相同的设置只有一条，再次 PUT 就是修改。

**认证**：令牌或 AK/SK（`permissions:manage`），带用户。审计 `permissions.put`。

**谁能调用**

| `owner_app_id` | 能调用的 app | 对应入口 |
|---|---|---|
| 调用方自己 | 任何 app | 写入方共享 |
| 别的 app | 只有第一方 app | 首次使用时授权、设置页 |

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `owner_app_id` | `string` | 是 | 数据写入方的 `app_id` |
| `target` | [PermissionTarget](data-model.md#permissiontarget) | 是 | 一类数据（`scope`）或指定的几条（`item_ids`，最多 1000 条） |
| `grantee_app_id` | `string` | 是 | 读取方的 `app_id`；`level` 为 `domain` 时为 `"*"` |
| `level` | `enum` | 是 | `deny` 禁止 / `once` 每次询问 / `app` 一直允许 / `domain` 账号域内都允许。`session` 只能在弹窗批准时选 |
| `reason` | `string` | 否 | 写入审计 |

样例：用户在设置页允许 Mac 助理读取手表的全部健康数据（[permission-put.json](examples/requests/permission-put.json)）：

```json
{
  "owner_app_id": "watch",
  "target": { "scope": "event/health.*" },
  "grantee_app_id": "macos-assistant",
  "level": "app",
  "reason": "用户在设置页允许 Mac 助理读取手表的健康数据"
}
```

**响应**：[Permission](data-model.md#permission)。比请求多了 `permission_id`、`set_by`、`updated_at` 和两个 `_app_name`（[permission.json](examples/responses/permission.json)）：

```json
{
  "permission_id": "perm_1",
  "owner_app_id": "watch", "owner_app_name": "手表",
  "target": { "scope": "event/health.*" },
  "grantee_app_id": "macos-assistant", "grantee_app_name": "Mac 助理",
  "level": "app", "set_by": "settings", "updated_at": "2026-11-05T18:00:00+08:00"
}
```

**错误**

| HTTP | code | 情况 |
|---|---|---|
| 400 | `invalid_request` | `level` 为 `session`；`level` 为 `domain` 但 `grantee_app_id` 不是 `"*"`，或反过来；`item_ids` 里有不属于 `owner_app_id` 或不属于这个用户的数据 |
| 403 | `forbidden` | 第三方 app 修改别的 app 写入的数据 |
| 413 | `payload_too_large` | `item_ids` 超过 1000 条 |
| 422 | `out_of_read_scopes` | `grantee_app_id` 的 `read_scopes` 不包含这类数据。`grantee_app_id` 为 `"*"` 时不校验，读取时每个 app 仍按自己的 `read_scopes` 判断 |

**规则**：立即生效。新设置按[权限设置](concepts.md#55-权限设置)替换旧设置（如设成 `deny` 会清掉同一对象上的会话设置）。改父级类型时，子级类型和指定数据上的设置保留。

### `DELETE /v1/permissions/{permission_id}`
删除一条设置，恢复默认，即按数据本身的密级判断。立即生效。

**认证**：令牌或 AK/SK（`permissions:manage`），带用户。调用资格同 `PUT`。审计 `permissions.delete`。

**请求**：无请求体。

**响应**：`data` 为 `null`。

**错误**：没有资格返回 403；不存在返回 404。

---

## 11. 配置

配置影响服务怎么理解、清洗数据，以及上下文包怎么组装，都是可选的。`AppProfile` 的 `types` 和类型注册的区别见[数据结构](data-model.md#appprofile)。改动只影响之后的处理，历史数据要调用 [`reprocess`](#post-v1itemsitem_idreprocess)。

### `GET /v1/apps/me/profile`
读取本 app 的 App Profile。

**认证**：AK/SK，不带用户。

**响应**：[AppProfile](data-model.md#appprofile)，从没配置过时返回 `{}`。样例见下一个接口。

### `PUT /v1/apps/me/profile`
整体覆盖本 app 的 App Profile：业务背景、关注重点、按类型的说明和默认密级，以及上下文包的组合规则。

**认证**：AK/SK，不带用户。

**请求**：[AppProfile](data-model.md#appprofile)，不超过 64 KiB（[app-profile.json](examples/requests/app-profile.json)）：

```json
{
  "context": {
    "background": "Mac 上的个人助理，帮用户管理工作和个人事务",
    "focus": ["用户在做的项目", "反复出现的习惯和偏好"],
    "ignore": ["系统弹窗和广告内容"],
    "glossary": { "A 项目": "用户正在负责的主线项目" },
    "language": "zh-CN"
  },
  "types": {
    "media/screen.screenshot": {
      "context": { "description": "每 30 秒一张的屏幕截图", "ignore": ["锁屏画面"] },
      "default_visibility": "app"
    },
    "conversation/agent.session": {
      "context": { "focus": ["技术决策", "用户纠正 agent 的地方"] }
    }
  },
  "context_recipes": {
    "default": { "types": { "life_timeline": { "limit": 7, "params": { "levels": ["day"], "lookback_days": 7 } } } },
    "daily_letter": {
      "description": "人生来信：回顾最近一个月和今年",
      "memory_types": ["life_timeline"],
      "types": { "life_timeline": { "limit": 13, "params": { "levels": ["month", "year"], "lookback_days": 365 } } },
      "include_segments": true
    }
  }
}
```

**响应**：保存后的 AppProfile，同请求。

**错误**：超过 64 KiB 返回 413；`types` 的键不是合法的完整 `kind/subtype`，或是别的 app 的 `x.<app_id>.*`，返回 422 `schema_invalid`；`context_recipes` 的规则名写法不对、`memory_types` 或 `types` 的键里有不认识的记忆类型、`limit` 超过上限、`params` 不符合该类型的定义，返回 422 `schema_invalid`。

**规则**：整体覆盖，没写的字段即被清空；要改一项，先 GET 再整体 PUT。

### `GET /v1/types`
类型清单：平台定义的标准类型（若请求头携带了已知 app 的 `X-App-Key` 或令牌，还包含该 app 注册的自定义类型 `x.<app_id>.*`）。写入或按类型检索前可用它查看支持的 `kind` 与 `subtype`。

**认证**：免认证（可不带凭证；带了凭证也不校验签名，不带用户）。

**参数**（都可选）

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kind` | `enum` | 否 | 只看某个 kind |
| `subtype` | `string` | 否 | 带 `*` 是前缀匹配，如 `health.*`；不带是精确匹配，用来查一个类型的定义，如 `x.a2k.reading_note` |

```
GET /v1/types?kind=media
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `types` | `TypeEntry[]` | 是 | 类型清单 |

**TypeEntry**：[TypeDefinition](data-model.md#typedefinition) 的全部字段，再加：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `kind` | `enum` | 是 | 类型所属的 kind |
| `subtype` | `string` | 是 | 类型名 |

```json
{
  "types": [
    { "kind": "media", "subtype": "audio", "version": "1", "context": { "description": "通用音频（语音备忘录、会议/环境录音、播客、音频片段等）" } },
    { "kind": "media", "subtype": "file", "version": "1", "context": { "description": "未拆解正文的独立原始文件（PDF、表格、Office、代码等可解析文件）" } },
    { "kind": "media", "subtype": "image", "version": "1", "context": { "description": "通用图片（照片、截图、设计图、图表、扫描件等）" } },
    { "kind": "media", "subtype": "video", "version": "1", "context": { "description": "通用视频（实拍视频、录屏、短视频、录像片段等）" } }
  ]
}
```

### `GET /v1/origins`
平台推荐的标准 `source.origin` 清单及显示名。写入时推荐优先使用这里的标准名字或本 app 的 `x.<app_id>.<名字>`；传入未收录但符合小写标识符规范（`[a-z0-9._-]+`）的第三方来源名同样允许写入，且不会自动污染本标准清单（[规则](concepts.md#source数据最初产生在哪)）。

**认证**：免认证（可不带凭证；带了凭证也不校验签名，不带用户）。

**参数**：无。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `origins` | `OriginEntry[]` | 是 | 标准 origin，按名字排序 |

**OriginEntry**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `origin` | `string` | 是 | 名字，如 `apple_watch` |
| `name` | `string` | 是 | 显示名，如“Apple Watch” |
| `description` | `string` | 否 | 说明，如这个来源通常产生哪些数据 |

```json
{
  "origins": [
    { "origin": "apple_watch", "name": "Apple Watch", "description": "Apple 手表，健康和运动数据" },
    { "origin": "claude_code", "name": "Claude Code", "description": "编程 agent 会话" },
    { "origin": "macos", "name": "macOS", "description": "Mac 系统数据，如截图、app 使用" }
  ]
}
```

### `GET /v1/memories/types`
列出当前部署已启用的记忆切面、订阅范围（`sources`）及各切面声明的关注边界。

**认证**：免认证（可不带凭证；带了凭证也不校验签名，不带用户）。

**参数**：无。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `memory_types` | `MemoryTypeEntry[]` | 是 | 按注册顺序排列的已启用记忆类型 |

**MemoryTypeEntry**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `memory_type` | `string` | 是 | 记忆类型标识，如 `life_timeline`、`social_graph`、`mem0` |
| `mode` | `enum` | 是 | `builtin`（内置模型）或 `external`（外部记忆框架适配器） |
| `sources` | `string[]` | 是 | 硬边界允许的 `kind/subtype` 模式列表（默认 `["*/*"]`） |
| `lens_enabled` | `boolean` | 是 | 是否启用认知透镜按内容分档（`none` / `index` / `full`）消费 |
| `facet` | `object` | 否 | 切面声明：`{ "title", "what", "purpose", "focus": [{ "key", "label", "statement" }], "ignore": [...] }`；未声明切面的自定义类型不返回 |

```json
{
  "memory_types": [
    {
      "memory_type": "life_timeline",
      "mode": "builtin",
      "sources": ["*/*"],
      "lens_enabled": true,
      "facet": {
        "title": "人生叙事与人生事件",
        "what": "以用户本人为主角的长期人生自传（日/月/年章节）与持续推进的人生事件线",
        "purpose": "记录用户真实经历的生活现场、目标推进、重要抉择、处境变迁与心境脉络",
        "focus": [
          { "key": "pursuit", "label": "目标与项目推进", "statement": "这段切片记录了用户本人正在推进的工作项目、学习创作或具体目标的行动与进展" }
        ],
        "ignore": ["具体的代码实现、报错堆栈与技术参数细节", "无用户本人参与的纯外部参考文档、论文或压测报告"]
      }
    },
    {
      "memory_type": "social_graph",
      "mode": "builtin",
      "sources": ["*/*"],
      "lens_enabled": true,
      "facet": {
        "title": "社交图谱记忆",
        "what": "以用户本人为中心的现实人际关系网络与人物关系记忆卡",
        "purpose": "识别用户现实生活中认识的具体人物，追踪彼此身份关系、共同经历、人物特点与亲疏演变",
        "focus": [
          { "key": "identity", "label": "人物身份与关系定位", "statement": "这段切片出现了用户现实熟人（亲友、伴侣、同事、合作方）的身份、职责或与用户的关系" }
        ],
        "ignore": ["仅用户与 AI 助手之间的纯技术问答且未提及现实他人", "外部文档署名作者、公众人物或一次性陌生服务人员"]
      }
    }
  ]
}
```

### `PUT /v1/types/{kind}/{subtype}`
注册或更新本 app 的自定义类型 `x.<app_id>.*`：payload 的结构、字段含义、哪些字段交给 LLM（[服务怎么用](data-model.md#typedefinition)）。不注册也能写入，只是不校验，LLM 只能靠字段名理解。

**认证**：AK/SK，不带用户。`subtype` 必须是 `x.<本 app 的 app_id>.*`；标准类型由平台注册。

**请求**：[TypeDefinition](data-model.md#typedefinition)（[type-registration.json](examples/requests/type-registration.json)，下面省略了部分 `schema`）：

```
PUT /v1/types/custom/x.a2k.reading_note
```

```json
{
  "version": "1",
  "schema": {
    "type": "object",
    "required": ["highlights", "status"],
    "properties": {
      "highlights": { "type": "array", "items": { "type": "object", "required": ["text"],
        "properties": { "text": { "type": "string" }, "score": { "type": "integer", "minimum": 1, "maximum": 5 } } } },
      "status": { "enum": ["todo", "done"] },
      "internal_id": { "type": "string" }
    }
  },
  "context": {
    "description": "用户阅读时划线并写下的笔记",
    "fields": {
      "highlights[].score": "这条划线的重要程度，1-5，5 最高",
      "status": { "description": "阅读状态", "enum": { "todo": "想读", "done": "读完" } }
    }
  },
  "memory_fields": ["article", "highlights[].text", "highlights[].score", "status"]
}
```

**响应**：保存后的 TypeDefinition，同请求。

**错误**

| HTTP | code | 情况 |
|---|---|---|
| 403 | `forbidden` | 注册标准类型或别的 app 的自定义类型 |
| 409 | `conflict` | `version` 和已注册的相同但内容不同：内容改了必须换新的 `version` |
| 422 | `schema_invalid` | `schema` 不是合法的 JSON Schema；`memory_fields`、`context.fields` 里的字段路径写法不对 |

**规则**：同一 `version` 重复提交相同内容幂等。新版本只影响之后写入的数据（[规则](data-model.md#typedefinition)）。

---

## 12. 观测

### `GET /v1/changes`
按游标拉取变更，只给 ID。用于知道异步处理的进展、记忆和权限的变化，流程见 [0.4](#04-观测异步处理)。

**认证**：令牌或 AK/SK。用令牌时按它的 scope 过滤：`items:read` 拉 `item.*`、`processing.*`，`memories:read` 拉 `memory.*`，`permissions:manage` 拉 `permission.*`，`persons:read` 拉 `person.*`、`relation.*`、`attribution.updated`，至少要有其中一个。AK/SK 拉全部。

**拉谁的变更**

| 调用方式 | 范围 |
|---|---|
| AK/SK 签名，不带 `X-User-Id` | 本 app 全部用户的变更，后端统一同步用 |
| AK/SK 签名带 `X-User-Id`，或短期令牌 | 只有这个用户的变更 |

**包含哪些变更**

| 变更 | 范围 |
|---|---|
| `item.*`、`processing.*` | 本 app 写入的 Item。别的 app 写入的 Item 即使能读也不给，否则会暴露别人的写入频率 |
| `memory.*` | 变更发生时本 app 能读的记忆（按配料表判断）。权限撤销导致读不到时不另发变更，下次读取上下文包时自然不再返回 |
| `permission.*` | 本 app 是写入方（`owner_app_id`）或读取方（`grantee_app_id`，包括 `"*"`）的权限设置 |
| `person.*`、`relation.*`、`attribution.updated` | 这个用户的社交图谱的全部变化，发给账号域内所有 app |

**参数**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `types` | `string` | 否 | 只看某些变更类型，逗号分隔，如 `item.created,memory.updated` |
| `limit` | `integer` | 否 | 每次最多返回条数，默认 50，最大 200 `【初值】` |
| `cursor` | `string` | 否 | 上次返回的 `next_cursor`；不传时从最新位置开始，不返回历史变更 |

```
GET /v1/changes?cursor=c_10232&types=processing.completed,memory.updated
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `changes` | [Change](data-model.md#change)`[]` | 是 | 变更记录，按 `seq` 从小到大；暂时没有新变更时为空数组 |
| `next_cursor` | `string` | 是 | 下次从这里继续拉。和普通分页不同，它**一直有值**，没有新变更时也要保存，下次接着用 |

样例：写入一段录音 → 进入观察层 → 当天的人生叙事更新（[changes.json](examples/responses/changes.json)）：

```json
{
  "changes": [
    { "seq": 10232, "type": "item.created", "at": "2026-11-10T11:20:00+08:00", "user_id": "u_1001", "item_id": "itm_31", "version": 1 },
    { "seq": 10233, "type": "processing.completed", "at": "2026-11-10T11:31:00+08:00", "user_id": "u_1001", "item_id": "itm_31", "version": 1, "stage": "segmenting" },
    { "seq": 10234, "type": "memory.updated", "at": "2026-11-10T11:32:00+08:00", "user_id": "u_1001", "memory_id": "mem_20", "memory_type": "life_timeline" }
  ],
  "next_cursor": "c_10235"
}
```

**错误**：游标指向的位置已超过保留时间（7 天 `【初值】`）返回 410 `cursor_expired`。先不带 `cursor` 拿到新的起点，再按需对账中间漏掉的变化：

| 漏掉的 | 怎么补 |
|---|---|
| Item 的处理进度 | 对还在等结果的 Item，用 `GET /v1/items/{item_id}`（或 `items:lookup`）看 `processing` |
| 记忆的变化 | 用 `POST /v1/context:query` 按需要的时间范围重新读一遍 |
| 权限设置 | `GET /v1/permissions` 全量拉一遍 |

按用户对账，所以全 app 同步时要对每个活跃用户分别做。

**规则**：至少投递一次，按 `seq` 有序；同一条变更可能重复出现，按 `seq` 去重。`cursor` 是不透明的凭证，不要自己解析或拼接。

### `GET /v1/audit`
查询 `X-User-Id` 指定用户的审计：哪个 app 什么时候读了、授权了、删除了哪些数据。用于回答用户“谁看过我的数据”，以及写入方了解自己的数据被谁读过。

**认证**：AK/SK，带用户。

**能看到哪些记录**

| 调用方 | 能看到什么 |
|---|---|
| 第一方 app | 这个用户的全部审计记录，包括别的 app 之间的读取。设置页用它回答“谁看过我的数据” |
| 第三方 app：本 app 自己的操作 | 完整记录 |
| 第三方 app：其他 app 对本 app 写入的数据的操作 | 只看到和本 app 数据有关的部分：`resources`、`withheld` 里只保留本 app 写入的数据，`permission_ids` 里只保留 `owner_app_id` 是本 app 的设置 |

**参数**（都可选）

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `from` | `time` | 否 | 起始时间（含）；必须带时区，写在 URL 里时 `+` 要编码成 `%2B`（或用 `Z`）；不带时区返回 400 `invalid_request` |
| `to` | `time` | 否 | 结束时间（不含）；要求同 `from` |
| `action` | `string` | 否 | 只看某些操作，逗号分隔，取值见 [AuditRecord](data-model.md#auditrecord)，如 `items.get,tickets.read` |
| `actor_app_id` | `string` | 否 | 只看某个 app 的操作 |
| `resource_id` | `string` | 否 | 只看涉及这个 ID 的记录 |
| `limit`、`cursor` | `integer`、`string` | 否 | [分页参数](#16-分页) |

```
GET /v1/audit?from=2026-11-05T08:00:00+08:00&resource_id=itm_8
```

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `records` | [AuditRecord](data-model.md#auditrecord)`[]` | 是 | 审计记录，按 `at` 从新到旧 |
| `next_cursor` | `string` | 是 | 下一页游标，没有下一页时为 `null` |

样例（[audit.json](examples/responses/audit.json) 里还有一条 `partial` 的记录）：

```json
{
  "records": [{
    "audit_id": "aud_1", "at": "2026-11-05T17:40:00+08:00",
    "account_domain": "home", "user_id": "u1",
    "actor_app_id": "macos-assistant", "actor_app_name": "Mac 助理",
    "action": "items.get", "purpose": "查看记忆“用户近期睡眠不好”的出处", "session_id": "s1",
    "decision": "allow", "permission_ids": ["perm_1"], "resources": ["itm_8"]
  }],
  "next_cursor": null
}
```

**规则**：记录保留 180 天 `【初值】`。审计写入失败时：

| 读取的数据 | 处理 |
|---|---|
| 密级为 `once` 的数据；读取方读别的 app 写入、密级为 `session` 或 `app` 的数据（靠权限设置读到的） | 拒绝读取，返回 503 `audit_unavailable` |
| 其他 | 允许读取，异步补记 |

---

## 13. 管理接口

平台使用，用平台管理凭证调用，不对业务方开放：请求头 `X-Admin-Token`（`string`），由平台配置下发。流程见 [0.2](#02-接入)、[0.7](#07-删除与注销)。

| 接口 | 用途 |
|---|---|
| [`POST /admin/v1/apps`](#post-adminv1apps)、[`PATCH`](#patch-adminv1appsapp_id)、[`GET /admin/v1/apps`](#get-adminv1apps)、[`GET /admin/v1/apps/{app_id}`](#get-adminv1appsapp_id) | 注册、修改、查看 app |
| [`POST /admin/v1/apps/{app_id}/keys`](#post-adminv1appsapp_idkeys)、[`DELETE …/keys/{ak}`](#delete-adminv1appsapp_idkeysak) | 轮换、停用 AK/SK |
| [`POST /admin/v1/users:delete`](#post-adminv1usersdelete)、[`GET /admin/v1/deletions/{deletion_id}`](#get-adminv1deletionsdeletion_id) | 用户注销（平台兜底；开通了注销的 app 用 [`POST /v1/users:delete`](#post-v1usersdelete)） |
| [`PUT /admin/v1/types/{kind}/{subtype}`](#put-adminv1typeskindsubtype)、[`PUT /admin/v1/origins/{origin}`](#put-adminv1originsorigin) | 维护标准类型、标准 origin |

### `POST /admin/v1/apps`
注册一个 app，下发 AK/SK。

**请求**：[App](data-model.md#app)（[admin-register-app.json](examples/requests/admin-register-app.json)）：

```json
{
  "app_id": "macos-assistant",
  "name": "Mac 助理",
  "owner": "owner@example.com",
  "account_domain": "home",
  "read_scopes": ["event/health.*", "document/*"],
  "trust": "first_party"
}
```

**响应**：App 的全部字段（含默认值），再加：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ak` | `string` | 是 | AK |
| `sk` | `string` | 是 | SK，**只显示这一次**，服务不保存明文 |

```json
{
  "app_id": "macos-assistant", "name": "Mac 助理", "owner": "owner@example.com",
  "account_domain": "home", "read_scopes": ["event/health.*", "document/*"],
  "trust": "first_party", "status": "active",
  "ak": "ak_7d1e…", "sk": "sk_只显示一次…"
}
```

**错误**：`app_id` 已存在返回 409；`app_id` 格式不对返回 400。

### `PATCH /admin/v1/apps/{app_id}`
修改 app，只传要改的字段。

**请求**（都可选）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `name` | `string` | 否 | 显示名，之后返回的 `_app_name` 随之变化 |
| `owner` | `string` | 否 | 负责人 |
| `read_scopes` | `string[]` | 否 | 整体替换。收窄后，超出范围的权限设置不删除但不再生效 |
| `trust` | `enum` | 否 | `first_party` / `third_party` |
| `status` | `enum` | 否 | `active` / `disabled`。停用后这个 app 的所有调用返回 403，数据保留 |

```json
{ "read_scopes": ["event/health.*"], "status": "active" }
```

**响应**：修改后的 [App](data-model.md#app)。

**错误**：修改 `app_id`，或在已有数据后修改 `account_domain`，返回 400。

### `GET /admin/v1/apps`
列出已注册的 app。

**参数**（都可选）

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `account_domain` | `string` | 否 | 只看某个账号域 |
| `status` | `enum` | 否 | `active` / `disabled` |
| `limit`、`cursor` | `integer`、`string` | 否 | [分页参数](#16-分页) |

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `apps` | [App](data-model.md#app)`[]` | 是 | app 的全部字段，不含 SK |
| `next_cursor` | `string` | 是 | 下一页游标，没有下一页时为 `null` |

```json
{
  "apps": [{ "app_id": "watch", "name": "手表", "owner": "owner@example.com", "account_domain": "home", "read_scopes": [], "trust": "first_party", "status": "active" }],
  "next_cursor": null
}
```

### `GET /admin/v1/apps/{app_id}`
读一个 app 的注册信息，再加它可用的 AK 列表（不含 SK）。

**响应**：[App](data-model.md#app) 的全部字段，再加：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `keys` | `KeyInfo[]` | 是 | 这个 app 的 AK |

**KeyInfo**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ak` | `string` | 是 | AK |
| `status` | `enum` | 是 | `active` / `disabled` |
| `created_at` | `time` | 是 | 创建时间 |

```json
{
  "app_id": "watch", "name": "手表", "owner": "owner@example.com", "account_domain": "home",
  "read_scopes": [], "trust": "first_party", "status": "active",
  "keys": [{ "ak": "ak_7d1e…", "status": "active", "created_at": "2026-11-01T08:00:00+08:00" }]
}
```

**错误**：不存在返回 404。

### `POST /admin/v1/apps/{app_id}/keys`
新增一对 AK/SK，用于轮换：先新增、业务方切换、再停用旧的。

**请求**：无请求体。

**响应**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ak` | `string` | 是 | 新的 AK |
| `sk` | `string` | 是 | 新的 SK，**只显示这一次** |

```json
{ "ak": "ak_92b4…", "sk": "sk_只显示一次…" }
```

### `DELETE /admin/v1/apps/{app_id}/keys/{ak}`
停用一个 AK，立即生效，之后用它签名的请求返回 401。

**请求**：无请求体。

**响应**：`data` 为 `null`。

**错误**：停用最后一个可用的 AK 返回 409，避免 app 失去全部凭证。

### `POST /admin/v1/users:delete`
删除一个用户在账号域内的全部数据（所有 app 写入的 Item、文件，以及观察、记忆、权限设置），用于注销。异步执行。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `account_domain` | `string` | 是 | 账号域 |
| `user_id` | `string` | 是 | 用户 ID |

```json
{ "account_domain": "home", "user_id": "u1" }
```

**响应**：202。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `deletion_id` | `string` | 是 | 删除任务 ID |

```json
{ "deletion_id": "del_9" }
```

**规则**：审计记录不删除，按保留时间到期清理。注销后 10 分钟 `【初值】` 内会再删一遍，同 [`POST /v1/users:delete`](#post-v1usersdelete)。

### `GET /admin/v1/deletions/{deletion_id}`
查询注销删除的进度。

**响应**：同 [`GET /v1/data/deletions/{deletion_id}`](#get-v1datadeletionsdeletion_id)。注销会删除全部数据，包括证据，`skipped` 总是 0。

```json
{ "deletion_id": "del_9", "status": "running", "deleted": 20480, "skipped": 0 }
```

### `PUT /admin/v1/types/{kind}/{subtype}`
注册或更新标准类型（不带 `x.` 前缀的 subtype）。只有注册过的标准名字才能写入。请求、响应、错误和[业务方注册自定义类型](#put-v1typeskindsubtype)相同，区别只在于这里只接受标准名字。

```
PUT /admin/v1/types/event/health.heart_rate
```

```json
{
  "version": "1",
  "schema": { "type": "object", "required": ["value", "unit"], "properties": { "value": { "type": "number" }, "unit": { "enum": ["bpm"] } } },
  "context": { "description": "一次心率测量", "fields": { "value": "每分钟心跳次数" } }
}
```

**规则**：标准类型的结构是所有调用方共用的。兼容的扩展（新增可选字段、新增 `attributes` 的键）直接发新的 `version`，老调用方不受影响。不兼容的变更（删字段、改含义）也发新的 `version`，服务在过渡期内同时接受新旧版本：调用方在 Item 的 `type_version` 里声明自己按哪个版本写，不声明按最新版本校验。

### `PUT /admin/v1/origins/{origin}`
新增或修改一个标准 origin。

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `name` | `string` | 是 | 显示名 |
| `description` | `string` | 否 | 说明 |

```json
{ "name": "Garmin", "description": "Garmin 手表，健康和运动数据" }
```

**响应**：[OriginEntry](#get-v1origins)。

```json
{ "origin": "garmin", "name": "Garmin", "description": "Garmin 手表，健康和运动数据" }
```

**错误**：`origin` 带 `x.` 前缀或格式不对（只能是小写字母、数字、下划线）返回 400。标准 origin 不能删除，已有数据在用。


---

## 14. 记忆工作台（只读，浏览与排查）

随 HTTP 服务一同启动的可视化浏览与排查工作台：不看业务读取授权与票据，直接只读查看指定产品域（`account_domain`）与用户（`user_id`）名下的全部派生记忆（含 `life_timeline`、`social_graph`、已启用的外部记忆框架如 `mem0` 及任意自定义注册的 `MemoryModel`）、人生事件、社交关系图谱与线索、本我画像与人物目录、观察层素材段。每条同时返回**结构化元数据**（`meta`）、**自然语言阐述**（`text`，Markdown：人物代号已替换成当前名字，枚举换成中文）与**原始数据**（`raw`）。内嵌页面位于 `{base_path}/workbench`，不修改任何业务数据。

**认证**：不接受客户端 Bearer 令牌（返回 401），支持以下两种凭证：
1. **第一方 App AK/SK 签名**（[§1.1](#11-认证)，不需要传 `X-User-Id`）：仅 `trust=first_party` 的 app 可调用，第三方 app 返回 403；账号域固定取自该 app（若额外传了不一致的 `account_domain` 返回 403）。
2. **平台管理凭证 `X-Admin-Token`**（同 [§13](#13-管理接口)）：可通过 `GET /v1/workbench/apps` 列出全部产品 / 账号域，并在查询具体用户时通过查询参数 `account_domain` 指定要查看的账号域（未传返回 400）。

除 `/v1/workbench/apps` 外，公共查询参数为：`user_id`（必填）、`account_domain`（`X-Admin-Token` 调用时必填；AK/SK 调用时可选且必须与 app 账号域一致）；分页接口另接受 `limit`（1–100，默认 20）与 `cursor`（上一页返回的 `next_cursor`），按存储索引从新到旧做稳定 keyset 翻页。

| 接口 | 读什么 | 额外参数 | 排序 |
|---|---|---|---|
| `GET /v1/workbench/apps` | 当前凭证可查看的 app 与所属 `account_domain` 列表 | — | `app_id` |
| `GET /v1/workbench/overview` | 各记忆类型与各层级的条数、社交线索数、事件数、人物数、段数及流水线消费进度 | — | — |
| `GET /v1/workbench/memories` | 指定记忆类型的记忆记录（支持 `life_timeline`、`social_graph`、外部记忆框架及自定义 `MemoryModel`） | `memory_type`（默认 `life_timeline`）；`level`（`life_timeline` 下为 `day` / `month` / `year` / `event` / `story`，默认 `day`；兼容别名 `facet`） | 开始时间从新到旧 |
| `GET /v1/workbench/social_graph` | 社交图谱记忆的完整属性图（`nodes`、`edges`）与角色记忆档案列表（附线索台账） | — | 亲疏层级与最近互动从近到远 |
| `GET /v1/workbench/events` | 人生事件（未删除、未合并），附事件梗概和记录时间线 | — | 最近活跃从新到旧 |
| `GET /v1/workbench/persons` | 人物目录与本我深度画像（含已隐藏人物；用户本人另附第二层解读 `raw.interpretation`） | — | 人物或画像最近更新时间从新到旧 |
| `GET /v1/workbench/segments` | 观察层素材段（标题、来源、概括、要点、标签、原文） | — | 开始时间从新到旧 |

**列表项结构（`WorkbenchItem`）**：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | `string` | 对象 ID（`memory_id` / `event_id` / `person_id` / `segment_id`） |
| `title` | `string` | 标题 |
| `subtitle` | `string` | 一行摘要（类型、时间、状态、版本） |
| `text` | `string` | 自然语言阐述（Markdown） |
| `meta` | `object` | 供工作台前端结构化渲染的展示字段（标签、指标、时间线等） |
| `raw` | `object` | 存储层的完整原始数据（已做敏感字段脱敏） |

**错误**：缺少认证或使用 Bearer 令牌返回 401；非第一方 app 或跨账号域访问返回 403；未知 `memory_type`、`level` 或非法 `cursor` 返回 400。

