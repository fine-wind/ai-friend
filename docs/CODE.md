# 项目代码信息

## 存储格式

- **配置用 JSON**：`config/friend.json`（朋友设定 / 系统提示词）、`config/memory.json`（会话压缩、人格与记忆占比）、`config/llm.json`（LLM / Embedding / RAG）、`config/mainline_hint.json`（自定义主线指令）
- **记忆用 Markdown**：`data/memory.md`（用户偏好、最近事件、长期事项；不记录聊天流水账）
- **人格用 Markdown**：`data/persona.md`（从对话中沉淀的行为调整 / 内在感觉）
- **本次会话用 JSON**：`data/main.json`（`session` + 当前会话的顶层消息数组；`hidden=true` 的后台事件默认不进聊天历史，页面用 `include_hidden=1` 单独展示；分叉结果以 `role=tool` + `tool_call_id` 保存，定时任务结果 / 日历提醒以 user 角色的 `<background_event>` 数据保存；带思考或工具的 AI 消息会附带 `steps` 展示步骤和 `reasoning` 思考原文；`distill` 提炼消息以 `kind=distill` + `sourceMsg` 树保存原消息）
- **日历事项用 JSON**：`data/calendar.json`（含 `remind_minutes` / `reminded_at` / `acknowledged_at`）
- **定时任务用 JSON**：`data/tasks.json`（含 `next_run_at` 和最近执行记录）
- **深度记忆归档**：`data/deep_memory/<日期>/<id>/`（`brief.md` / `overview.md` / `detail.md` / `raw.json` / `meta.json`）
- **分叉记录用 Markdown**：`data/branches/<时间>.md`
- **工作空间文件**：`work/`（Docker 挂载到 `/work`，可用 `AIFRIEND_WORKSPACE` 覆盖）
- 旧格式 `friend.md` / `llm.md` / `memory.json` 不会被读取，也不会自动迁移

## 项目结构

