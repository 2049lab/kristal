# 生成模型：端口、配置、可靠性

管观察层的理解、人生叙事的生成怎么调模型。代码：`domain/ports.py`（`PromptSpec`、`Generator`、`GenerationError`、`RateLimited`）、`infrastructure/llm/openai_compat.py`（OpenAI 兼容客户端）、`infrastructure/llm/gemini.py`（Google GenAI 原生客户端）、`infrastructure/llm/router.py`（按阶段选模型）、`infrastructure/llm/mock.py`；示例配置 `examples/config/`；提示词：`domain/observation/understanding.py`、`domain/memory/types/life_timeline/prompts.py`、`domain/memory/types/social_graph/prompts.py`。

## 1. 端口

一个模型任务 = 一个 `PromptSpec`：名字、阶段（按阶段选模型和参数，见 §2）、system 提示词、`render(payload)` 渲染用户消息、`parse(输出, payload)` 校验规整、`mock(payload)` 确定性结果、温度、最大 token。
`render` 可以返回一个字符串，也可以返回**内容数组**（文字 + `input_audio` / `image_url` / `video_url`），媒体都是签名 URL（不传 base64，避免请求体过大）：身份比对、外貌描述用的就是这种。业务代码只调 `generator.run(spec, payload, trace=...)`，拿到校验过的 JSON 对象，不知道背后是哪个模型。

| 实现 | 用在哪 | 做法 |
|---|---|---|
| `MockGenerator` | 单测、本地联调（`KRISTAL_LLM_PROVIDER=mock`） | 用 spec 自带的 mock 产出，再走同一个 parse |
| `ModelRouter` | 真实部署（`config`） | 按 `spec.stage` 在模型配置里精确匹配阶段 → 模型，拼请求体，按模型的 `provider` 分发给对应协议客户端：`openai`（默认，`OpenAICompatClient`，`/chat/completions`）或 `gemini`（`GeminiClient`，Google GenAI `v1beta` `/models/{model}:generateContent`）；模型配成 `provider: mock` 时用 spec 的 mock |

两层：协议客户端（`OpenAICompatClient`、`GeminiClient`）只管协议格式、地址、密钥、认证头、重试、超时、429 与日志；模型特有的参数（模型名、温度、思考开关……）写在配置里，由 `ModelRouter` 按阶段合并后交给客户端。新增同协议模型只是多一条配置，不同协议通过 `provider` 切换。

## 2. 配置与启动强校验（6 大 `[* 必填]` 模型模块）

当 `KRISTAL_LLM_PROVIDER` 为 `config` / `auto`（非离线单测 `mock`）时，**HTTP 服务端启动（`kristal serve` / `kristal worker`）与嵌入式 Python 库初始化（`Kristal(...)`）共用 `infrastructure/llm/preflight.py` 执行一次性全量预检**，强制要求以下 **6 大模块** 全部显式配置且环境变量密钥非空（任一缺失或无效即一次性输出完整汇总缺失清单并拒绝启动；配置模板 `kristal.toml.template` 中以未注释行 + `# * 必填` 明确标识）：

1. **`[models.*]` + `[stages]`**：文本生成模型连接池与各阶段路由（`stages.default` 必填）；
2. **`[multimodal]`**：视觉与视频多模态理解模型（专门负责 `image` 与 `video`，`infrastructure/llm/multimodal.py`）；
3. **`[asr]`**：语音转写与说话人分离模型（专门负责 `media/audio` 裸音频产出 `spk1`、`spk2` 时间段转写，**不降级到 MLLM**，`infrastructure/llm/asr.py`）；
4. **`[jev]`**：快速结构化决策模型（`infrastructure/llm/jev.py`，支持 `provider = "typesafe"` 官方原生 `/v1/systemone`、`provider = "openai"` 标准 `/chat/completions` + `response_format.type = "questions"` 及离线 `provider = "mock"`；内置连接池、并发信号量与指数退避重试）；
5. **`[embedding]`**：文本向量化模型（`infrastructure/llm/retrieval.py`）；
6. **`[rerank]`**：语义精排模型（`infrastructure/llm/retrieval.py`）。

