# SaC Harness

面向 Search as Code 的最小 Python harness。参考 mini-swe-agent 的 Model / Agent /
Environment 划分，自己实现 Serper search 和 HTTP fetch。Python ≥ 3.11，基础文本功能零第三方运行依赖；本地 PDF 提取与图片校验使用可选依赖。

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
- `workspace/sources/`：成功调用的完整 JSON 快照（包括 fetch 全文）。
- `workspace/sources/index.jsonl`：查询、标题、URL 和快照位置；示例下一轮由此找回正文。
- `workspace/.sac/artifacts/`：原始搜索响应。
- `workspace/.sac/tools.sqlite3`：跨进程共享的工具计数和逐次结果。
- `traces/*.jsonl`：实际模型输入、工具 schema、响应、动作和返回观察。
- `tool_events.json`、`result.json`：工具记录导出与最终结果。

## 保留的范围

```text
sac_harness/
  agent.py         可选 Agent 循环、shell schema、execute_tool 分发入口
  environment.py   Environment 协议、回调适配器、本地开发执行器
  tools.py         Serper search、HTTP fetch、存储与工具预算
  archive.py       任务材料快照与跨进程共享索引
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
        text = page["content"]
        print(text[:500])
        print({"title": page["title"], "url": page["final_url"], "saved_path": page["saved_path"]})
```

