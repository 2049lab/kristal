# BEAM 评测协议（核实记录 + 我们的执行规范）

BEAM（ICLR 2026，"Beyond a Million Tokens"）的官方评测流程，按官方代码逐条核实后记在这里，以后评测 BEAM 以本文为准，不再重复调研。
官方实现有变化时更新本文，并在 §6 记一笔。

- 论文：https://arxiv.org/abs/2510.27246
- 官方仓库：https://github.com/mohammadtavakoli78/BEAM（核实于 2026-11-26，`main` 分支）
- 数据：HuggingFace `Mohammadta/BEAM`（100K / 500K / 1M）、`Mohammadta/BEAM-10M`
- 第三方排行榜：https://aimemorybenchmark.com/benchmarks/beam（各家口径不一，见 §5）

## 1. 数据

| 档位 | 文件 | 大小 | 对话数 | 每段对话（均值） |
|---|---|---|---|---|
| 100K（论文记作 128K） | `data/100K-00000-of-00001.parquet` | 5.4 MB | 20 | 用户、助手各 144 条消息，107 轮 |
| 500K | `data/500K-00000-of-00001.parquet` | 34.0 MB | 35 | 各 544 条，416 轮 |
| 1M | `data/1M-00000-of-00001.parquet` | 66.2 MB | 35 | 各 1067 条，842 轮 |
| 10M | `BEAM-10M: data/10M-0000{0,1}-of-00002.parquet` | 343.8 MB | 10 | 各 10435 条，约 7757 轮；10 个子剧情 |

每段对话一行，字段：

| 字段 | 内容 | 能不能交给记忆系统 |
|---|---|---|
| `chat` | 会话列表；每次会话是消息列表，消息有 `role`、`content`、`id`、`index`、`question_type`、`time_anchor` | **只有这个能** |
| `user_profile`、`conversation_plan`、`narratives`、`conversation_seed`、`user_questions` | 生成数据用的人设、剧情规划、标签 | **不能**：等于答案底稿 |
| `probing_questions` | 考题（Python 字面量字符串，用 `ast.literal_eval` 解析）：10 种能力各 2 道 | **不能**：只给作答和评分用 |

- `time_anchor`：只在每次会话的第一条消息上，格式 `March-15-2024`，是这次会话的日期。
- 用户消息末尾带 `->-> 1,2` 这样的编号（会话序号, 轮次），官方原样保留在 `content` 里，没有专门处理。
- 每道题除了 `question`，有 `rubric`（评分要点列表，评分用）；还有 `answer` / `ideal_response` / `ideal_summary`、
  `source_chat_ids`、`key_facts_tested`、`difficulty` 等，**评分只用 `rubric`**。

## 2. 官方的作答

`src/answer_probing_questions/`：

- **长上下文基线**：整段对话作为消息历史交给模型，再问题。
- **RAG 基线和 LIGHT**：检索 k=5 个片段（`retrieval_config_default`），用 `src/prompts.py` 的 `answer_generation_for_rag` 作答：

  ```
  You are an assistant that MUST answer questions using ONLY the information provided in the context below.
  STRICT INSTRUCTIONS: 1. Answer ONLY based on the provided context 2. Do NOT use your internal knowledge
  CONTEXT: <context>
  QUESTION: <question>
  ANSWER REQUIREMENTS: - Be direct and concise - Only output the answer to the question without any explanation
  RESPONSE:
  ```
- 作答模型温度 0。论文报了多种作答模型（GPT-4.1-mini、Llama、Qwen 等），**官方没有规定作答模型**。
- 作答出错时，官方把错误信息当作答案记下、照常评分（等于 0 分）。

## 3. 官方的评分

`src/evaluation/run_evaluation.py`、`compute_metrics.py`、`report_results.py`：

