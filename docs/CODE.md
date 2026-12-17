# 项目代码信息

## 存储格式

- **配置用 JSON**：`config/friend.json`（朋友设定 / 系统提示词）、`config/memory.json`（记忆设置：小黑板内容长度）、`config/llm.json`（LLM / Embedding / RAG）
- **长期记忆在日历里**：`data/calendar/YYYY-MM.json` 中 `type=memory` 的事项，按日期记录；保存时标题放预览、超长内容放备注。`data/memory.md` 不再读取或写入
- **本次会话用 JSON**：`data/main.json`（`session` + 当前会话的顶层消息数组；`hidden=true` 的后台事件默认不进聊天历史，页面用 `include_hidden=1` 单独展示；分叉结果以 `role=tool` + `tool_call_id` 保存，定时任务结果 / 日历提醒以 user 角色的 `<background_event>` 数据保存；带思考或工具的 AI 消息会附带 `steps` 展示步骤和 `reasoning` 思考原文）
- **聊天附件**：`data/uploads/<id>.bin` 存二进制，`<id>.json` 存名称、MIME、类型和大小；消息里的 `attachments` 只保存元数据
- **对话提炼记录**：`data/distill/<YYYYMMDD-HHMMSS>.json`（`{"提炼": 总结, "原内容": [原消息...]}`；同秒冲突追加序号）
- **日历事项按月分片用 JSON**：`data/calendar/YYYY-MM.json`（含 `type` 事项类型（`user` / `friend` / `memory`，或自定义分类文本）、`remind_minutes` / `reminded_at` / `acknowledged_at`；记忆事项不提醒）；写哪个事项只重写该月份文件
- **定时任务用 JSON**：`data/tasks.json`（含 `next_run_at` 和最近执行记录）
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
│   │   ├── attachments.py        # 聊天附件存储与多模态内容块
│   │   ├── cancellation.py       # 停止生成的取消令牌
│   │   ├── blackboard.py          # 小黑板（data/blackboard.json）
│   │   ├── calendar.py            # 日历事项与提醒（data/calendar/YYYY-MM.json）
│   │   ├── context_budget.py      # token 估算、按预算截断
│   │   ├── distill_store.py       # 对话提炼记录（按时间存盘的提炼结果与原消息）
│   │   ├── friend_profile.py      # 朋友资料（config/friend.json）
│   │   ├── llm_settings.py        # LLM 配置（config/llm.json）
│   │   ├── logging_utils.py       # 统一日志配置、脱敏预览
│   │   ├── memory.py              # 记忆块渲染、操作日历里的记忆事项、会话（data/main.json）
│   │   ├── memory_settings.py     # 记忆设置：小黑板内容长度（config/memory.json）
│   │   ├── scheduled_tasks.py     # 定时任务（data/tasks.json、下次执行时间）
│   │   ├── scheduler.py           # 后台调度：定时任务与日历提醒
│   │   ├── storage.py             # JSON/文本原子写入、Markdown 解析
│   │   ├── rag.py                 # Embedding 索引与向量检索
│   │   ├── tools.py               # 内置工具注册表（含 distill 提炼 / read_distill 读取）
│   │   └── workspace.py           # 工作空间文件与命令工具
│   ├── models/
│   │   └── llm_adapter.py         # 流式对话、工具调用、Embeddings 适配器
│   ├── web/
│   │   └── web_interface.py       # 标准库 HTTP 服务、SSE 和 API
│   ├── templates/
│   │   ├── chat.html              # 聊天页面
│   │   ├── planner.html           # 日历、定时任务与小黑板页面
│   │   └── settings.html          # 设置页面
│   ├── tests/                     # 测试
│   └── Dockerfile                 # 容器镜像
├── config/                        # 全部配置（JSON）
│   ├── friend.json                # 朋友名称、用户名称、系统提示词
│   ├── memory.json                # 记忆设置（小黑板内容长度）
│   └── llm.json                   # LLM / Embedding 配置（含密钥，已忽略）
├── data/                          # 记忆与知识库
│   ├── calendar/                  # 按月份分片的日历与记忆事项（YYYY-MM.json）
│   ├── blackboard.json            # 小黑板（自动生成）
│   ├── calendar.json.migrated     # 旧版单文件日历迁移后的备份
│   ├── main.json                  # 本次会话（session + 消息，含隐藏的后台事件）
│   ├── tasks.json                 # 定时任务与执行记录
│   ├── distill/                   # 对话提炼记录（按时间命名的 JSON，自动生成）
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
| GET  | `/planner`               | 日历、定时任务与小黑板页面                                    |
| GET  | `/api/health`            | 健康检查（`friend_name` / `has_llm` / `memory` / `workspace`） |
| GET  | `/api/history?limit=50`  | 本次会话历史（`include_hidden=1` 时含后台事件；提醒消息带 `ackable` / `event_id`；AI 消息可带 `steps` 展示步骤） |
| GET  | `/api/chat/status`       | 当前是否有回复在进行（`active` / `turn_id`）                  |
| GET  | `/api/chat/resume`       | 续接正在进行的 SSE 回复（刷新页面后使用）                     |
| GET  | `/api/attachments/<id>`  | 读取已上传的聊天附件                                          |
| GET  | `/api/events`            | 全局事件推送（SSE：自动轮次、分叉完成、后台总结、日历提醒等） |
| GET  | `/api/friend`            | 朋友名称、用户名称、系统提示词                                |
| GET  | `/api/memory/settings`   | 记忆设置（小黑板内容长度）与当前状态                        |
| GET  | `/api/context/usage`     | 当前主线上下文占用估算（系统提示词/工具/记忆预览/会话/RAG） |
| GET  | `/api/context/detail`    | 某个上下文条目的详情（`?key=system/memory/tools/conversation/rag`） |
| GET  | `/api/calendar/events`   | 日历事项与当月记忆（`?month=2026-12` 或 `?start=&end=&query=&type=`） |
| GET  | `/api/tasks`             | 定时任务列表、任务状态与调度器状态                            |
| GET  | `/api/tasks/detail`      | 单个定时任务及最近执行记录（`?id=`）                          |
| GET  | `/api/blackboard`        | 读取小黑板（content / updated_at / updated_by / max_chars）   |
| GET  | `/api/llm/config`        | 当前 LLM 配置（不含密钥）                                     |
| GET  | `/api/rag/status`        | RAG 索引状态                                                  |
| POST | `/api/chat`              | 发送消息 `{"message": "你好"}`                                |
| POST | `/api/chat/stream`       | SSE 流式聊天 `{"message": "你好","attachments":[id]}`；正在回复时会先取消旧轮次（插话） |
| POST | `/api/chat/stop`         | 停止当前正在生成的回复                                        |
| POST | `/api/chat/retry`        | 重试最后一条没有回应的用户消息 `{"message_id": "..."}`        |
| POST | `/api/attachments`       | 上传附件（原始二进制，或 JSON `{"name","mime","data"}`）       |
| POST | `/api/chat/new`          | 点击朋友名称开启新会话：备份旧会话后立即重开，旧会话在后台总结并整理记忆/小黑板 |
| POST | `/api/friend`            | 保存朋友设定 `{"name","user_name","system_prompt","send_key"}` |
| POST | `/api/memory/settings`   | 保存记忆设定 `{"blackboard_max_chars"}`（范围 100-20000）     |
| POST | `/api/context/conversation` | 修改 / 删除本次会话消息 `{"updates":[{"id","content"}],"deletes":[id]}` |
| POST | `/api/calendar/events`   | 新建日历事项 `{"title","type","date","time","notes","remind_minutes"}`（`type`：`user` / `friend` / `memory` 或自定义分类文本，默认 `user`） |
| POST | `/api/calendar/events/update` | 修改日历事项 `{"id",...}`                                |
| POST | `/api/calendar/events/delete` | 删除日历事项 `{"id"}`                                    |
| POST | `/api/calendar/memories/delete` | 删除日历中的一条记忆 `{"id"}`（`/api/calendar/events/delete` 的别名） |
| POST | `/api/calendar/reminder/ack` | 确认已看到提醒 `{"id"}`（之后不再提醒）                  |
| POST | `/api/tasks`             | 新建定时任务 `{"name","prompt","schedule",...}`              |
| POST | `/api/tasks/update`      | 修改定时任务 `{"id",...}`                                     |
| POST | `/api/tasks/delete`      | 删除定时任务 `{"id"}`                                         |
| POST | `/api/tasks/run`         | 立即执行定时任务 `{"id"}`                                     |
| POST | `/api/blackboard`        | 保存 / 清空小黑板 `{"content": "..."}`（空字符串即清空）      |
| POST | `/api/llm/models`        | 获取模型列表 `{"backend","base_url","api_key"}`               |
| POST | `/api/llm/config`        | 保存并应用 LLM 配置                                           |
| POST | `/api/llm/clear`         | 清除已保存的 LLM 配置                                         |
| POST | `/api/rag/config`        | 保存 Embedding 模型和 RAG 开关                                |
| POST | `/api/rag/rebuild`       | 重建知识库索引                                                |
| POST | `/api/rag/add`           | 添加知识文档 `{"title","content"}`                            |
| POST | `/api/rag/search`        | 手动检索知识库 `{"query","top_k"}`                            |