密钥在文件里一律只写环境变量名（`api_key_env`），真实值从进程环境或 `.env` 读取，绝不入库。

### 2.1 阶段由代码声明

| 谁声明 | 怎么声明 | 现有的阶段 |
|---|---|---|
| 每种记忆类型 | `MemoryModel.stages`（类属性），自己定义有哪些步骤，约定以记忆类型开头 | 人生叙事：`life_timeline.style`（立意）、`life_timeline.write`（落笔，日和月、年上卷共用）、`life_timeline.revise`（修正）、`life_timeline.plan`（读取时的检索规划，web 进程调用）、`life_timeline.assign`（归事件）、`life_timeline.event`（事件梗概）、`life_timeline.story`（事件叙事）、`life_timeline.tidy`（整理）；<br>社交图谱记忆：`social_graph.extract`（线索提取与角色消歧）、`social_graph.write`（角色社交记忆卡）、`social_graph.tidy`（跨角色合并整理）、`social_graph.plan`（读取时的检索规划） |
| 每个清洗规则包 | 规则包里调模型的策略带 `stages`；理解是 `LlmUnderstander(generator, "observation.understand.<规则包>")` | `observation.understand.audio`、`observation.understand.transcript`、`observation.understand.agent_session`、`observation.understand.note`、`observation.understand.doc`、`observation.understand.image`、`observation.understand.video`、`observation.understand.file` |
| 人物 | `domain/graph/identify_prompts.STAGES`、`profile_prompts.STAGES` | `person.identify`（比对和复核共用）、`person.describe`（外貌、声音）、`person.profile.user`（本人的深度心理画像）；`domain/graph/interpretation/registry.STAGES`：`person.interpret.letter`（画像的第二层）|

加一种记忆类型：在 `stages` 里声明它的步骤，在模型配置的 `stages` 里给每个步骤配模型。

### 2.2 配置文件

```toml
[models.main]
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"
model = "gpt-4o-mini"

[models.writer]            # 继承 main，只改模型
base = "main"
model = "gpt-4o"

[stages]
default = { model = "main" }                       # 没单独配的阶段都用它
"life_timeline.write" = { model = "writer" }
"life_timeline.plan" = { model = "main", timeout_seconds = 6, max_retries = 0 }
```

| 字段 | 说明 |
|---|---|
| `models.<名字>` | 协议：`provider`（`openai` 默认 / `gemini` Google GenAI 原生 `v1beta` `:generateContent` / `mock`）；连接：`base_url`（`provider = "gemini"` 时可省，默认官方 `https://generativelanguage.googleapis.com/v1beta`；经网关代理时显式覆盖）、`api_key_env`、`auth_header`（`bearer` / `api-key` / `x-goog-api-key`；`openai` 默认 `bearer`，`gemini` 默认 `x-goog-api-key`）、`extra_headers`（服务商要求的额外请求头）；模型默认参数：`model`（请求里的模型名）、`temperature`、`max_tokens`、`extra_body`（如思考配置）；可靠性：`timeout_seconds`、`max_retries`、`concurrency`（每进程并发上限） |
| `models.<名字>.base` | 继承另一条配置，只改几项（字段覆盖，`extra_body` 合并），如同一个模型开 / 关思考各一条 |
| `stages.<阶段>` | `model`（必填）+ 这个阶段的覆盖项 `extra_body`、`max_tokens`、`temperature`、`timeout_seconds`、`max_retries` |
| `stages.default` | 没单独配的阶段都用它 |

- **Gemini 原生协议参数映射**（`provider = "gemini"`）：`system` 消息自动转为 `systemInstruction`，多轮对话与多模态块（`text`、`image_url`、`video_url`、`input_audio` 的内联 Base64 或外部 URI）转为 `contents`（`inlineData` / `fileData`），`temperature` 与 `max_tokens` 转为 `generationConfig.{temperature, maxOutputTokens}`。`extra_body` 支持官方 `thinkingConfig`（`thinkingBudget`、`thinkingLevel`、`includeThoughts`，驼峰或下划线写法均可）、`generationConfig`、`safetySettings`、`tools`、`cachedContent`，同时兼容跨协议简写 `reasoning_effort`（映射为 `thinkingLevel`，`none` 映射为 `thinkingBudget = 0`）与 `thinking = { type = "disabled" }`。

