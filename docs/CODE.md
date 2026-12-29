# 项目代码信息

## 存储格式

- **配置用 JSON**：`config/friend.json`（朋友设定 / 系统提示词）、`config/system.json`（系统设定：发送消息快捷键、是否动态更新会话标题）、`config/memory.json`（记忆设置：小黑板内容长度）、`config/llm.json`（仅 LLM 后端）、`config/rag.json`（独立的 Embedding 接口地址 / 密钥 / 模型与 RAG 开关）、`config/mcp.json`（外部 MCP 服务器列表，含环境变量 / 请求头时文件权限为 600）
- **SQLite 数据库**：`data/friend.db`（标准库 `sqlite3`）保存**全部对话记录**（`sessions` + `messages` 表）、**日历**（`calendar_events` 表）和**定时任务**（`scheduled_tasks` 表），外加 `meta` 表。旧版 `data/main.json`、`data/sessions/*.json`、`data/archive/*.json`、`data/calendar/YYYY-MM.json`、`data/tasks.json` 会在首次启动时自动迁移并改名为 `*.migrated`，之后只读写 SQLite。`code/core/sqlite_store.py` 负责建表与短连接，`code/core/conversation_store.py` 负责会话、消息与搜索
- **长期记忆在这个 agent 自己的日历里**：SQLite `calendar_events` 表中 `type=memory` 的事项，按日期记录；保存时标题放预览、超长内容放备注。`data/memory.md` 不再读取或写入
- **小黑板用纯文本**：`data/blackboard.txt` 保存正文原文；`data/blackboard.meta.txt` 用 `键=值` 文本保存更新时间与写入者；每次编辑前把旧正文备份到 `data/blackboard-backups/blackboard-<时间>.txt`。旧 `data/blackboard.json` 首次读取时迁移为 txt，原文件改名为 `.json.migrated`
- **会话与消息（SQLite）**：`sessions` 表一行一个会话（`id`、`kind=live|archive`、`title`、`started_at`、`archived_at`、`updated_at`、`deleted_at`、`memory_session_id`、`level`），`messages` 表一行一条消息（`session_id`、`id`、`seq`、`role`、`content`、`timestamp`、`hidden`、`kind`、`data` JSON）。消息的 `steps` / `reasoning` / `attachments` / `options` / `tool_arguments` 等全部保存在 `data` JSON 里。`hidden=true` 的后台事件默认不进聊天历史，页面用 `include_hidden=1` 单独展示。`distill` 的压缩摘要是主线里一条 `role=ai`、`kind=distill_summary` 的可见消息，`data.distill` 记录 `time`（对应提炼记录）、`source_ids`（被压缩的原消息 id）、`source_count` / `content_count`、`archived_session_id` 与 `level`
- **唯一主会话 + 会话层级**：聊天永远使用 `main`（`kind=live` 只有这一条）。聊天页没有新建按钮 / 左侧会话列表，`/api/sessions/new`、`/api/sessions/delete`、`/api/history/sessions/continue` 等接口已删除；网页不再发送 `session_id`（接口仍接受缺省 / `main`，其它 id 返回 404）。发送 `/new` 或 `POST /api/chat/new` 会主动开启新会话：当前主会话归档为历史层级 2，全部旧历史层级 +1，`main` 清空消息、换新的 `memory_session_id` / `started_at`、层级重置为 1。`main` 只在第一次打开（或旧主会话被逻辑删除后再次打开）时由 `ensure_main_session()` 创建，之后每次打开复用同一条。旧版遗留的非 `main` live 会话在 `ensure_schema()` 中一次性转为 `kind=archive`（消息保留，可被历史工具读取）。`sessions.level`：主会话恒为 1，历史会话按新旧为 2、3、4……（越大越旧；旧库升级时按 `archived_at / updated_at` 从新到旧分配 2、3、4……）。`ConversationStore.advance_levels(reason)` 把全部历史会话（含回收站）层级 +1，由 `/new`、`distill` 与 `POST /api/context/conversation` 的实际修改触发；`start_new_main_conversation()` 负责 `/new` 的原子操作（旧主会话归档为层级 2、旧历史 +1、主会话重置为层级 1）。`get_current_session()`、`/api/history` 的 `session` 与历史工具结果都带 `level` / `current_level` / `level_summary`
- **会话逻辑删除**：`sessions.deleted_at` 非空即已逻辑删除（消息仍保留在 SQLite）。删除主会话后旧会话改名为 `deleted-main-<时间>` 留在已删除列表，下次打开时才会新建空白 `main`（沿用原层级）。设置页「已删除会话」页面可查看已删除会话原文并手动**彻底删除**（`DELETE` 会话，消息级联删除）。模型工具与搜索都看不到已删除会话
- **聊天附件**：`data/uploads/<id>.bin` 存二进制，`<id>.json` 存名称、MIME、类型和大小；消息里的 `attachments` 只保存元数据
- **对话提炼记录**：`data/distill/<YYYYMMDD-HHMMSS>.json`（`{"提炼": 总结, "原内容": [原消息...], "level": 2, "session_id": "main", "summary_message_id": 摘要消息 id, "source_message_ids": [原消息 id...], "source_count": 原消息数, "source_start": 起始序号, "source_end": 结束序号, "archived_session_id": 归档会话 id}`）。`level` 是对应的历史层级，同秒冲突追加序号；归档完成后补写 `archived_session_id`。旧记录没有来源字段时仍可读取
- **知识库**：`data/knowledge/` 保存原文 Markdown/文本；`data/knowledge_catalog.json` 保存稳定文档 ID、标题、源文件、时间与 `deleted_at` 逻辑删除标记；`data/rag_index.json` 保存向量索引（向量由独立的 Embedding 服务生成，与 LLM 适配器无关）
- **历史会话归档**：归档会话是只读的 `kind=archive` 会话行（`main-<YYYYMMDD-HHMMSS>` 或旧版 `s-...`）。`GET /api/history/sessions` 列出未删除归档摘要（带 `level`），`GET /api/history/sessions/<id>` 读取完整消息；网页不再有继续 / 载入历史会话的入口
- **这个 agent 自己的日历（SQLite）**：`calendar_events` 表含 `type`（`user` 与用户相关 / `friend` agent 自己 / `memory` 记忆，或自定义分类文本）、`date`、`time`、`notes`、`remind_minutes`、`reminded_at`、`acknowledged_at`、`deleted_at`；记忆事项不提醒。删除（工具或页面）只写 `deleted_at`（逻辑删除），不再显示 / 提醒；`GET /api/calendar/events` 额外返回 `deleted_events` 给日程页回收站，用户在页面上 `POST /api/calendar/events/purge` 才真正删除。页面仍可编辑事项；**模型工具只有新增 / 查询 / 删除，没有修改工具**
- **定时任务（SQLite）**：`scheduled_tasks` 表（`next_run_at`、`deleted_at`、最近执行记录 `runs` JSON）；删除只写 `deleted_at`，不再执行；日程页回收站显示 `deleted_tasks`，用户可 `POST /api/tasks/purge` 彻底删除。页面仍可编辑任务；**模型工具只有新增 / 查询 / 删除，没有修改工具**
- **分叉记录用 Markdown**：`data/branches/<时间>.md`
- **工作空间文件**：`work/`（Docker 挂载到 `/work`，可用 `AIFRIEND_WORKSPACE` 覆盖）
- 旧格式 `friend.md` / `llm.md` / `memory.json` / `memory.md` 不会被读取，也不会自动迁移

