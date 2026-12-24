# 项目启动方式

## 使用 Docker 启动

项目自带 [docker-compose.yml](../docker-compose.yml) 和 [code/Dockerfile](../code/Dockerfile)，镜像基于 `python:3.13-slim`：

```bash
docker compose up -d --build
```

打开 <http://127.0.0.1:5000>。说明：

- `config/`、`data/`、`work/` 挂载自宿主机，朋友设定、LLM 配置、记忆和工作空间文件在删除容器后仍然保留
- 工作空间 `work/` 挂载到容器 `/work`；支线可以在这个目录内读写文件、执行命令
- 配置、本次会话、提炼记录和日历（含记忆）用 JSON，小黑板正文和备份用纯文本，格式见 [配置与记忆](FRIEND-CONFIG.md)
- `code/` 以 bind mount 挂载，改完代码执行 `docker compose restart` 即可生效
- MCP 的 stdio 服务器命令也在容器里执行，需要先在镜像 / 容器中安装对应运行环境（默认 `python:3.13-slim` 没有 Node.js / `npx`）；MCP 配置文件 `config/mcp.json` 随 `config/` 挂载自动持久化，也可以在设置页「MCP 工具」里填写
- 一个容器只跑一个朋友。默认使用根目录的 `config/`、`data/`；再开一个朋友时换目录和端口：

  ```powershell
  $env:FRIEND_NAME='alice'; $env:FRIEND_DIR='friends/alice'; $env:APP_PORT='5001'
  docker compose up -d
  ```

  `FRIEND_NAME` 决定容器名和 compose 项目名，`FRIEND_DIR`（相对仓库根目录）决定这位朋友的
  配置与数据目录：`friends/alice/config`、`friends/alice/data`，首次启动时自动创建。

- 换端口：`docker compose up -d` 前设置 `$env:APP_PORT='8080'`；局域网访问再设置
  `$env:APP_BIND='0.0.0.0'`
- 日志：`docker compose logs -f`；调试时在 `.env` 设置 `AIFRIEND_LOG_LEVEL=DEBUG`；停止：`docker compose down`
- 容器内的 `127.0.0.1` 是容器自身。LLM 跑在宿主机时，`config/llm.json` 的接口地址要写
  `http://host.docker.internal:11434`（Ollama）、`http://host.docker.internal:1234`（LM Studio）
  或对应端口
- 可选的 `.env` 存在时会自动注入容器（仅在没有已保存配置时生效）
- 容器默认使用 `Asia/Shanghai` 时区；宿主机在其他时区时，在 `.env` 里设 `TZ=时区名`
  （例如 `TZ=Europe/Berlin`），然后重新 `docker compose up -d`
- 启动时不会读取或自动迁移旧格式文件；之前留下的 `.bak` 确认不用后可以手动删除

## 本机直接运行

```powershell
python code/main.py
```

默认只监听 `127.0.0.1:5000`，参数见 `python code/main.py --help`。

## 测试

每个测试文件都是独立的 `unittest` 模块，可以直接运行：

```powershell
python code/tests/test_streaming.py
python code/tests/test_web.py
```

全部跑一遍：

```powershell
Get-ChildItem code/tests/test_*.py | ForEach-Object { python -u $_.FullName }
```

- 测试只使用临时目录和随机空闲端口，不依赖外部 LLM 服务
- `test_context_blocks.py` 覆盖「系统提示词 + 本次会话」的拼装与稳定性（记忆不再自动注入）
- `test_blackboard.py` 覆盖小黑板存储；`test_tools.py` / `test_web.py` 覆盖小黑板工具与接口
- `test_streaming.py` 覆盖异步分叉与结果回调，`test_scheduler.py` 覆盖定时任务与日历提醒推送
- `test_history_archive.py` 覆盖历史会话归档读取、继续 / 删除 / 只读 API 与 `list_history_sessions` / `read_history_session` 工具；`test_new_conversation.py` 验证开启新会话不再自动总结或主动发消息
- `test_mcp.py` 用测试用的本地 stdio / Streamable HTTP 假服务器覆盖 MCP 握手、工具调用、配置脱敏与工具注册；`test_web.py` 覆盖 MCP 设置接口
- Windows 上如果临时目录不可写，把 `TEMP` / `TMP` 指到项目内的可写目录再跑