```text
.
├── code/                          # 全部代码
│   ├── main.py                    # 启动入口
│   ├── core/
│   │   ├── ai_friend.py           # 消息拼装、异步分叉、工具循环、RAG、后台事件
│   │   ├── calendar.py            # 日历事项与提醒（data/calendar.json）
│   │   ├── context_budget.py      # token 估算、按预算截断
│   │   ├── deep_memory.py         # 深度记忆归档（四级存储与检索）
│   │   ├── friend_profile.py      # 朋友资料（config/friend.json）
│   │   ├── llm_settings.py        # LLM 配置（config/llm.json）
│   │   ├── logging_utils.py       # 统一日志配置、脱敏预览
│   │   ├── mainline_hint.py       # 自定义主线指令（config/mainline_hint.json）
│   │   ├── memory.py              # 记忆块渲染、会话（data/memory.md / data/main.json）
│   │   ├── memory_compression.py  # 会话归档、人格与记忆沉淀、新会话
│   │   ├── memory_settings.py     # 压缩阈值 / 人格占比 / 记忆占比（config/memory.json）
│   │   ├── persona.py             # 人格块（data/persona.md）
│   │   ├── scheduled_tasks.py     # 定时任务（data/tasks.json、下次执行时间）
│   │   ├── scheduler.py           # 后台调度：定时任务与日历提醒
│   │   ├── storage.py             # JSON/文本原子写入、Markdown 解析
│   │   ├── rag.py                 # Embedding 索引与向量检索
│   │   ├── tools.py               # 内置工具注册表（按类型分组，含 distill 提炼）
│   │   └── workspace.py           # 工作空间文件与命令工具
│   ├── models/
│   │   └── llm_adapter.py         # 流式对话、工具调用、Embeddings 适配器
│   ├── web/
│   │   └── web_interface.py       # 标准库 HTTP 服务、SSE 和 API
│   ├── templates/
│   │   ├── chat.html              # 聊天页面
│   │   ├── planner.html           # 日历与定时任务页面
│   │   └── settings.html          # 设置页面
│   ├── tests/                     # 测试
│   └── Dockerfile                 # 容器镜像
├── config/                        # 全部配置（JSON）
│   ├── friend.json                # 朋友名称、系统提示词
│   ├── memory.json                # 会话压缩阈值、人格 / 记忆占比
│   ├── mainline_hint.json         # 自定义主线指令（可选，恢复默认时删除）
│   └── llm.json                   # LLM / Embedding 配置（含密钥，已忽略）
├── data/                          # 记忆与知识库
│   ├── memory.md                  # 记忆（偏好、最近事件、长期事项）
│   ├── main.json                  # 本次会话（session + 消息，含隐藏的后台事件）
│   ├── persona.md                 # 人格（行为调整 / 内在感觉）
│   ├── calendar.json              # 日历事项（含提醒设置与确认状态）
│   ├── tasks.json                 # 定时任务与执行记录
│   ├── deep_memory/               # 深度记忆归档（按日期分目录，每层一个文件）
│   ├── branches/                  # 分叉记录（Markdown，自动生成）
│   ├── knowledge/                 # RAG 知识文档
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
| GET  | `/settings`              | 设置页面                                                      |
| GET  | `/planner`               | 日历与定时任务页面                                            |
| GET  | `/api/health`            | 健康检查（`friend_name` / `has_llm` / `memory` / `workspace`） |
| GET  | `/api/history?limit=50`  | 本次会话历史（`include_hidden=1` 时含后台事件；提醒消息带 `ackable` / `event_id`；AI 消息可带 `steps` 展示步骤） |
| GET  | `/api/chat/status`       | 当前是否有回复在进行（`active` / `turn_id`）                  |
| GET  | `/api/chat/resume`       | 续接正在进行的 SSE 回复（刷新页面后使用）                     |
| GET  | `/api/events`            | 全局事件推送（SSE：自动轮次、分叉完成、日历提醒等）           |
| GET  | `/api/friend`            | 朋友名称、系统提示词                                          |
| GET  | `/api/memory/settings`   | 会话压缩阈值、人格占比、记忆占比与当前状态                    |
| GET  | `/api/context/usage`     | 当前上下文占用估算（系统提示词/指令/工具/人格/记忆/会话/RAG） |
| GET  | `/api/context/detail`    | 某个上下文条目的详情（`?key=system/persona/memory/hint/tools/conversation/rag`） |
| GET  | `/api/calendar/events`   | 日历事项（`?month=2026-12` 或 `?start=&end=&query=`）        |
| GET  | `/api/tasks`             | 定时任务列表、任务状态与调度器状态                            |
| GET  | `/api/tasks/detail`      | 单个定时任务及最近执行记录（`?id=`）                          |
| GET  | `/api/llm/config`        | 当前 LLM 配置（不含密钥）                                     |
| GET  | `/api/rag/status`        | RAG 索引状态                                                  |
| POST | `/api/chat`              | 发送消息 `{"message": "你好"}`                                |
| POST | `/api/chat/stream`       | SSE 流式聊天 `{"message": "你好"}`                            |
| POST | `/api/chat/new`          | `/new` 命令：备份主线聊天记录并重开                           |
| POST | `/api/friend`            | 保存朋友设定 `{"name","system_prompt","send_key"}`             |
| POST | `/api/memory/settings`   | 保存记忆设定 `{"compress_percent","persona_percent","memory_percent"}` |
| POST | `/api/memory/compress`   | 立即归档当前会话并开新会话                                    |
| POST | `/api/context/persona`   | 保存人格 `{"system_prompt","adjustments"}`                    |
| POST | `/api/context/hint`      | 保存主线指令 `{"text"}` 或恢复默认 `{"reset": true}`           |
| POST | `/api/context/conversation` | 修改 / 删除本次会话消息 `{"updates":[{"id","content"}],"deletes":[id]}` |
| POST | `/api/calendar/events`   | 新建日历事项 `{"title","date","time","notes","remind_minutes"}` |
| POST | `/api/calendar/events/update` | 修改日历事项 `{"id",...}`                                |
| POST | `/api/calendar/events/delete` | 删除日历事项 `{"id"}`                                    |
| POST | `/api/calendar/reminder/ack` | 确认已看到提醒 `{"id"}`（之后不再提醒）                  |
| POST | `/api/tasks`             | 新建定时任务 `{"name","prompt","schedule",...}`              |
| POST | `/api/tasks/update`      | 修改定时任务 `{"id",...}`                                     |
| POST | `/api/tasks/delete`      | 删除定时任务 `{"id"}`                                         |
| POST | `/api/tasks/run`         | 立即执行定时任务 `{"id"}`                                     |
| POST | `/api/llm/models`        | 获取模型列表 `{"backend","base_url","api_key"}`               |
| POST | `/api/llm/config`        | 保存并应用 LLM 配置                                           |
| POST | `/api/llm/clear`         | 清除已保存的 LLM 配置                                         |
| POST | `/api/rag/config`        | 保存 Embedding 模型和 RAG 开关                                |
| POST | `/api/rag/rebuild`       | 重建知识库索引                                                |
| POST | `/api/rag/add`           | 添加知识文档 `{"title","content"}`                            |
| POST | `/api/rag/search`        | 手动检索知识库 `{"query","top_k"}`                            |

SSE 事件（`/api/chat/stream`）：`thinking`、`delta`、`context`、`tool_start`、`tool_result`、`ask`、`memory`、`warning`、`error`、`done`。

- `thinking` 是模型的思考增量（来自 `reasoning_content` / `reasoning` 或 `content` 中的 thinking 分片），聊天页按折叠块显示；`delta` 仍是回复正文增量。
- 带思考或工具的 AI 消息在 `data/main.json` 里保存 `steps`：按顺序记录 `thinking` / `message` / `tool_call` / `tool_result`；这些步骤只用于页面展示，不发给模型。`ask` 事件和已保存的询问消息也带 `steps`。异步 `delegate_task` 的「已受理」回执不进入 steps，真正的分支输出另存为 hidden 的 `role=tool` 消息（`kind=branch_result`，带 `tool_call_id`、`tool_arguments` 等）。
- 思考原文另存为 `reasoning` / `reasoning_field`；携带 tools 请求时按原字段回传给模型（DeepSeek 等思考模型要求完整回传 `reasoning_content`）。
- `delegate_task` 发出 `tool_start`，但不把接受任务的「已受理」作为正式 `tool_result` 事件；分支完成后输出作为 `role=tool` 消息写回历史，后续请求会自动补出配对的 assistant `tool_calls`。其他工具仍通过 `tool_result` 事件返回。
- 后台事件 / 工具结果完成后，`turn_trigger` 以空字符串续接主线：不新增 user 消息、不追加固定触发话术，模型直接基于最后一条后台事件或 tool 结果生成回复。
- 主线调用 `ask_user` 时会发 `ask` 事件（带 `question` / `options`），`done` 里 `awaiting_answer=true`。
- 会话归档触发时会发 `memory` 事件（带 `messages_archived` / `brief` / `behavior_changes` / `memory_items` / `session_started`），随后才是 `done`。
- `done` 事件带 `context_usage` 和 `session`（当前会话 ID）。
- `done` 事件带 `history_changed`：本轮调用过 `distill` 时为 `true`，聊天页据此刷新历史以展示新的原消息树。
- 回复进行中聊天页只在客户端维护一条待发送消息，多条发送按换行合并；当前回复结束后才调用 `/api/chat/stream`。

全局推送事件（`/api/events`）：

- `hello`：连接建立
- `turn_started`：后台事件 / 工具结果触发了新一轮主线，前端刷新历史并续接这条回复
- `branch_done`：分叉完成并以 tool 结果写回主线
- `scheduled_task`：定时任务结果已推送到主线
- `calendar_reminder`：日历提醒已推送到主线
- `calendar_ack`：用户确认已看到提醒

分叉和定时任务可用的新增工具：

- 等待：`wait`（参数 `milliseconds`，单次最多 120000 毫秒）
- 日历：`add_calendar_event`（含 `remind_minutes`）、`list_calendar_events`、`update_calendar_event`、`delete_calendar_event`
- 定时任务：`add_scheduled_task`、`list_scheduled_tasks`、`update_scheduled_task`、`delete_scheduled_task`
- 主线额外可用（分叉不可用）：`delegate_task`、`ask_user`、`distill`。主线可以直接使用全部内置工具；`distill` 的调用方通过 `instruction` 传入自己生成的总结正文、用 `content_count` 说明覆盖的原消息条数，工具用 `keep_latest` 保留最后若干条消息并替换前面的连续消息为总结，原消息递归保存在 `sourceMsg` 中。消息 ID 只在程序内部使用，不暴露给模型。

## [测试看此文档](RUN.md)