- **评委模型**：`gpt-4.1-mini`，温度 0（`src/llm.py` 的 `gpt_llm`，`run_evaluation` 的 `model=gpt_llm`）。
- **逐条评分要点打分**：对 `rubric` 的每一条，用 `unified_llm_judge_base_prompt`（`src/prompts.py`）问评委这个回答是否满足这一条，
  评委返回 JSON 的 `score`：1.0 完全满足 / 0.5 部分满足 / 0.0 不满足。提示词要点：按语义判断、数字日期等价形式算对、
  不看语气和长度、答非所问记 0。**只替换 `<rubric_item>` 和 `<llm_response>`，不把问题本身交给评委。**
  JSON 解析失败时用 `json_repair` 修复后再读。
- **一道题的分数** = 各条要点分数的平均（`float`，0.5 照计，不取整）。
- **事件排序**（`event_ordering`）另算：
  1. 把回答按换行切成列表；
  2. 用评委把回答里的每一项和参考事件对齐（`align_with_llm`）；
  3. 算 Kendall tau-b（`scipy.stats.kendalltau`，`variant="b"`），归一化为 `tau_norm = (tau_b + 1) / 2`；
     缺失或多出的项排在末尾并列。
  
  同时也会算 F1、`final_score = tau_norm × F1` 和逐条要点分，但**报表用的是 `tau_norm`**。
- **汇总**（`report_results.py`）：每段对话按能力取平均（事件排序用 `tau_norm`，其余用逐条要点分）；
  再对所有对话取平均，得到 10 种能力各自的分数。总分 = 10 种能力的平均。

## 4. 我们的执行规范

1. **数据**：官方 parquet，全部对话、全部题目，不挑题、不改题。
2. **写入**：只写 `chat`。每次会话写成一条 `conversation/agent.session`，发生时间取这次会话的 `time_anchor`
   （按 UTC 00:00），会话内的消息依次加 10 秒保证顺序；`->->` 编号和官方一样原样保留。
3. **作答**：用官方的 `answer_generation_for_rag` 提示词，`<context>` 换成 Kristal 交给作答模型的内容：上下文包
   （按记忆类型分节、带时间）+ 用户本人的画像（评测脚本经公开的人物接口取，见下）。温度 0。
4. **画像**：评测脚本经 `person(user, "me")` 取 Kristal 生成的画像，拼进 `<context>`。画像是 Kristal 从对话里生成的记忆，
   不是数据集里的 `user_profile`。
5. **评分**：照搬官方的评分提示词、逐条要点、事件排序的 tau-b 对齐、汇总方式；评委模型用官方的 `gpt-4.1-mini`、温度 0。
   拿不到时如实写明换成了哪个模型，结果标为“非官方评委”。
6. **不碰测试集调参**：改进只在能力层面；需要调参时，用另一档的数据或单独留出的对话做验证。
7. **全部留档**：每道题的检索内容、作答、评委逐条判定、各组配置和模型版本都保存，可以复跑。

## 5. 公开分数的口径（2026-11-09 排行榜）

各家用的作答模型、评委模型、题目范围都不同，竞争对手替别人测的分数通常偏低，对比时要看清口径。
除排行榜网站自己的产品 Past（自报 92.08 / 89.63 / 90.65 / 85.03）外，各档最好的成绩：

| 档位 | 最好成绩 | 其他参照 |
|---|---|---|
| 100K | Mastra 83.3（自报） | Cognee 79.0（自报，只测了 20 题）、Mem0 70.41（他测）、普通检索 32.3、整段塞进上下文 24.0 |
| 500K | Hindsight 71.1（自报） | Honcho 64.9 |
| 1M | Mastra 80.6（自报） | Hindsight 73.9、Mem0 64.1 |
| 10M | Exabase 68.0（自报） | Cognee 67.0、Mastra 66.4、Hindsight 64.1、Mem0 48.6、整段塞进上下文 10.4 |

## 6. 核实记录

- 2026-11-26：按官方仓库 `main` 分支核实 §1–§3。第三方实现的出入：Kimi 的 Vendor Verifier 说要点分数取整（0.5 记 0）、
  事件排序全对才给 1 分，和官方代码不符；Honcho 的实现用 tau-b，和官方一致。以官方代码为准。