## 项目结构

```text
.
├── code/                          # 全部代码
│   ├── main.py                    # 启动入口
│   ├── core/
│   │   ├── ai_friend.py           # 消息拼装、异步分叉、工具循环、RAG、后台事件
│   │   ├── archive_store.py        # 会话（归档）摘要、详情、模型转录、逻辑删除与彻底删除接口
│   │   ├── conversation_store.py   # SQLite 会话/消息存储、搜索、归档、逻辑删除、彻底删除
│   │   ├── sqlite_store.py         # SQLite schema、短连接、事务、迁移辅助
│   │   ├── attachments.py        # 聊天附件存储与多模态内容块
│   │   ├── cancellation.py       # 停止生成的取消令牌
│   │   ├── blackboard.py          # 小黑板（纯文本 data/blackboard.txt，编辑前自动备份）
│   │   ├── calendar.py            # 这个 agent 自己的日历事项与提醒（SQLite，逻辑删除/彻底删除）
│   │   ├── context_budget.py      # token 估算、按预算截断
│   │   ├── distill_store.py       # 对话提炼记录（按时间存盘的提炼结果与原消息）
│   │   ├── friend_profile.py      # 朋友资料（config/friend.json）
│   │   ├── system_settings.py     # 系统设定（config/system.json：发送快捷键、动态会话标题开关）
│   │   ├── llm_settings.py        # LLM 配置（config/llm.json）
│   │   ├── rag_settings.py        # 独立 Embedding/RAG 配置（config/rag.json）
│   │   ├── logging_utils.py       # 统一日志配置、脱敏预览
│   │   ├── mcp.py                 # MCP 客户端：stdio / Streamable HTTP、配置管理、工具映射
│   │   ├── auth.py                # 单用户登录：scrypt 密码哈希、内存会话、失败限流
│   │   ├── memory.py              # 记忆块渲染、操作日历里的记忆事项、唯一主会话（SQLite）
│   │   ├── memory_settings.py     # 记忆设置：小黑板内容长度（config/memory.json）
│   │   ├── scheduled_tasks.py     # 定时任务（SQLite、下次执行时间、逻辑删除/彻底删除）
│   │   ├── scheduler.py           # 后台调度：定时任务与日历提醒
│   │   ├── storage.py             # JSON/文本原子写入、Markdown 解析
│   │   ├── rag.py                 # 知识文档目录、逻辑删除、Embedding 索引与向量检索
│   │   ├── tools.py               # 内置工具注册表（含历史会话读取、distill 提炼 / read_distill 读取）
│   │   └── workspace.py           # 工作空间文件与命令工具
│   ├── models/
│   │   └── llm_adapter.py         # 流式对话、工具调用、Embeddings 适配器
│   ├── web/
│   │   ├── static/auth.js         # 登录过期跳转与退出登录按钮辅助（公开静态脚本）
│   │   ├── static/site-nav.css    # 全站统一主导航样式（公开静态样式）
│   │   └── web_interface.py       # 标准库 HTTP 服务、登录认证、SSE 和 API
│   ├── templates/
│   │   ├── _site_nav.html         # 各主页面共用的主导航，由服务端按当前页注入
│   │   ├── chat.html              # 聊天页面
│   │   ├── knowledge.html         # 知识库查看、编辑、逻辑删除与回收站页面
│   │   ├── login.html             # 登录页面（配置登录后公开）
│   │   ├── planner.html           # 日历、定时任务与小黑板页面
│   │   └── settings.html          # 设置页面
│   ├── tests/                     # 测试
│   └── Dockerfile                 # 容器镜像
├── config/                        # 全部配置（JSON）
│   ├── friend.json                # 朋友名称、用户名称、系统提示词
│   ├── system.json                # 系统设定：发送消息快捷键、动态更新会话标题开关
│   ├── memory.json                # 记忆设置（小黑板内容长度）
│   ├── mcp.json                   # MCP 服务器配置（设置页「MCP 工具」保存；可不存在）
│   ├── llm.json                   # 仅 LLM 配置（含密钥，已忽略）
│   └── rag.json                   # 独立的 Embedding 配置（含密钥，勿提交）
├── data/                          # 记忆、知识库与 SQLite 数据库
│   ├── friend.db                  # SQLite：对话记录 / 日历 / 定时任务（自动生成）
│   ├── blackboard.txt             # 小黑板正文（纯文本，自动生成）
│   ├── blackboard.meta.txt        # 小黑板更新时间与写入者（纯文本）
│   ├── blackboard-backups/        # 每次编辑前的小黑板纯文本备份（自动生成）
│   ├── *.json.migrated            # 旧版 JSON 迁移后的备份（main / sessions / archive / calendar / tasks）
│   ├── distill/                   # 对话提炼记录（按时间命名的 JSON，自动生成）
│   ├── branches/                  # 分叉记录（Markdown，自动生成）
│   ├── knowledge/                 # RAG 知识文档
│   ├── knowledge_catalog.json     # 知识文档目录与逻辑删除标记（自动生成）
│   └── rag_index.json             # RAG 向量索引（自动生成，已忽略）
├── work/                          # 工作空间（Docker 挂载到 /work，已忽略）
├── docs/                          # 项目文档
├── docker-compose.yml
├── requirements.txt
├── .env.example
├── .dockerignore
└── .gitignore
```