- **优先级**：阶段 > 模型 > 提示词自带的默认值；`extra_body` 从模型到阶段逐层合并。
- **启动校验**（配置有错，web 和 worker 都直接起不来）：字段写错、阶段引用了不存在的模型、`base` 引用不存在或成环、被阶段用到的模型密钥为空、代码声明的阶段既没单独配也没有 `default`。配了但没人声明的阶段只告警。没被任何阶段用到的模型不要求密钥。

### 2.3 示例配置

[`examples/config/`](../../examples/config/) 有 OpenAI、DeepSeek、Gemini、通义千问和 Ollama（本地部署）的示例。
写给人读的阶段（`life_timeline.write`、`.revise`、`.event`、`.story`、`person.profile*`）建议用强一些的模型；
读路径上的 `life_timeline.plan` 要快速失败（超时短、不重试，失败时退回按时间读）。思考模型的思考 token 也算在 `max_tokens`
里，太小会在思考中途截断（日志 `finish=length`）。

### 2.4 检索用的模型（`embedding`、`rerank` 两段）

代码：`infrastructure/llm/retrieval.py`（`OpenAIEmbedder`、`HttpReranker`、mock）。和生成模型同一个配置文件；web 和 worker 都装（web 检索、worker 写向量索引）。没配 `embedding` 时带问题读取不走语义检索；没配 `rerank` 时不精排。

| 段 | 默认 | 说明 |
|---|---|---|
| `embedding` | 例：`text-embedding-3-small`，`dimensions: 1536`；字段 `base_url`、`api_key_env`、`model`、`dimensions`、`query_instruct` 等 | `/v1/embeddings`，一次最多 16 段；问题按 `query_instruct` 写成 `Instruct: … Query: …`，超时 `query_timeout_seconds`（2 秒）、不重试；写索引时超时 `timeout_seconds`（10 秒）、重试 2 次。**改维度要重建向量索引**（Milvus 集合、数据库里的 `vectors` 表） |
| `rerank` | 例：Jina、Cohere、SiliconFlow 的 rerank 模型；`format`：`strings`（文档是字符串数组，默认）/ `objects`（`{id, text}`） | `/v1/rerank`，`instruct` 说明要判断什么；超时 2 秒、不重试 |

阶段的覆盖项另有 `timeout_seconds`、`max_retries`：`life_timeline.plan` 配成 6 秒、不重试（读路径上要快速失败，退回按时间读）。前面有网关时，读路径上的超时要低于网关的超时，否则模型慢时整个请求被网关切断。

### 2.5 快速结构化决策模型（`jev` 段）

代码：`domain/ports.py`（`QuestionSpec`、`DecisionModel`）、`infrastructure/llm/jev.py`（`OpenAIJevModel`、`MockDecisionModel`、`build_decision_model`）。用于记忆切面信噪比准入过滤与轻量结构化判别，作为模型配置中的必需段 `[jev]` 配置（`KRISTAL_LLM_PROVIDER=mock` 或仅使用 `OPENAI_API_KEY` 极简默认配置时自动回退至 `MockDecisionModel`；暂未部署独立决策模型的公有云配置可显式写 `provider = "mock"`）。

```toml
[jev]
base_url = "https://api.example.com/v1"
api_key_env = "JEV_API_KEY"
model = "jev"
timeout_seconds = 10
max_retries = 2
concurrency = 32
```

