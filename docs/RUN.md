# 项目启动方式

## 使用 Docker 启动

项目自带 [docker-compose.yml](../docker-compose.yml) 和 [code/Dockerfile](../code/Dockerfile)，镜像基于 `python:3.13-slim`：

```bash
docker compose up -d --build
```

打开 <http://127.0.0.1:5000>。说明：

- `config/`、`data/`、`work/` 挂载自宿主机，朋友设定、LLM 配置、记忆和工作空间文件在删除容器后仍然保留
- 工作空间 `work/` 挂载到容器 `/work`；支线可以在这个目录内读写文件、执行命令
- 配置 JSON 放在 `config/`；对话记录、日历事项（含记忆）和定时任务保存在 SQLite `data/friend.db`，提炼记录用 JSON，看板正文和备份用纯文本，格式见 [配置与记忆](FRIEND-CONFIG.md) 与 [代码信息](CODE.md)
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
- 启动时会把旧版 `data/main.json`、`data/sessions/*.json`、`data/archive/*.json`、`data/calendar/*.json` 和 `data/tasks.json` 自动迁移进 `data/friend.db`，并把旧文件改名为 `*.migrated`（不会重复导入）；之前留下的 `.bak` 确认不用后可以手动删除

## 本机直接运行

```powershell
python code/main.py
```

默认只监听 `127.0.0.1:5000`，参数见 `python code/main.py --help`。

## 登录保护

默认不启用登录（启动日志会提示「登录：未启用」），适合只监听本机的场景。
需要登录时，在 `.env` 或系统环境中配置（系统环境变量优先）：

1. 生成密码哈希（交互输入，不接受命令行明文密码）：

   ```powershell
   python code/main.py --hash-password
   ```

2. 命令会输出类似下面的一行，把它追加到 `.env`，并设置用户名：

   ```dotenv
   AIFRIEND_USERNAME=admin
   AIFRIEND_PASSWORD_HASH='scrypt$32768$8$1$...$...'
   ```

   哈希中的 `$` 在 `.env` 中要用单引号包住；如果使用系统环境变量或 Docker Compose 的
   变量插值，也要注意是单引号或正确转义。修改后重启服务（Docker 执行
   `docker compose up -d` / `docker compose restart`）。

- 密码使用带随机盐的 scrypt 哈希校验；磁盘上只有你自己保存的密码哈希，服务不会把明文密码写入
  `config/`、`data/` 或日志。`AIFRIEND_PASSWORD` 仅作为系统环境的兼容项：启动时读入内存立即
  计算哈希，随后从服务进程环境移除（避免被工作空间命令或 MCP 子进程继承），不会持久化；
  仍推荐 `AIFRIEND_PASSWORD_HASH`，不要为了方便把明文密码写进 `.env`。
- 只设置 `AIFRIEND_PASSWORD_HASH` 或 `AIFRIEND_PASSWORD` 时，用户名默认 `admin`；只设置
  `AIFRIEND_USERNAME` 或哈希格式错误会让启动直接失败，避免误以为已经开启登录。
- 登录后使用 HttpOnly、SameSite=Lax 的会话 Cookie，默认 7 天有效；会话只存在服务进程内存中，
  重启服务或点击「退出登录」后需要重新登录。连续输错密码会在当前客户端临时限流。
- 浏览器 Cookie 不按端口隔离。每个服务实例会使用带独立随机后缀的 Cookie 名，所以同一台机器上
  用不同端口启动的多个实例（例如按上文再开一个朋友）可以在同一个浏览器里分别登录、同时在线：
  在一个实例登录或退出不会把另一个实例登出；每个实例重启后只需重新登录它自己。登录配置或密码
  在实例间互不影响，各自读取自己的环境变量 / `.env`。
- 通过 HTTPS 反向代理访问时建议设置 `AIFRIEND_COOKIE_SECURE=1`。客户端经代理的
  `X-Forwarded-Proto: https` 访问时，服务也会自动给 Cookie 加 `Secure`。
- 页面只有一个统一入口（`/` 及 `/planner`、`/settings`、`/knowledge`），手机和电脑同一套地址。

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
- `test_blackboard.py` 覆盖看板存储；`test_tools.py` / `test_web.py` 覆盖看板工具与接口
- `test_streaming.py` 覆盖异步分叉与结果回调，`test_scheduler.py` 覆盖定时任务与日历提醒推送
- `test_history_archive.py` 覆盖 SQLite 历史会话存储、只读 API 与 `list_history_sessions` / `read_history_session` / `search_conversation_history` 工具；`test_main_session.py` 验证唯一主会话（首次打开才新建、重启复用、旧并行会话迁移）；`test_session_levels.py` 覆盖主会话层级 1 / 历史层级 2、`/new`、`distill` 与编辑带来的历史层级 +1、以及工具 / 接口的层级过滤；`test_calendar.py` / `test_scheduled_tasks.py` 覆盖 SQLite 日历 / 定时任务的逻辑删除与回收站彻底删除
- `test_mcp.py` 用测试用的本地 stdio / Streamable HTTP 假服务器覆盖 MCP 握手、工具调用、配置脱敏与工具注册；`test_web.py` 覆盖 MCP 设置接口
- Windows 上如果临时目录不可写，把 `TEMP` / `TMP` 指到项目内的可写目录再跑