SSE 事件（`/api/chat/stream`）：`thinking`、`delta`、`context`、`context_usage`、`tool_start`、`tool_result`、`ask`、`warning`、`error`、`cancelled`、`done`。

- `thinking` 是模型的思考增量（来自 `reasoning_content` / `reasoning` 或 `content` 中的 thinking 分片），聊天页按折叠块显示；`delta` 仍是回复正文增量。
- 带思考或工具的 AI 消息在 `data/main.json` 里保存 `steps`：按顺序记录 `thinking` / `message` / `tool_call` / `tool_result`；这些步骤只用于页面展示，不发给模型。`ask` 事件和已保存的询问消息也带 `steps`。异步 `delegate_task` 的「已受理」回执不进入 steps，真正的分支输出另存为 hidden 的 `role=tool` 消息（`kind=branch_result`，带 `tool_call_id`、`tool_arguments` 等）。
- 思考原文另存为 `reasoning` / `reasoning_field`；携带 tools 请求时按原字段回传给模型（DeepSeek 等思考模型要求完整回传 `reasoning_content`）。
- `delegate_task` 发出 `tool_start`，但不把接受任务的「已受理」作为正式 `tool_result` 事件；分支完成后输出作为 `role=tool` 消息写回历史，后续请求会自动补出配对的 assistant `tool_calls`。其他工具仍通过 `tool_result` 事件返回。
- 后台事件 / 工具结果完成后，`turn_trigger` 以空字符串续接主线：不新增 user 消息、不追加固定触发话术，模型直接基于最后一条后台事件或 tool 结果生成回复。
- 主线调用 `ask_user` 时会发 `ask` 事件（带 `question` / `options`），`done` 里 `awaiting_answer=true`。
- `done` 事件带 `context_usage` 和 `session`（当前会话 ID）。
- `context_usage` 事件在生成过程中周期性发出，包含尚未落盘的草稿估算，聊天页据此实时更新上下文圈圈。
- `cancelled` 事件在用户点击停止时发出；已经生成的部分思考和正文会保存到历史，并带 `interrupted=true`。
- `error` 事件在模型失败或空回复时带 `retryable=true` 和 `user_message_id`，聊天页据此显示「重试」按钮。
- `done` 事件带 `history_changed`：本轮调用过 `distill` 时为 `true`，聊天页据此刷新历史以展示新会话。
- 回复进行中再次发送时，消息先进入待发送面板；此时不会打断当前回复。点击待发送的「发送」才会先调用 `/api/chat/stop` 停止旧轮次，再把该消息作为插话发出；不点击时，当前回复结束后自动发送。待发送面板支持编辑和取消。