- **调用与返回协议**：复用通用 OpenAI 兼容 `/chat/completions`（`stream = false`），认证与额外头（`auth_header`、`extra_headers`）规则同 `models.*`；通过 `response_format` 声明结构化判别问题集（`type = "questions"`），`choices[0].message.content` 返回按问题键组织的 JSON 对象：
  - **`noul`（二元置信度判别，0–1）**：请求 `{ "type": "noul", "instructions": "..." }` → 返回 `{ "type": "noul", "noul": 0.96 }`；
  - **`choice`（多选一归类及概率分布）**：请求 `{ "type": "choice", "instructions": "...", "criteria": { "<选项键>": "<判定标准>", ... } }` → 返回 `{ "type": "choice", "choice": "<选项键>", "confidence": 1.0, "probabilities": { ... } }`；
  - **`score`（分档连续打分，0 至 N-1）**：请求 `{ "type": "score", "instructions": "...", "criteria": ["<0档说明>", ..., "<N-1档说明>"] }` → 返回 `{ "type": "score", "score": 2.98, "confidence": 0.98, "legend": { "0": "...", ... }, "probabilities": { ... } }`。
- **可观测与容错**：与 `OpenAICompatClient` 一致记录脱敏后的耗时、状态码及 Langfuse generation 埋点，超时/5xx 退避重试，429 抛 `RateLimited` 交由任务队列延迟重投。

### 2.6 视觉与视频多模态理解模型（`multimodal` 段，`* 必填`）

代码：`domain/ports.py`（`MediaDescribeInput`、`MediaDescriber`、`MediaClip`、`MediaAnalyzeInput`、`MediaAnalyzer`）、`infrastructure/llm/multimodal.py`（`SimpleMultimodalDescriber`、`SimpleMultimodalAnalyzer`、`CompositeMediaAnalyzer`）。专门承接**图片与视频**理解（单一职责，音频独立交由 §2.7 `[asr]` 处理）：
- **`SimpleMultimodalDescriber`**：为对话、文档内嵌的图片/视频块结合上下文补齐 `description`（单块异常记 `WARNING` 退化占位符，不中断正文成段）；
- **`SimpleMultimodalAnalyzer`**：将独立 `media/image` 与 `media/video` 解析为 `MediaClip[]`（图片输出紧凑视觉/OCR 文本；视频输出 `[start_ms, end_ms]` + 分镜内容 JSON；大视频在具备 `ffmpeg` 时从本地路径流式分窗降采样并发理解，原高清文件零损保留）。

### 2.7 语音转写与说话人分离模型（`asr` 段，`* 必填`）

代码：`infrastructure/llm/asr.py`（`DashScopeAsrAnalyzer`、`MockAsrAnalyzer`、`build_asr_analyzer`）。专门承接 **`media/audio` 裸音频转写与声纹级说话人分离**（不回退 MLLM）：
- 支持 `protocol = "dashscope_asr"`（百炼 `multimodal-generation/generation` 协议，如 `qwen-audio-3.1-asr-flash`）；
- 本机具备 `ffmpeg` 时自动将任意输入音频流式规整为 `16kHz 单声道 wav`（超 4.5 分钟自动分窗并发请求），默认传入 `speaker_diarization_enabled = true`；
- 解析词级时间戳与 `speaker_id`，按说话人切换点与自然停顿聚合为带精确 `[start_ms, end_ms]` 和 **`spk1`、`spk2`...** 代号的 `MediaClip[]`。

- **一处配置、全局复用 + 支持阶段精细覆盖**：
  - 未配置 `[multimodal]` 且未单配 `observation.describe.*` 阶段时，自动装配 `NoopMediaDescriber`（返回 `None`，观察层渲染 `Segment.text` 时自动回退为 `[图片]` / `[音频]` / `[视频]` 占位符，启动不报错）；
  - 配置 `[multimodal]` 后（可直接配置 `base_url` + `api_key_env` + `model` + `extra_body`，或通过 `base = "<models中的名字>"` 继承已有网关连接），所有多模态理解默认共用该模型；
  - 需要按模态拆分模型时，可在 `[stages]` 中按需覆盖 `"observation.describe.image"`、`"observation.describe.audio"`、`"observation.describe.video"`（优先级：`stages.<具体阶段> > [multimodal] > NoopMediaDescriber`）。
