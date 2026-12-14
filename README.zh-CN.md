<p align="center"><a href="README.md">English</a> · <strong>简体中文</strong></p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/kristal-banner.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/kristal-banner-light.svg">
  <img alt="Kristal · 一段记忆，多个切面" src="docs/assets/kristal-banner-light.png" width="100%">
</picture>

**Kristal 是面向 AI 的开源一体化上下文与长期记忆框架。** 它把对话整理成时间线与人物关系图，让应用按场景获取上下文，并沿着每条记忆找到原文。

<p align="center">
  <a href="#快速上手">快速上手</a> ·
  <a href="#工作原理">工作原理</a> ·
  <a href="#公开评测">公开评测</a> ·
  <a href="#http-服务">HTTP 服务</a> ·
  <a href="docs/README.md">文档</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/kristal-flow.gif">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/kristal-flow-light.gif">
  <img alt="助手会话、文件、网页抓取结果、消息和录音从下方汇入 Kristal。晶体旋转，Mem0、Graphiti、Hindsight、社交图谱和时间线依次点亮。选中的记忆汇成一个上下文包向上输出。" src="docs/assets/kristal-flow-light.gif" width="100%">
</picture>

每个切面代表一种记忆。应用只需一次请求，就能按需组合多个切面，取回一份 `ContextPackage`。

## 快速上手

使用 Python 3.11 或 3.12。下面的示例在本地使用 SQLite 和确定性模拟模型，无需 API 密钥。

```bash
pip install kristal
```

```python
from kristal import Kristal

with Kristal(llm_provider="mock") as k:
    note = "周五，我要和设计师小林一起评审新版首页。"
    k.add([{"role": "user", "content": note}], user_id="alex", external_id="review-1")
    if not k.flush():
        raise TimeoutError("等待记忆生成超时")
    ctx = k.context("alex", "周五有什么安排？", memory_types=["life_timeline"])
    for hit in ctx["sections"][0]["memories"][:1]:
        print(hit["content"], k.trace("alex", hit["memory_id"])["items"])
```

示例会打印当天的记忆及其原始记录。`flush()` 等到首批记忆可读，月度和年度总结、画像等任务继续在后台运行。`flush(full=True)` 可以一并等待这些任务。数据默认保存在 `~/.kristal`。

