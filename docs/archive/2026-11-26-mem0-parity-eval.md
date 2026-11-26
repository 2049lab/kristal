> 已归档（2026-11-26）：方案已接受并实现，脚本见 benchmarks/locomo/parity.py。

# 接入验证：Kristal + mem0 对比原生 mem0（LoCoMo 子集）

- 状态：accepted
- 作者：Kristal
- 要解决的问题：确认 mem0 经 Kristal 接入后效果没有打折。同一批数据、同样的 mem0 版本和模型，Kristal + mem0 的答题准确率应当和原生 mem0 持平。

## 1. 范围

**做**：一个最小的评测脚本；LoCoMo 的 1–2 段对话（约 150–300 道题，类别 1–4）；Kristal + mem0 和原生 mem0 各跑一遍，对比结果。

**不做**：全量 LoCoMo、其他评测集、和别家框架的对比、调参冲分。这些放在之后的评测工作里。

## 2. 公平对比：只让"Kristal 的接入路径"不同

| 项 | 两边都一样 |
|---|---|
| mem0 | 同一个版本（2.2.1），同样的 `infer = true`、`top_k = 30`、检索阈值 |
| 抽取模型、向量模型 | 都走 Kristal 的模型桥接：同一个 `mem0.extract` 模型、同一个 embedding（原生 mem0 也替换掉它的 llm 和 embedding_model，否则连不上要求自定义请求头的网关） |
| 作答 | 同一个作答模型、同一份作答提示词：问题 + 检索到的记忆（带记忆的时间） |
| 评分 | 同一个评委模型，用 mem0 论文的评分提示词（`ACCURACY_PROMPT`，引用最多），判 CORRECT / WRONG |

**两边不同的地方**（也就是要验证的部分）：

| | 原生 mem0 | Kristal + mem0 |
|---|---|---|
| 写入 | 每次会话一次 `add`（`user_id` = 这段对话），消息写成 `[时间] 说话人: 内容` | 每次会话一条 Item（`conversation/chat.im`），走 Kristal 的清洗、切段、理解，再由适配器按段批量 `add` 进命名空间 |
| 检索 | `memory.search(问题, filters={"user_id": …})` | Kristal 的上下文包（`context(user, 问题)`）里 mem0 那一节的命中 |

## 3. 数据转换

- **数据**：`locomo10.json`（snap-research/locomo，CC BY-NC 4.0），脚本下载到被 gitignore 的目录，不入库。
- **用户**：每段对话一个 Kristal 用户，账号域 `bench`。`speaker_a` 是用户本人（写入前把本人的名字设成他的名字），`speaker_b` 是一个人物（写入时带名字）。原生 mem0 用同样的映射：A 是 user、B 是 assistant，内容前写说话人名字，和 mem0 官方评测脚本一致。
- **时间**：会话时间（如 "1:56 pm on 8 May, 2023"）作为发生时间。LoCoMo 没有时区，按 `+00:00` 处理；每句话依次加 10 秒，保证顺序。
- **图片**：带图片的轮次，两边都把 `blip_caption` 写成文字（`[分享了一张图片：…]`）。
- **适配器的一处改动**：基类 `to_messages` 现在对用户本人的话不写名字。LoCoMo 的问题会直呼双方的名字，所以改成知道本人名字时也写上（`[时间] Caroline: …`）。这对所有外部框架都更好：抽出的事实主语明确。

## 4. 输出和指标

- 每道题一行结果：问题、类别、标准答案、检索到的记忆、生成的答案、评委判定、检索耗时。存在 `benchmarks/results/`（被 gitignore）。
- 汇总：按类别和总体的准确率（LLM 评委），附 F1；写入阶段的模型调用次数；检索耗时 p50 / p95。
- Kristal 这边额外检查：每条命中都能溯源到段；没有授权的 app 读不到任何 mem0 内容。

## 5. 判断"接入成功"的标准

1. 两边都没有报错，所有题都有结果；
2. Kristal + mem0 的总体准确率和原生 mem0 相差不超过 **3 个百分点**（子集只有一两百道题，这是随机波动的量级），任何一个类别都不明显落后；
3. 溯源、权限检查全部通过。

如果明显落后，按题对比两边检索到的记忆，找出是哪一步（切段批量、消息格式、时间、命名空间）造成的。

## 6. 目录和运行

- 新建顶层目录 `benchmarks/`（`AGENTS.md` 要求新增顶层目录先讨论）：`benchmarks/locomo/`（下载、转换、两种写入和检索、作答、评分、汇总），以及共用的模型调用。数据和结果目录被 gitignore。
- 运行：`python -m benchmarks.locomo.parity --conversations 0,1 --config local/kristal.toml`。模型都按 Kristal 的模型配置选（新增阶段 `bench.answer`、`bench.judge`）。

## 7. 待定

1. 目录放在 `benchmarks/`（新顶层目录），还是 `scripts/bench/`？
2. 作答模型和评委模型用 MAAS 上的哪个？文献里主流是作答 GPT-4.1-mini、评委 GPT-4o-mini；MAAS 上没有的话选一个强一点的固定下来，比如作答用 deepseek-v4.1-flash、评委用 gemini-4-neon。
3. 子集：第 0、1 两段对话可以吗？
