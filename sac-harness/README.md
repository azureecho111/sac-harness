# SaC Harness

面向 Search as Code 的最小 Python harness。参考 mini-swe-agent 的 Model / Agent /
Environment 划分，自己实现 Serper search 和 HTTP fetch。Python ≥ 3.11，零第三方运行依赖。

## 先运行测试与示例

在本目录运行，无需 API Key、Docker 或模型服务：

```bash
python3 -W error::ResourceWarning -m unittest discover -s tests -v
python3 -m examples.offline_demo
```

集成测试和示例需要允许监听 `127.0.0.1` 临时端口，所有 HTTP 请求均发往本机。
示例使用脚本模拟模型决策，执行真实 bash、独立 Python 进程、HTTP 请求和文件读写，
不代表真实模型的检索质量。示例输出保存在 `runs/offline-*/`：

- `workspace/searches.json`：两个并行搜索的结果。
- `workspace/evidence.json`：下一轮 fetch 得到的文件路径和来源。
- `workspace/.sac/artifacts/`：原始搜索响应、网页原始响应、抽取后的全文。
- `workspace/.sac/tools.sqlite3`：跨进程共享的工具计数和逐次结果。
- `traces/*.jsonl`：实际模型输入、工具 schema、响应、动作和返回观察。
- `tool_events.json`、`result.json`：工具记录导出与最终结果。

## 保留的范围

```text
sac_harness/
  agent.py         可选 Agent 循环、shell schema、execute_tool 分发入口
  environment.py   Environment 协议、回调适配器、本地开发执行器
  tools.py         Serper search、HTTP fetch、存储与工具预算
tests/             单元测试和真实本机 HTTP 集成测试
examples/          不消耗额度的完整流程示例
```

没有模型推理服务、训练器、benchmark 评分器、交互式 CLI 或 Docker 调度器。
mini-swe-agent 的复用来源和删减说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 工具契约

模型仅需一个工具：`shell(command, timeout_s)`。文件修改、读取、筛选、并行搜索均通过
模型生成的 Python/bash 表达。每次调用启动新 shell，文件保留，变量和 `cd` 状态不保留。
命令字符串中的 `cd /workspace && python script.py` 在同一 shell 内执行。

模型生成的 Python 可调用：

```python
from sac_harness.tools import search, fetch

result = search("Search as Code", top_k=5)
if result["status"] == "ok" and result["results"]:
    page = fetch(result["results"][0]["url"])
    if page["status"] == "ok":
        from pathlib import Path
        text = Path(page["text_path"]).read_text(encoding="utf-8")
        print(text[:500])
```