**当前为预览阶段（pre-alpha）**，API 可能变化。内置提示词目前生成中文叙事。要使用真实模型，设置 `OPENAI_API_KEY`，把示例中的 `Kristal(llm_provider="mock")` 换成 `Kristal()`，或自行[配置模型](#配置与部署)。

## 工作原理

Kristal 的名字来自晶体。每个**切面**都从同一份素材里提取不同的信息。读取时，应用通过配方选择当前任务需要的切面，把相关记忆组装成一份[上下文包 `ContextPackage`](docs/data-model.md#contextpackage)。这就是“观测坍缩”。

1. **统一接入。** 聊天（`conversation/chat.*`）、助手会话（`conversation/agent.session`）、转写（`conversation/transcript.*`）和带转写的音视频（`media/recording.*`）进入共享观察层。应用可以在会话中附带文件和抓取的网页文本。单独写入的文档可以存储和溯源，暂不生成记忆。
2. **按切面构建记忆。** `life_timeline` 按日、月、年和事件组织叙事，`social_graph` 记录人物、关系与共同经历。不同切面可以为共享人物名录和用户画像提供素材。每段素材进入哪些切面，取决于部署配置与写入应用允许范围的交集。
3. **按需读取。** 应用可以提问、指定时间范围或选择配方。Kristal 对跨切面召回的记忆进行重排，按类型分组返回。配方不能扩大读取权限。

### 扩展记忆切面

| 切面 | 接入方式 |
| --- | --- |
| Mem0 | 本地库用 `pip install "kristal[mem0]"` 安装，也可通过 HTTP 接入 |
| Hindsight | 连接已运行的 HTTP 服务，无需额外客户端依赖 |
| Graphiti | 安装 `pip install "kristal[graphiti]"` 并连接 FalkorDB 或 Neo4j |
| 自定义 | 实现并注册 [`MemoryModel`](src/kristal/domain/memory/base.py) |

[外部适配器](docs/internals/external-memory.md)默认关闭，启用后由各框架负责存储与检索。带问题查询多个外部切面时，可在配方中开启 `dedup` 合并相似结果。数字不一致或肯定与否定相冲突的记忆会分别保留。同时开启 `conflict_segments` 后，若不同切面对同一段原文的提取结果存在这类分歧，应用可以取回有权查看的原文进行核对。

### 跨应用共享与审计

使用 `k.app("notes")` 切换到同一账号域内的另一个应用。读取范围、可见性（`once`、`session`、`app`、`domain`）和显式授权共同决定访问权限。需要确认的内容会在 `withheld` 中返回票据。审计记录可查访问历史，`trace()` 可从原生记忆追溯到分段和原始记录。注销用户时也会清理其在外部记忆库中的命名空间。

## 公开评测

| 数据集 | 题数 | 原始 LLM 评判 | 证据复核后 |
| --- | ---: | ---: | ---: |
| LoCoMo-10 · ACL 2024 | 1,540 | **90.91%**（1,400 题） | **95.19%**（1,466 题） |
| LongMemEval-S · ICLR 2025 | 500 | 待公布 | 待公布 |

本次 LoCoMo 使用 `full` 配置，覆盖第 1 至 4 类问题。模型最初判为错误的 140 题中，核对证据后有 66 题改判为正确，23 题因证据不足仍计为错误。复核分数仅对应这次运行。

LongMemEval-S 每个样本的助手会话历史约为 11.5 万个 token。[评测与复现指南](benchmarks/README.md)列出了各项配置、离线试跑命令，以及 MeetingQA、GroupMemBench 和 PerLTQA 的运行方式。

## HTTP 服务

在新终端启动本地演示。下面的命令缩短了后台处理的等待时间。服务在后台运行，下一步请在同一终端执行，以便读取刚生成的管理令牌。

```bash
pip install "kristal[server]"
export KRISTAL_ADMIN_TOKEN="$(openssl rand -hex 32)"
KRISTAL_LLM_PROVIDER=mock KRISTAL_PIPELINE_SILENCE_SECONDS=2 \
  KRISTAL_PIPELINE_DEBOUNCE_SECONDS=1 KRISTAL_PIPELINE_ASSIGN_DELAY_SECONDS=2 \
  kristal serve --host 127.0.0.1 --port 8000 &
server_pid=$!
```

等服务就绪后，在同一终端运行下面的 Python 示例。它会注册名为 `notes` 的演示应用，再由 `KristalClient` 自动用 HMAC-SHA256 签名。每个应用只需注册一次，服务只在创建密钥时显示一次 SK，请妥善保存 AK/SK。

```python
import os
import time
import httpx
from kristal import KristalClient

base = "http://127.0.0.1:8000"
app = httpx.post(
    f"{base}/admin/v1/apps",
    headers={"X-Admin-Token": os.environ["KRISTAL_ADMIN_TOKEN"]},
    json={"app_id": "notes", "name": "Notes", "owner": "demo", "account_domain": "home"},
    timeout=10,
).raise_for_status().json()["data"]

with KristalClient(base, ak=app["ak"], sk=app["sk"]) as client:
    client.add([{"role": "user", "content": "周五评审新版首页。"}], user_id="alex")
    for _ in range(30):
        if client.memories("alex")["memories"]:
            break
        time.sleep(1)
    else:
        raise TimeoutError("等待记忆生成超时")
    print(client.context("alex", "周五有什么安排？")["sections"])
```

打开 `http://127.0.0.1:8000/workbench` 在只读工作台查看记忆，或访问 `http://127.0.0.1:8000/docs` 浏览交互式 API 文档。演示结束后，在原终端运行 `kill "$server_pid"` 停止服务。

## 配置与部署

在 `kristal.toml` 中按阶段指定兼容 OpenAI 接口的模型。以下示例为时间线写作单独指定模型，密钥从环境变量读取。

```toml
[models.main]
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"
model = "gpt-4o-mini"

[models.writer]
base = "main"
model = "gpt-4o"

[stages]
default = { model = "main" }
"life_timeline.write" = { model = "writer" }

[embedding]
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"
model = "text-embedding-3-small"
dimensions = 1536
```

库模式使用 `Kristal("kristal.toml")`，服务模式运行 `kristal --config kristal.toml serve`。配置按构造参数、环境变量、TOML、默认值的顺序生效。

- **单机**使用单进程、SQLite、本地文件和进程内队列。
- **多副本**需要 MySQL、Redis Streams 和兼容 S3 的对象存储。可用 `kristal worker` 独立运行后台任务，按需启用 Milvus 和 Langfuse。
- `pip install "kristal[all]"` 包含服务端、基础设施集成、中文辅助工具和 Mem0。Graphiti 需单独安装。

[文档](docs/README.md) · [API](docs/api.md) · [模型示例](examples/config/) · [TOML 模板](kristal.toml.template) · [环境变量](.env.template) · [参与贡献](AGENTS.md) · [MIT 许可](LICENSE)