`search` 通过 `POST https://google.serper.dev/search`，请求体 `{"q": ..., "num": ...}`，
请求头 `X-API-KEY` 调用 [Serper](https://serper.dev/)。`top_k` 限制 1–10。
默认请求 `2 * top_k` 条候选，过滤、去重后返回至多 `top_k` 条。
读取 `organic` 结果，返回标题、URL、snippet、稳定的 URL 哈希来源标识，并保存原始 JSON。
另提供两个最简图片检索接口：

```python
from sac_harness.tools import search_image, reverse_image

images = search_image("Eiffel Tower at night", top_k=5)
matches = reverse_image("https://example.com/public-image.jpg", top_k=5)
```

`search_image` 向 Serper `/images` POST `{"q": query, "num": fetch_limit}`，读取 `images`；
`reverse_image` 向 `/lens` POST `{"url": image_url, "num": fetch_limit}`，读取 `organic`。
两者默认也请求两倍候选，过滤、去重后保留至多 `top_k` 条。
两者的 `top_k` 均为 1–10，默认 5，使用同一个 `SERPER_API_KEY`。
反向搜索输入必须是后端可以访问的公开 HTTP(S) 图片 URL，不支持本地路径或上传。

两者沿用 `status`、`request_id`、`error`、`results` 和 `raw_path` 返回结构，结果字段为
`source_id`、`title`、`source`、`image_url`、`thumbnail_url`、`source_page_url`。
缺失的可选链接为空字符串；`source_id` 优先由来源页 URL 生成，无来源页时使用图片 URL。
原始响应自动保存。它们只返回链接，不下载图片、不向模型添加图像观察，也不做额外总结。

可通过 `SERPER_IMAGES_URL`、`SERPER_LENS_URL` 替换对应 endpoint。
新增工具分别有独立预算 `SAC_MAX_SEARCH_IMAGE`、`SAC_MAX_REVERSE_IMAGE`，默认各 20 次，
沿用 SQLite 跨进程计数及失败尝试计数；原有 search/fetch 预算不受影响。

`fetch` 统一读取网页、PDF 和常见栅格图片，不执行 LLM summarize，也不截断正文。
根据 URL 后缀选择分支，不额外发送 HEAD 请求；直接抓取模式也按响应类型识别图片/PDF。
无后缀资源在 Reader 模式下默认作为网页处理。

- 网页：默认 GET `http://127.0.0.1:18004/<目标URL>`，读取 Reader 的 `data.content`。
  `ENHANCED_READER_URL` 优先于 `JINA_READER_URL`；`JINA_API_KEY` 可用于认证。
  `reader_url=None` 或空 Reader 环境变量启用直接 HTTP 模式，HTML 做基础文本提取。
- 质量检查：空正文、Reader 标记的 blocked/anti_bot/empty、较短的验证码或访问拒绝页视为不可用。
  不对普通短文章设最低长度门槛；启发式检查不保证发现所有拦截页。
- 网页回退：主读取失败或正文不可用时调用配置的 Firecrawl；超时先沿用 K 次重试，
  最后一次主读取仍超时时尝试回退。
- PDF：下载并本地提取完整文本，成功时保留原文件；失败或文本为空时尝试 Reader，
  再按需回退 Firecrawl。没有本地 OCR；扫描版提取取决于外部服务。
- 图片：直接下载、Pillow 校验并保留原始文件，不缩放。
  当前未引入 deepsearch 的缩略图/来源页候选切换、Wikimedia 缓存或 SVG 栅格化。

运行 `python -m pip install -e ".[media]"` 安装 PDF 和图片可选依赖。
缺少 PDF 依赖时可回退外部读取；图片缺少依赖返回 `missing_dependency`。
Firecrawl 是可选服务：设置 `FIRECRAWL_SCRAPE_URL` 为完整 POST scrape 地址，
或仅设置 `FIRECRAWL_API_KEY` 使用 `https://api.firecrawl.dev/v1/scrape`。
均未设置时不启用。自建 SDK 可传入 `firecrawl_url`、`firecrawl_api_key`、`reader_api_key`。
认证请求禁用重定向；密钥不写入材料与调用日志。

文本返回 `kind="text"` 和完整 `content`；图片返回 `kind="image"`、`content=None`。
`local_path` 指向下载图片或本地提取成功的原始 PDF，网页与外部提取结果通常为 None。
`resolved_via` 表示读取路径；发生回退时增加 `fallback_reason`。
图片下载不会自动将图片作为视觉输入送给模型；调用下述 `view_image` 主动展示。
模型应先检查 `status` 和 `kind`，再处理正文或文件路径。

二进制文件保存在 `sources/files/<request_id>.<ext>`，关闭 JSON 自动归档也会保存。
`SAC_MAX_RESOURCE_BYTES` / `[tools].max_resource_bytes` 控制二进制下载上限，默认 20 MB。
普通文本、Reader/API 响应仍受 `max_response_bytes` 控制，默认 2 MB；超限报错，不截断。
一次 fetch 尝试可包含下载、Reader、Firecrawl 多个 HTTP 请求；预算按外层 fetch 尝试计数，
不是按内部 HTTP 请求逐个计数。所有阶段仍受 shell 总超时约束。

`fetch` 默认返回完整正文，并自动将结果存为任务材料 JSON 快照（见下一节）。
如需额外导出为指定的纯文本文件，同时指定开关与路径：

```python
page = fetch(url)  # content 是完整正文；saved_path 为自动存档；text_path 为 None
page = fetch(url, save=True, save_path="pages/article.txt")
# 仍返回完整 content，同时将相同正文写入 UTF-8 文件
```

相对路径以 SDK 的 workspace 为基准，绝对路径按指定位置写入；自动创建父目录，覆盖同名文件。
`save=True` 仅用于文本额外导出；图片已保存为 `local_path`，指定文本导出返回 `invalid_argument`。
未提供有效路径，或关闭保存却提供路径，也返回 `invalid_argument`。
返回信息包含 `source_id`、`title`、`final_url`、`content_type`、`text_chars`、`saved` 和 `text_path`。
`saved` / `text_path` 只描述额外纯文本导出，不描述自动存档。保存的是提取正文，不是原始 HTML。
调用计数和元数据日志仍写入 SQLite，但其中不重复保存正文。

## 看图片：`view_image(path)`

`fetch` 下载图片后，通过 Python SDK 主动把它展示给当前 agent 模型：

```python
from sac_harness.tools import fetch, view_image

result = fetch("https://example.com/photo.jpg")
if result["status"] == "ok" and result["kind"] == "image":
    view_image(result["local_path"])  # 无需 print，也无需额外原生 tool 注册
```

也可以先用 Pillow 裁剪或缩放、保存新图片，再调用 `view_image`。
相对路径以 `SAC_WORKSPACE` 为基准，没有该变量时使用当前工作目录。
该函数返回 `queued=True` 和路径、尺寸等元数据；模型要等本轮 shell 结束才能看到图片。
不是调用额外视觉模型生成描述，而是把图片作为视觉输入交给当前模型。

实现使用每轮独立的文件通道，不把 Base64 打印到 stdout：

1. `LocalEnvironment` 为 shell 创建临时目录并注入 `SAC_IMAGE_OBSERVATIONS`。
2. `view_image` 校验并读取本地图片，将图片快照写入该目录。
3. 命令结束后，环境收集图片到返回结果的 `images`，随后清理临时目录。
4. Agent 保留文本 tool 消息与图片元数据；等本轮所有 tool 响应齐全后，
   追加包含图片 `image_url` data URL 的 user 消息，交给下一轮模型。

文本继续受普通输出上限约束，图片单独收集，不会被 stdout 截断。
图片在调用时就取快照；随后修改或删除原文件不会改变已提交的图片。
本轮没有调用 `view_image` 就不会产生图片输入，也不会复用上一轮的临时通道。
对话历史和轨迹会保留已展示图片，因此长轨迹仍会累积视觉上下文和存储开销。

需要 `.[media]` 可选依赖和支持图片输入的模型服务。
当前固定上限为每个 shell action 4 张、每张编码前 5 MB；输入文件最大 20 MB、4000 万像素。
超限请先裁剪或缩放。PNG/JPEG/WebP 保留原数据，其他 Pillow 可读格式取第一帧转 PNG。
此处没有直接展示 PDF 的功能；可以先自行渲染为图片再展示。

外部 `FunctionEnvironment` 不会自动获得宿主机文件读取能力。适配器需要在沙盒内部
创建 `ImageObservationChannel`，注入其 `env`，命令结束后把 `collect()` 的结果合并进执行结果。
内置 Agent 自动接收这些附件；若外部框架自行管理循环，使用
`sac_harness.observations.split_observation(observation, tool_call_id)` 获取文本 tool 消息与图片内容块。
先添加全部 tool 响应，再将图片块放进后续 user 消息。仅将观察结果 `json.dumps` 成字符串不会启用视觉。
没有活动图片通道时，`view_image` 会明确报错。

## 并行批量调用 `.many()`

单次调用保持不变，模块级四个工具均增加同步批量入口，无需自己创建线程池或写 async：

```python
from sac_harness.tools import search, fetch, search_image, reverse_image

queries = ["query A", "query B"]
batches = search.many(queries, top_k=5, concurrency=2)
for item in batches:
    if item["status"] == "ok":
        print(item["input"], item["results"], item["saved_path"])
    else:
        print(item["input"], item["error"])

urls = [hit["url"] for item in batches if item["status"] == "ok" for hit in item["results"]]
# 分批处理较大的列表；这里仅取本次批量上限以内的候选。
pages = fetch.many(urls[:32], concurrency=2)
for page in pages:
    if page["status"] == "ok":
        print(page["input"], page["saved_path"], page["content"][:500] if page["kind"] == "text" else page["local_path"])

images = search_image.many(["query A", "query B"], top_k=5)
matches = reverse_image.many(["https://example.com/public-image.jpg"], top_k=5)
```

返回 `list[dict]`，每项为 `{"input": 原输入, **单次调用结果}`，按输入顺序排列，
不是按完成时间排序；保留重复输入，各自执行、计数、存档。独立 query 的结果不会自动融合或跨项去重。
`top_k` 对每个 query 生效，超额获取、过滤、超时重试沿用单次接口。
预期的服务失败或单项无效输入（如空 query）返回对应错误，不丢弃其他项的成功结果。
整体参数错误（如输入不是字符串列表、top_k 无效、超过批量上限）在派发前抛出 `ValueError`；
意外程序异常仍传播，不伪装成正常搜索失败。

每项独立使用网络超时 T 与重试 K，排队时间不消耗其网络超时；外层 shell 总时间仍生效。
批量函数等待各项结束后返回，完成的材料会逐项存档。每次实际请求尝试照常占用预算；
预算不足时部分项返回 `budget_exceeded`，并发时不保证哪个输入先取得剩余额度。
`fetch.many()` 对文本返回完整正文，对图片返回本地文件路径，并返回各自存档路径，不接受共享的 `save_path`，避免并发覆盖。
空列表返回 `[]`，不调用后端。

```toml
[tools]
max_concurrency = 5
max_batch_size = 32
```

可用 `SAC_MAX_CONCURRENCY`、`SAC_MAX_BATCH_SIZE` 覆盖。`concurrency=None` 使用配置上限；
显式值只能为 1 到该上限的整数。上限针对一次 `.many()`，不是跨进程、跨 rollout 的全局限流。
列表或元组均可；较大的集合由调用方分批。自建 SDK 实例使用
`sdk.search_many(...)`、`sdk.fetch_many(...)`、`sdk.search_image_many(...)`、`sdk.reverse_image_many(...)`；
模块也导出同名函数，分别与 `search.many` 等指向同一个实现。

## 自动存档与跨轮复用

默认对 `search`、`search_image`、`reverse_image`、`fetch` 的成功结果自动存档。
每次调用生成独立快照，重复抓取同一 URL 不覆盖旧内容；这不是缓存，仍会发起网络请求。
空搜索结果也会存档；错误尝试只记录调用日志，不作为成功材料加入索引。

```text
workspace/sources/
  index.jsonl                 # 固定入口，每行一条简短材料说明
  search_<request_id>.json     # 查询参数、时间、完整返回候选及原始响应路径
  page_<request_id>.json       # URL、标题、时间、完整正文及返回元数据
```

成功结果增加 `saved_path` 和 `index_path`（绝对路径）。快照结构为
`{"tool": ..., "inputs": ..., "saved_at": ..., "result": ...}`。
索引记录 `path`、`kind`、`tool`、`request_id`、时间；搜索记录 query、有效 query、结果数，
反向搜图记录输入图片 URL；网页记录原始/最终 URL、标题、正文字符数和来源 ID。
标题取 Reader 返回值或 HTML title，无法取得时为空，不调用额外模型推断。
索引通过 SQLite 写锁序列化更新，JSON 快照和 JSONL 索引均采用临时文件原子替换。

模型需要打印路径和简短说明，主模型才能直接知道它保存了什么：

```python
page = fetch(url)
if page["status"] == "ok":
    print({"title": page["title"], "url": page["final_url"],
           "saved_path": page["saved_path"],
           "evidence": page["content"][:500] if page["kind"] == "text" else page["local_path"]})
```

下一轮独立 Python 进程可以使用返回路径，或先查固定索引：

```python
import json
from pathlib import Path
entries = [json.loads(line) for line in Path("sources/index.jsonl").read_text(encoding="utf-8").splitlines()]
pages = [entry for entry in entries if entry["tool"] == "fetch"]
page = json.loads(Path(pages[-1]["path"]).read_text(encoding="utf-8"))["result"]
text = page["content"]  # 完整正文，无需重新 fetch
```

以上相对索引路径假设当前目录就是 workspace。提示词已加入存档和打印路径的说明。
可在 `[tools]` 配置 `auto_save = false`，或用 `SAC_AUTO_SAVE=0` 覆盖，关闭 sources 快照与索引；
此时 `saved_path`、`index_path` 为 None，显式纯文本导出仍可用。
既有搜索原始响应和调用计数日志独立保留，不受此开关影响。

共同字段：`status: "ok" | "error"`、`request_id`、`error`。
错误有 `missing_api_key`、`rate_limit`、`timeout`、`budget_exceeded`、
`unsupported_content_type` 等。仅超时会按下面的配置重试，没有隐藏 LLM 调用，失败不抹去已消耗的尝试。
默认响应体上限 2 MB，超限返回错误，不会截断后冒充完整正文返回。

## Query 清理、超额获取与结果过滤

环境变量控制 query 清理，默认关闭：

```bash
export SAC_SANITIZE_SEARCH_QUERY=1
export SAC_SEARCH_FETCH_MULTIPLIER=2
export SAC_SEARCH_BLOCKED_DOMAINS=example.com,blocked.test
```

开启清理后，`search`、`search_image` 使用与 deepsearch 相同的规则：将标点替换为空格，
再合并空白；若清理后为空则保留去除首尾空白后的原 query。不调用 LLM，保留中文及 Unicode 词字符。
这会改变 `site:`、引号、连字符等搜索语法；关闭时原样传递 query。反向搜图的 URL 不受影响。
调用日志同时记录原 query 和 `effective_query`；成功返回也带有 `effective_query`。

三个搜索接口均按 `min(100, top_k * search_fetch_multiplier)` 请求候选（默认倍数 2），
然后按后端原顺序过滤无效条目、非 HTTP(S) 链接、带凭据的链接以及配置的屏蔽域名，最后去重取前 k 条。
屏蔽域名包括其子域名，默认列表为空。图片结果会检查图片、缩略图和来源页 URL。
网页以网页 URL 去重；图片优先以图片 URL 去重，无图片时用来源页 URL，同一页面的不同图片可保留。
URL 去重仅统一主机大小写、默认端口、空路径并忽略 fragment；保留路径和 query，不做语义去重。
无效单条结果被跳过；顶层响应结构无效仍报错。原始响应归档不做删改。

倍数也可在 `sac-tools.toml` 的 `[tools]` 中设置 `search_fetch_multiplier = 2`，环境变量优先。
设为 1 可关闭超额获取。成功结果的 `requested_results` 记录实际请求的候选数量；
后端可能返回更少或忽略数量参数，过滤后不足 k 条时返回实际数量，不自动追加分页请求。
一次超额搜索仍是一条网络请求、占用一次对应工具预算；超时重试按前述规则分别计数。

## 网络超时与重试

四个 SDK 工具统一支持超时重试。编辑 `sac-tools.toml`：

```toml
[tools]
timeout_s = 20   # T：每次网络尝试的超时秒数
max_retries = 2  # K：首次失败后最多重试次数；0 表示不重试
```

模块级函数通过 `SearchTools.from_env()` 加载配置：优先读取 `SAC_TOOLS_CONFIG` 指定的文件，
否则尝试当前工作目录的 `sac-tools.toml`；没有默认文件时使用 T=20、K=2。
`SAC_TOOL_TIMEOUT_S`、`SAC_TOOL_MAX_RETRIES` 可覆盖文件值。显式指定但不存在的配置文件会报错。
每轮从不同 workspace 启动 Python 时，建议通过环境变量传入配置文件的绝对路径。
直接构造 `SearchTools(...)` 则使用构造参数，不自动读取文件。

最多发送 K+1 次请求，只重试超时，不重试认证失败、限流、其他网络错误、空结果或无效响应。
超时后立即重新尝试，不附加等待。每次重试都独立消耗对应工具预算，并保存在 SQLite 日志中；
返回结果的 `attempt` 表示本次 SDK 调用的尝试序号。预算耗尽时提前停止。
Reader 默认也使用 T；现有构造参数 `reader_timeout_s` 仍可单独覆盖。

T 传给标准库 HTTP 客户端，是网络阻塞操作超时，不是整次调用的严格墙钟截止时间。
外层 shell 和 Agent 总时间仍然生效；连续超时时需给外层留出 K+1 次尝试的时间和处理开销。
同一 Python 进程会缓存默认 SDK，修改配置后需新建 SDK 或启动新进程。

## 接入真实后端

把包复制到执行环境或安装到现有环境：

```bash
python3 -m pip install -e .
```

通过你们的环境配置注入 `SERPER_API_KEY`（填写官方 Key）、每条 rollout 独立的 `SAC_WORKSPACE`，以及可选的
`SAC_MAX_SEARCH`、`SAC_MAX_FETCH`。不要把真实 key 写入代码或提交到 Git。
`.env.example` 只是示例，不会自动读取。搜索默认 endpoint 是官方 Serper 地址，Reader 仍使用原来的中转配置；测试显式替换为临时模拟服务。优先使用 `SERPER_SEARCH_URL`，兼容旧的 `SAC_SEARCH_ENDPOINT`；Reader 优先使用 `ENHANCED_READER_URL`，其次 `JINA_READER_URL`。

一个 rollout 中跨轮复用 workspace；新 rollout 使用新 workspace。SQLite 中首次创建的预算
持续生效，重新创建 SDK 不会重置额度。并发搜索可直接用 `search.many(...)`。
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

Reader HTTP 等待超时默认随 T 配置。若实际设 T=330、K=2，需要为最多三次尝试
配置足够的 `AgentConfig(shell_timeout_s=..., wall_timeout_s=...)`；多次 fetch 的总预算需按任务调整。
现成框架拥有循环时也需提高其工具超时。开发默认 60 秒 shell 上限仍会优先截断长请求。

容器内的 127.0.0.1 指向容器自己，无法直接使用宿主机的隧道；部署时必须让隧道与 SDK
处于同一网络环境，或配置平台提供的可达中转地址。本项目不自动修改服务器或启动远程服务。
健康检查：`http://127.0.0.1:18082/healthz` 和 `http://127.0.0.1:18004/healthz`。
按提供的文档，Firecrawl 密钥池尚为空，Reader fallback 可能失败。
