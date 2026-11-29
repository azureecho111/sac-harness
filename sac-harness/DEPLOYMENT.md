# AutoDL 模型服务

目标 SSH：`ssh -p 44472 root@connect.westc.seetacloud.com`。密码不存入项目。

服务器部署目录：`/root/autodl-tmp/sac-deploy`。

- 项目：`sac-harness/`
- 模型：`models/Qwen3-8B/`
- Python 环境：`venv/`
- 启动脚本：`start_model.sh`
- 服务日志：`model.log`
- 私有运行配置：`runtime.env`（仅服务器存在，权限 600）

## 填写官方 Serper Key

登录服务器后编辑 `/root/autodl-tmp/sac-deploy/runtime.env`：

```bash
SERPER_API_KEY='在这里填写你的真实Key'
SERPER_SEARCH_URL='https://google.serper.dev/search'
MODEL_BASE_URL='http://127.0.0.1:8000/v1'
MODEL_NAME='sac-model'
```

在执行 harness/SDK 的同一终端加载：

```bash
set -a
source /root/autodl-tmp/sac-deploy/runtime.env
set +a
cd /root/autodl-tmp/sac-deploy/sac-harness
```

此文件不会自动加载；若框架在容器中执行 SDK，须由框架注入相同环境变量。
Serper Key 用于搜索，与模型服务无关，启动模型不需要它。

## 请求模型

服务只监听服务器本机 `127.0.0.1:8000`，模型别名 `sac-model`。
在服务器运行 `python -m examples.model_smoke` 检查普通回答和工具调用回合；
该测试不会执行模型生成的命令。

本机连接时另开隧道：

```bash
ssh -N -p 44472 -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:18000:127.0.0.1:8000 root@connect.westc.seetacloud.com
```

然后使用 `HTTPModel(base_url="http://127.0.0.1:18000/v1", model="sac-model")`。
推理适配器位于 `sac_harness/model.py`，可传给现有 `Agent`。

## 维护

模型进程独立于 SSH 会话运行，但服务器关机后需重新启动。启动前先检查
`curl http://127.0.0.1:8000/health`，不要重复启动占用同一端口或 GPU：

```bash
cd /root/autodl-tmp/sac-deploy
nohup bash start_model.sh > model.log 2>&1 < /dev/null &
echo $! > model.pid
```

当前文本部署上下文 8192，并发上限 2；真实并行评测需再测资源和吞吐。
Reader 仍是独立服务，本次模型部署不安装旧服务器上的 Jina/Enhanced Reader。
若需要 fetch，需配置可达 `JINA_READER_URL`；也可显式使用
`SearchTools(..., reader_url=None)` 进行基础 HTTP 抓取。
模型生成的任意代码仍应在现有沙盒中执行，而不是直接在 GPU 宿主机运行。
