# Search as Code Harness

轻量 Search as Code harness：模型通过 shell 运行 Python，调用 Serper 搜索与网页读取 SDK，保存中间文件与调用轨迹。

代码、安装说明及接口说明见 [sac-harness/README.md](sac-harness/README.md)。

```bash
cd sac-harness
python3 -m unittest discover -s tests -v
python3 -m examples.offline_demo
```

离线测试不需要 API Key 或模型服务。真实搜索需配置 `SERPER_API_KEY`；模型推理通过现有 HTTP 服务接入。

参考 mini-swe-agent 的核心设计，改编部分的许可证与来源见 [THIRD_PARTY_NOTICES.md](sac-harness/THIRD_PARTY_NOTICES.md)。