`search` 通过 `POST https://google.serper.dev/search`，请求体 `{"q": ..., "num": ...}`，
请求头 `X-API-KEY` 调用 [Serper](https://serper.dev/)。`top_k` 限制 1–10。
读取 `organic` 结果，返回标题、URL、snippet、稳定的 URL 哈希来源标识，并保存原始 JSON。
此版本未接入 Serper 的其他搜索类型。

`fetch` 默认 GET `http://127.0.0.1:18004/<目标URL>`，设置 `Accept: application/json`，读取 `data.content`，保留 `resolved_via`。Reader 负责服务端 fallback，客户端不另行切换。

显式传入 `SearchTools(..., reader_url=None)` 才启用旧的直接 HTTP 抓取模式：支持 HTML、文本和 JSON。HTML 去除
script/style 等内容后保存全文，返回路径和最多 1500 字符的 preview；完整文本不自动进入模型上下文。
这是基础 HTML 文本提取，不是完整浏览器或高质量正文识别器。PDF、图片和需要 JavaScript
渲染的页面暂不支持。不同重定向 URL 会产生不同来源 ID，调用方可用 `final_url` 对齐。

共同字段：`status: "ok" | "error"`、`request_id`、`error`。
错误有 `missing_api_key`、`rate_limit`、`timeout`、`budget_exceeded`、
`unsupported_content_type` 等。没有隐藏重试和隐藏 LLM 调用，失败不抹去已消耗的尝试。
默认响应体上限 2 MB，超限返回错误；preview 截断与下载上限是两个独立机制。

## 接入真实后端

把包复制到执行环境或安装到现有环境：

```bash
python3 -m pip install -e .
```

通过你们的环境配置注入 `SERPER_API_KEY`（填写官方 Key）、每条 rollout 独立的 `SAC_WORKSPACE`，以及可选的
`SAC_MAX_SEARCH`、`SAC_MAX_FETCH`。不要把真实 key 写入代码或提交到 Git。
`.env.example` 只是示例，不会自动读取。搜索默认 endpoint 是官方 Serper 地址，Reader 仍使用原来的中转配置；测试显式替换为临时模拟服务。优先使用 `SERPER_SEARCH_URL`，兼容旧的 `SAC_SEARCH_ENDPOINT`；Reader 优先使用 `ENHANCED_READER_URL`，其次 `JINA_READER_URL`。

一个 rollout 中跨轮复用 workspace；新 rollout 使用新 workspace。SQLite 中首次创建的预算
持续生效，重新创建 SDK 不会重置额度。并发搜索可直接用 `ThreadPoolExecutor` 调用 `search`。
计数单位是一次 SDK 调用尝试，包括参数错误、网络失败；到达预算后的拒绝不新增计费尝试记录。
`request_id` 对应调用尝试，不表示服务商一定已收费。失败或中断后的计数不会自动退还。

## 接入现成推理和评测框架

如果现成框架已经负责循环，只复用工具定义、提示词和分发函数：

```python
from sac_harness.agent import TOOLS, SYSTEM_PROMPT, execute_tool
from sac_harness.environment import FunctionEnvironment

# existing_execute 由已有框架实现，签名为 (command, *, timeout_s)。
# 返回 output、returncode、timed_out、truncated。
environment = FunctionEnvironment(existing_execute)
observation = execute_tool(environment, tool_name, tool_arguments)
```

如果框架只提供模型请求，使用可选 `Agent`：

```python
from sac_harness.agent import Agent, AgentConfig

class ExistingModelAdapter:
    def query(self, messages, *, tools, timeout_s):
        # 这里接你们已有的推理请求，返回 assistant message 字典。
        # 请求超时必须由推理 client 实际执行。
        return existing_model_request(messages=messages, tools=tools, timeout_s=timeout_s)

agent = Agent(ExistingModelAdapter(), environment, config=AgentConfig(max_steps=20))
result = agent.run(task, trace_dir=controller_trace_directory)
```

这些接入片段展示接口，`existing_*` 需替换为你们已有框架的函数，不是已接通的具体服务。
模型消息采用 `role/content/tool_calls` 格式，参数是 JSON；纯文本最终回答代表结束。
纯文本代码块模型需由模型适配器先转换成动作。当前版本不实现 streaming 或多模态图片观察。

框架继续负责：容器创建/回收、资源及网络限制、模型服务、评测打分。每个环境安装 SDK，
执行产生的路径必须在该环境内可读。远程框架自行采集 `.sac` 工具事件及 artifacts；
控制端的 Agent trace 目录应放在模型无法写入的位置。

## 隔离和预算边界

`LocalEnvironment(..., allow_host_execution=True)` 用于可信开发命令，或放在已有沙盒内部使用。
它直接执行宿主机命令，workspace 只是工作目录，**不构成安全隔离**。任意模型代码应放进
现有隔离环境。该执行器清理普通进程组，不能约束主动脱离 session 的进程。

HTTP timeout 是网络操作的等待超时；完整命令还有 shell timeout。外部 environment 回调必须
真正终止超时的远程进程，不能只结束本机 `docker exec` 客户端。

SQLite 解决正常并发调用的共享计数，不防止模型修改数据库、绕开 SDK 或读取环境中的 API Key。
正式 RL 如果要求不可绕过的预算和凭证隔离，需要让已有平台提供代理服务与网络限制；本项目
没有把本地日志宣称为可信计费或防作弊系统。fetch 的目标网络访问范围也由平台控制。

## 后续接入验收

1. 配置官方 Serper Key 和可达 Reader，执行一次 search → fetch，检查真实返回结构和网页可读性。
2. 对接你们的模型 client 和现成环境，用一个真实模型完成同样流程。
3. 在框架沙盒中并发运行两个 rollout，验证工作区隔离、预算和超时后的进程清理。
4. 导出模型 trace、内部工具事件和网页快照，再接已有评测与 SFT 数据流水线。

离线测试能证明接口与状态流程，不替代以上真实服务及框架集成验收。

## 可选：旧 AutoDL Reader 中转连接（非模型服务器）

在运行 SDK 的同一台机器建立隧道（密码在终端交互输入，不保存在项目中）：

```bash
ssh -N -p 20892 -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -L 127.0.0.1:18082:127.0.0.1:18080 \
  -L 127.0.0.1:18004:127.0.0.1:8004 \
  root@connect.westc.seetacloud.com
```

Reader HTTP 等待超时默认 330 秒。运行真实 Reader 时建议
`AgentConfig(shell_timeout_s=360, wall_timeout_s=900)`；多次 fetch 的总预算需按任务调整。
现成框架拥有循环时也需提高其工具超时。开发默认 60 秒 shell 上限仍会优先截断长请求。

容器内的 127.0.0.1 指向容器自己，无法直接使用宿主机的隧道；部署时必须让隧道与 SDK
处于同一网络环境，或配置平台提供的可达中转地址。本项目不自动修改服务器或启动远程服务。
健康检查：`http://127.0.0.1:18082/healthz` 和 `http://127.0.0.1:18004/healthz`。
按提供的文档，Firecrawl 密钥池尚为空，Reader fallback 可能失败。