- **流式网关兼容（`stream = true`）**：部分多模态模型（如 Omni 系列处理 `input_audio` 时）要求请求体 `stream = true`。`OpenAICompatClient` 原生支持在 `stream = true` 时走 SSE 流式接收并自动拼接 `delta.content` 与末尾 `usage` 后同步返回完整文本。
- **应理解尽理解与失败自动退化**：统一用一套多模态理解器承接 `image` / `audio` / `video`（配了对象存储 S3 时音视频优先签外网只读 URL，本地无 S3 时走 Base64 并设默认 `max_media_mb = 50` 内存软护栏）。若文件超出软上限、格式损坏、时长超模型规格或模型调用报错，统一记 `WARNING` 日志并返回 `None`，下游自动退化为 `[图片]` / `[音频]` / `[视频]` 占位符，原文件 `blob_id` 完整保留在 `Segment.entries` 中，绝不中断 `Segment` 生产。

```toml
[multimodal]
base_url = "https://api.example.com/v1"
api_key_env = "OPENAI_API_KEY"
model = "gpt-4o-mini"
stream = false
max_tokens = 1024
extra_body = { modalities = ["text"] }
```

## 3. 失败怎么处理

| 情况 | 处理 |
|---|---|
| 网络错误、超时、5xx | 指数退避重试（最多 `MAX_RETRIES` 次） |
| 429 | 退避重试仍限速 → 抛 `RateLimited`，任务延迟 30 秒重投、不计失败次数，不占着 worker |
| 其他 4xx | 不重试（配置或请求有误），抛 `GenerationError` |
| 输出不是 JSON / 校验不过 | 先剥掉 ```json 包裹，取第一个完整的 JSON 对象；不合格时把上一次的输出和不合格的原因反馈给模型让它修改，最多三次，仍不合格抛 `GenerationError` |
| `GenerationError` | 任务失败交给队列重试，同一对象失败 5 次标记 failed（[pipeline.md §3.3](pipeline.md#33-失败和重试)） |

模型都在事务之外调用；调用失败不会写半截结果。

## 4. 日志

每次调用记完整的请求体（system、user 消息全文和模型参数）、第几次、状态码、耗时、返回全文、token 数（含思考 token）、`max_tokens`、思考强度、`finish_reason`；输出不合格时记原因和原文，通过后记解析出的结果。认证头不记，媒体 URL 去掉签名参数。同一份内容同时作为 generation 上报 langfuse，trace 由 `trace_id` 定（[observability.md](observability.md)）。思考模型不限思考强度时，一天的立意、落笔、修正加上月和年的汇总可能要十几分钟，大部分 token 是思考；按阶段配思考强度（`extra_body`）。

## 5. 提示词的约定

- 对所有素材类型通用，不提“录音”“转写”；素材类型由 `kind/subtype` 和各层 `context` 合并成的说明告诉模型。
- 人物只用代号：用户本人统一写 `{{me}}`（读取时按记忆类型的人称显示：第一人称“我”，旁观者视角统一显示“你”；本人的名字与别名只用于身份识别和消歧；每段第一次写到本人都写 `{{me}}`，不用“他”代替，同一段里主语没变的后续句子可以省略主语），其他人 `{{p_3}}`；不写名字和关系称谓；原话里的名字可以放在引号里。输出由 `PersonCodec` 校验：输入里没有的代号换成“某人”，引号外漏出来的名字换回代号。
- 引用素材用短标（`c1`、`d2`），不暴露真实 ID，解析后再换回。
- 叙事的写法见 [life-timeline.md](life-timeline.md)；人物画像的写法见 [concepts §8.7](../concepts.md#87-人物画像)，
  去 AI 味的清单两者共用一份（`domain/writing.py`）。
- 媒体输入（比对、描述）：一次最多 16 段 `【初值】`，音频统一截成 16k 单声道 wav，
  图片按框裁，视频有区间截段、没区间抽一帧；每段都是对象存储外网域名的签名 URL（模型服务通常访问不到内网域名）。