## HTTP API

| 方法 | 路径                     | 说明                                                          |
| ---- | ------------------------ | ------------------------------------------------------------- |
| GET  | `/`                      | 聊天页面                                                      |
| GET  | `/login`                 | 登录页面（已登录时跳回 `next` 指定的本站路径）                 |
| GET  | `/api/auth/session`      | 当前登录状态（公开，返回 `auth_enabled` / `authenticated` / `username`） |
| POST | `/api/auth/login`        | 登录 `{"username","password"}`，成功后设置 HttpOnly 会话 Cookie；失败返回 401，限流返回 429 |
| POST | `/api/auth/logout`       | 退出登录：注销服务端会话并清除 Cookie                          |
| GET  | `/settings`              | 设置页面                                                      |
| GET  | `/planner`               | 日历、定时任务与小黑板页面                                    |
| GET  | `/knowledge`             | 知识库页面：查看、新增、编辑、逻辑删除、回收站恢复             |
| GET  | `/api/health`            | 健康检查（`friend_name` / `has_llm` / `memory` / `workspace`） |
| GET  | `/api/history?limit=50`  | 本次会话历史（`include_hidden=1` 时含后台事件；提醒消息带 `ackable` / `event_id`；AI 消息可带 `steps` 展示步骤） |
| GET  | `/api/chat/status`       | 指定会话是否有回复在进行（`?session_id=`；`active` / `turn_id`，不传时为主会话） |
| GET  | `/api/chat/resume`       | 续接指定会话正在进行的 SSE 回复（`?session_id=`；刷新页面后使用） |
| GET  | `/api/sessions/deleted`  | 设置页「已删除会话」：列出所有已逻辑删除的会话（含 `deleted_at` / `title` / `message_count` / `preview` / `level`） |
| GET  | `/api/attachments/<id>`  | 读取已上传的聊天附件                                          |
| GET  | `/api/events`            | 全局事件推送（SSE：自动轮次、分叉完成、日历提醒等） |
| GET  | `/api/history/sessions`  | 未删除的归档会话列表（SQLite；`?limit=` 控制条数） |
| GET  | `/api/history/sessions/<id>` | 某个归档会话的完整消息（`?include_hidden=1` 含隐藏消息；`?include_deleted=1` 供设置页查看已删除会话；找不到返回 404） |
| GET  | `/api/distill/<time>`    | 一次对话压缩的完整记录：`提炼`（摘要）、`原内容`（被压缩的原消息）、`summary_message_id` / `source_message_ids` / `archived_session_id` 等来源字段；找不到返回 404。聊天页展开压缩摘要时用它懒加载原对话 |
| POST | `/api/chat/new`         | 与发送 `/new` 命令相同：归档当前主会话到历史层级 2、全部旧历史层级 +1、重置空白主会话（正在回复时先取消旧轮次）；返回 `archived_session_id` / `archived_messages` / `history_level` / `session` |
| POST | `/api/sessions/purge` | 手动彻底删除一条**已逻辑删除**的会话 `{"id"}`，消息随外键级联删除；未逻辑删除返回 400 |
| GET  | `/api/friend`            | 朋友名称、用户名称、系统提示词（含兼容字段 `send_key`）      |
| GET  | `/api/system/settings`   | 系统设定（`send_key` / `dynamic_session_title`）             |
| GET  | `/api/memory/settings`   | 记忆设置（小黑板内容长度）与当前状态                        |
| GET  | `/api/context/usage`     | 当前主线上下文占用估算（系统提示词/工具/记忆预览/会话/RAG） |
| GET  | `/api/context/detail`    | 某个上下文条目的详情（`?key=system/memory/tools/conversation/rag`） |
| GET  | `/api/calendar/events`   | 未删除的日历事项与当月记忆（`?month=2026-12` 或 `?start=&end=&query=&type=`）；同时返回 `deleted_events` / `deleted_count` 给回收站 |
| GET  | `/api/tasks`             | 未删除的定时任务、`deleted_tasks`（回收站）、任务状态与调度器状态 |
| GET  | `/api/tasks/detail`      | 单个定时任务及最近执行记录（`?id=`）                          |
| GET  | `/api/blackboard`        | 读取小黑板（content / updated_at / updated_by / max_chars）   |
| GET  | `/api/llm/config`        | 当前 LLM 配置（不含密钥）                                     |
| GET  | `/api/rag/config`        | 当前独立的 Embedding 配置（不含密钥）与知识库状态             |
| GET  | `/api/rag/status`        | RAG 索引状态、活跃/回收站文档数与配置                         |
| GET  | `/api/rag/documents`     | 知识文档摘要列表（`?q=` 关键词；`?status=active|deleted|all`） |
| GET  | `/api/rag/document?id=`  | 单篇文档全文与元数据（回收站详情需 `include_deleted=1`）       |
| POST | `/api/chat`              | 发送消息 `{"message": "你好"}`（始终发到唯一主会话 `main`） |
| POST | `/api/chat/stream`       | SSE 流式聊天 `{"message":"你好","attachments":[id]}`（始终主会话；插话会停止当前这轮再发送） |
| POST | `/api/chat/stop`         | 停止主会话正在生成的回复                                     |
| POST | `/api/chat/retry`        | 重试主会话最后一条没有回应的用户消息 `{"message_id":"..."}` |
| POST | `/api/attachments`       | 上传附件（原始二进制，或 JSON `{"name","mime","data"}`）       |
| POST | `/api/friend`            | 保存朋友设定 `{"name","user_name","system_prompt"}`（兼容旧调用方传入 `send_key`） |
| POST | `/api/system/settings`   | 保存系统设定 `{"send_key","dynamic_session_title"}`（可只传其中一个） |
| POST | `/api/memory/settings`   | 保存记忆设定 `{"blackboard_max_chars"}`（范围 100-20000）     |
| POST | `/api/context/conversation` | 修改 / 删除本次会话消息 `{"updates":[{"id","content"}],"deletes":[id]}`；实际发生修改 / 删除时全部历史层级 +1（主会话仍为 1），响应带 `level` / `history_level` / `shifted_sessions` |
| POST | `/api/calendar/events`   | 新建日历事项 `{"title","type","date","time","notes","remind_minutes"}`（`type`：`user` / `friend` / `memory` 或自定义分类文本，默认 `user`） |
| POST | `/api/calendar/events/update` | 修改日历事项 `{"id",...}`                                |
| POST | `/api/calendar/events/delete` | 逻辑删除日历事项 `{"id"}`（写 `deleted_at`，可在回收站查看）        |
| POST | `/api/calendar/events/purge` | 彻底删除一条已逻辑删除的日历事项 `{"id"}`（用户在回收站手动操作） |
| POST | `/api/calendar/memories/delete` | 删除日历中的一条记忆 `{"id"}`（`/api/calendar/events/delete` 的别名） |
| POST | `/api/calendar/reminder/ack` | 确认已看到提醒 `{"id"}`（之后不再提醒）                  |
| POST | `/api/tasks`             | 新建定时任务 `{"name","prompt","schedule",...}`              |
| POST | `/api/tasks/update`      | 修改定时任务 `{"id",...}`                                     |
| POST | `/api/tasks/delete`      | 逻辑删除定时任务 `{"id"}`（写 `deleted_at`，不再执行）              |
| POST | `/api/tasks/purge`       | 彻底删除一条已逻辑删除的定时任务 `{"id"}`（用户在回收站手动操作） |
| POST | `/api/tasks/run`         | 立即执行定时任务 `{"id"}`                                     |
| POST | `/api/blackboard`        | 保存 / 清空小黑板纯文本 `{"content": "..."}`（空字符串即清空；先备份旧正文，另返回 `backup` 路径） |
| POST | `/api/llm/models`        | 获取模型列表 `{"backend","base_url","api_key"}`               |
| POST | `/api/llm/config`        | 保存并应用 LLM 配置                                           |
| POST | `/api/llm/clear`         | 清除已保存的 LLM 配置                                         |
| POST | `/api/rag/config`        | 保存独立的 Embedding `base_url` / `api_key` / `embedding_model` 和 `rag_enabled`；支持 `clear_api_key` |
| POST | `/api/rag/rebuild`       | 重建知识库索引                                                |
| POST | `/api/rag/add`           | 添加知识文档 `{"title","content"}`，返回稳定 `document.id`    |
| POST | `/api/rag/update`        | 修改知识文档 `{"id","title?","content?"}`，ID 与源文件名保持不变 |
| POST | `/api/rag/delete`        | 逻辑删除知识文档 `{"id"}`：写入 `deleted_at`，不删除原文件     |
| POST | `/api/rag/restore`       | 恢复已逻辑删除的知识文档 `{"id"}`                              |
| POST | `/api/rag/search`        | 手动检索知识库 `{"query","top_k"}`                            |
| GET  | `/api/mcp/config`        | MCP 服务器列表、连接状态与工具摘要（不返回环境变量 / 请求头的值） |
| POST | `/api/mcp/servers`       | 新增或编辑 MCP 服务器并立即连接（`id` 存在时编辑，省略的密钥字段保持原值；`clear_env` / `clear_headers` 清空） |
| POST | `/api/mcp/servers/delete` | 删除 MCP 服务器 `{"id"}`                                    |
| POST | `/api/mcp/reconnect`     | 重新连接 MCP 服务器 `{"id"}`                                 |