全局推送事件（`/api/events`）：

- `hello`：连接建立
- `turn_started`：后台事件 / 工具结果触发了新一轮主线，前端刷新历史并续接这条回复
- `branch_done`：分叉完成并以 tool 结果写回主线
- `wrapup_done`：旧会话后台收尾总结完成（`ok` / `summary_time` / `memories_saved` / `blackboard_updated` / `error`）
- `scheduled_task`：定时任务结果已推送到主线
- `calendar_reminder`：日历提醒已推送到主线
- `calendar_ack`：用户确认已看到提醒

分叉和定时任务可用的新增工具：

- 等待：`wait`（参数 `milliseconds`，单次最多 120000 毫秒）
- 日历：`add_calendar_event`（含 `remind_minutes`）、`list_calendar_events`、`update_calendar_event`、`delete_calendar_event`
- 定时任务：`add_scheduled_task`、`list_scheduled_tasks`、`update_scheduled_task`、`delete_scheduled_task`
- 主线额外可用（分叉不可用）：`delegate_task`、`ask_user`、`distill`、`read_distill`。主线可以直接使用全部内置工具；`distill` 的调用方通过 `instruction` 传入自己生成的总结正文、用 `content_count` 说明覆盖的原消息条数，工具用 `keep_latest` 保留最后若干条消息，把前面的连续消息作为原内容与提炼结果一起按时间存盘并开启新会话；随后用 `read_distill` 读取最近一次 / 指定时间的提炼结果，或传 `raw=true` 读取原聊天记录。消息 ID 只在程序内部使用，不暴露给模型。

## [测试看此文档](RUN.md)