启用登录（配置了 `AIFRIEND_PASSWORD_HASH` 或 `AIFRIEND_PASSWORD`）后，除
`/login`、`/api/auth/session`、`/api/auth/login`、`/api/auth/logout`、`/auth.js`、`/site-nav.css`
和 `/favicon.ico` 外的页面与 API 都需要有效会话；未登录访问页面会 302 到登录页，
访问 API 会返回 401 JSON。登录配置见 [启动说明](RUN.md#登录保护)。

SSE 事件（`/api/chat/stream`）：`thinking`、`delta`、`context`、`context_usage`、`tool_start`、`tool_result`、`ask`、`warning`、`error`、`cancelled`、`done`。

聊天类接口（聊天、状态、续接、停止、重试、`/api/history`、`/api/context/*`）始终面向唯一主会话 `main`：不传 `session_id` 或传 `main` 都行，其它 id 返回 404。SSE 事件和 `/api/events` 仍带 `"session_id": "main"`。不再有并行会话运行时（`clone_for_session` / `create_live_session` 已删除）。在 `/api/chat` 或 `/api/chat/stream` 里发送 `{"message": "/new"}` 会执行新会话（流式返回 `done`，带 `history_changed=true`、`new_conversation=true`）；`/api/chat/new` 等价，且不需要配置 LLM。

### MCP 工具

- 实现在 `code/core/mcp.py`：`MCPManager` 读取 `config/mcp.json`，用标准库实现 JSON-RPC 2.0 握手（`initialize` → `notifications/initialized`）、分页 `tools/list` 与 `tools/call`。支持 `stdio`（换行分隔 JSON-RPC 的子进程）与 Streamable HTTP（`POST` JSON，响应可为 JSON 或 SSE；带 `Mcp-Session-Id`、`MCP-Protocol-Version` 头）。
- `ToolRegistry` 通过 `_mcp_tools()` 把当前可用 MCP 工具加入 `mcp` 分组（动态定义 + 处理函数），主线和分叉都可调用。暴露给模型的工具名为 `mcp__<server id>__<工具名>`（非字母数字 `_` `-` 的字符替换为 `_`，总长不超过 64；重名追加短哈希后缀）；参数 schema 原样透传，描述加 `[MCP:服务器名]` 前缀。
- `AIFriend` 启动时创建 `self.mcp` 并在后台连接已启用的服务器；`MCPManager` 的连接状态变化通过 change callback 调用 `_refresh_tool_definitions()`，热更新主线和分叉的工具快照，下一次模型请求即可见。修改 RAG 配置只更新独立的 `RAGIndex` 配置并刷新工具快照，不会重建 `ToolRegistry` 或影响 LLM 适配器。`AIFriend.close()` / Web 服务退出时关闭 MCP 子进程。

### 知识库实现

- `RAGSettingsStore` 单独读写 `config/rag.json`；`AIFriend._embed_texts()` 直接调用 `request_embeddings(base_url, api_key, model, texts)`，不经过 `llm_adapter.embed()`，因此清除 LLM 或更换 LLM 地址不会关闭或改写知识库配置。
- `RAGIndex` 维护文档目录 `knowledge_catalog.json`：首次扫描到磁盘上手工放入的 `.md` / `.markdown` / `.txt` 时自动登记；新增文档分配稳定的 `kb-<hash>` ID 和唯一文件名。修改标题或正文不改变 ID 与源文件名；修改正文后若向量检索已启用会立即重建索引。
- 逻辑删除只把 `deleted_at` 写入目录记录并调整索引；原文件保留，列表默认不显示，`get_document()` 默认拒绝读取，`rebuild()` 不读取已删除文档，`search()` 还会按活跃目录过滤旧索引片段。恢复会清空 `deleted_at` 并按需重建索引。
- 工具分组 `knowledge` 始终随 `RAGIndex` 注册：`search_knowledge_base`、`list_knowledge_documents`、`read_knowledge_document`、`add_knowledge_document`、`update_knowledge_document`、`delete_knowledge_document`。没有启用向量服务时仍可列表/读取/增改删，但语义检索工具会返回明确错误；删除工具只暴露逻辑删除，不提供物理删除或恢复工具。
- 工具调用结果统一转换成 `{"ok": true/false, "content": "..."}`：`content` 中的文本块按顺序拼接，图片 / 音频 / 二进制资源以文字占位符说明，`structuredContent` 在不超过 30000 字时放入 `structured_content`；`isError=true` 转成 `ok=false` 和 `error`。传输错误会把服务器置为 `error` 并从下一轮工具定义中移除，等待用户重试 / 重连。

- `thinking` 是模型的思考增量（来自 `reasoning_content` / `reasoning` 或 `content` 中的 thinking 分片），聊天页按折叠块显示；`delta` 仍是回复正文增量。
- 带思考或工具的 AI 消息在 SQLite `messages.data` 里保存 `steps`：按顺序记录 `thinking` / `message` / `tool_call` / `tool_result`；这些步骤只用于页面展示，不发给模型。`ask` 事件和已保存的询问消息也带 `steps`。异步 `delegate_task` 的「已受理」回执不进入 steps，真正的分支输出另存为 hidden 的 `role=tool` 消息（`kind=branch_result`，带 `tool_call_id`、`tool_arguments` 等）。
- 思考原文另存为 `reasoning` / `reasoning_field`；携带 tools 请求时按原字段回传给模型（DeepSeek 等思考模型要求完整回传 `reasoning_content`）。
- `delegate_task` 发出 `tool_start`，但不把接受任务的「已受理」作为正式 `tool_result` 事件；分支完成后输出作为 `role=tool` 消息写回历史，后续请求会自动补出配对的 assistant `tool_calls`。其他工具仍通过 `tool_result` 事件返回。
- 后台事件 / 工具结果完成后，`turn_trigger` 以空字符串续接主线：不新增 user 消息、不追加固定触发话术，模型直接基于最后一条后台事件或 tool 结果生成回复。
- 主线调用 `ask_user` 时会发 `ask` 事件（带 `question` / `options`），`done` 里 `awaiting_answer=true`。
- `done` 事件带 `context_usage` 和 `session`（当前会话 ID）。
- `context_usage` 事件在生成过程中周期性发出，包含尚未落盘的草稿估算，聊天页据此实时更新上下文圈圈。
- `cancelled` 事件在用户点击停止时发出；已经生成的部分思考和正文会保存到历史，并带 `interrupted=true`。
- `error` 事件在模型失败或空回复时带 `retryable=true` 和 `user_message_id`，聊天页据此显示「重试」按钮。
- `done` 事件带 `history_changed`：本轮调用过 `distill` 时为 `true`，聊天页据此刷新历史以展示压缩后的主会话（压缩摘要卡片 + 保留的尾部消息）。
- 聊天页把 `kind=distill_summary` 的消息渲染成可展开的「压缩摘要」卡片：折叠时显示摘要预览和「由 N 条对话压缩而成」；展开时显示完整摘要，并通过 `/api/distill/<time>` 懒加载被压缩的原对话（用户 / AI、时间、正文）。多次压缩产生的旧摘要作为原消息再次被压缩时，卡片可以嵌套逐层展开。所有主线折叠块（思考、工具调用组、后台消息、压缩摘要）展开后底部都有「收起」按钮，顶部 `summary` 同样可收起
- 回复进行中再次发送时，消息先进入待发送面板；此时不会打断当前回复。点击待发送的「发送」才会先调用 `/api/chat/stop` 停止旧轮次，再把该消息作为插话发出；不点击时，当前回复结束后自动发送。待发送面板支持编辑和取消。

全局推送事件（`/api/events`）：

- `hello`：连接建立
- `turn_started`：后台事件 / 工具结果触发了新一轮主线，前端刷新历史并续接这条回复
- `branch_done`：分叉完成并以 tool 结果写回主线
- `scheduled_task`：定时任务结果已推送到主线
- `calendar_reminder`：日历提醒已推送到主线
- `calendar_ack`：用户确认已看到提醒

分叉和定时任务可用的新增工具：

- 等待：`wait`（参数 `milliseconds`，单次最多 120000 毫秒）
- 日历：`add_calendar_event`（含 `remind_minutes`）、`list_calendar_events`、`delete_calendar_event`（逻辑删除）。**没有修改工具**；需要更正时由模型删除旧事项后重新新增，用户仍可在日程页编辑
- 记忆：`search_memory`、`save_memory`、`delete_memory`。记忆统一以 `type=memory` 的日历事项存储在 SQLite 日历里；`delete_memory` 接收记忆 ID 并做逻辑删除。`search_memory` 同时搜索记忆和全部未删除会话的对话记录（SQLite，不再只搜当前会话最近 500 条），对话结果带 `session_id` / `session_title` / `archived` / `level`，可选 `level` 只搜某一层级
- 定时任务：`add_scheduled_task`、`list_scheduled_tasks`、`delete_scheduled_task`（逻辑删除）。**没有修改工具**；需要调整时由模型删除旧任务后重新新增，用户仍可在日程页编辑
- 历史会话（主线和分叉都可只读）：`list_history_sessions` 列出全部未删除会话（主会话 + 历史归档），每条带 `level`（1=主会话，2=最近历史，越大越旧），结果带 `current_level`、`level_summary`（各层级会话数），支持 `query` 关键词搜索与 `level` 过滤；`read_history_session` 按 `id` 读取简洁转录（不含思考与工具过程），支持 `limit` / `offset` 分页并返回会话 `level`；`search_conversation_history` 按关键词在 SQLite 消息表里搜索并分页，命中带 `level`，支持 `level` 过滤。已逻辑删除的会话对工具不可见
- 主线额外可用（分叉不可用）：`delegate_task`、`ask_user`、`distill`、`read_distill`。主线可以直接使用全部内置工具；`distill` 的调用方通过 `instruction` 传入自己生成的总结正文、用 `content_count` 说明覆盖的原消息条数，工具用 `keep_latest` 保留最后若干条消息，把前面的连续消息作为原内容与提炼结果一起按时间存盘，并把被压缩的前缀归档到历史层级 2（旧历史层级 +1）。同一把锁内，工具还会把 `instruction` 作为一条 `kind=distill_summary` 的压缩摘要消息写回主会话，放在保留的尾部消息之前，并在 `data.distill` 与提炼记录里写明它由哪些原消息（`source_ids` / `source_message_ids`）压缩而成；随后用 `read_distill` 读取最近一次 / 指定时间的提炼结果，或传 `raw=true` 读取原聊天记录。`distill` 返回 `level`（主会话 1）/ `history_level`（2）/ `archived_session_id` / `shifted_sessions` / `summary_recorded` / `remaining_messages` / `history_messages`，主会话压缩后仍是同一条 `main`，不新建会话；提炼记录的 `level` 为 2。消息 ID 只在程序内部使用，不暴露给模型。

## [测试看此文档](RUN.md)
