# 配置与记忆

配置、本次会话、提炼记录和记忆用 JSON；看板正文、备份和相关元信息用纯文本。

发给模型的消息列表按「系统提示词 + 本次会话」拼：
system 只放规则；长期记忆不自动注入 messages，需要时由模型调用
`search_memory` 工具检索；工具定义通过请求体的 `tools` 参数单独发送。详见
[系统设计](DESIGN.md#消息拼装每轮发给模型的内容)。

## `config/friend.json`

```json
{
  "name": "小虾",
  "user_name": "老大",
  "system_prompt": "你是一个智慧、深思熟虑的同伴。",
  "send_key": "ctrl+enter"
}
```

- `name`：朋友名称，最多 80 个字符
- `user_name`：用户自己的名称，最多 80 个字符，默认「用户」；日程过滤和事项标签用它区分并显示用户的事项
- `system_prompt`：系统提示词，不能为空
- `send_key`：旧版本保存的聊天页发送快捷键，仅作兼容保留；现在以 `config/system.json` 为准，保存时也会同步写入这里

可以在设置页「朋友设定」里修改，保存后立即生效。

## `config/system.json`

系统设定保存在这里（设置页「系统设定」卡片）：

```json
{
  "send_key": "ctrl+enter",
  "dynamic_session_title": true,
  "updated_at": "2026-12-23T16:00:00"
}
```

- `send_key`：聊天页发送快捷键，`ctrl+enter`（默认，Enter 换行）或 `enter`（Enter 发送，Shift+Enter 换行）
- `dynamic_session_title`：内部开关「是否动态更新会话标题」，布尔值，默认 `true`；开启后 `session.title` 根据会话内容自动生成并用于浏览器标签标题，关闭后不返回 `title`
- 旧版本只保存在 `config/friend.json` 的 `send_key` 会在首次启动（还没有 `config/system.json` 时）沿用；保存系统设定后写入 `config/system.json`
- 可以在设置页「系统设定」里修改，保存后立即生效；发送快捷键需要刷新聊天页

## `config/memory.json`

```json
{
  "blackboard_max_chars": 4000
}
```

- `blackboard_max_chars`：看板单条事项的最大长度（字），范围 `100-20000`，默认 `4000`；不能小于看板当前已有内容的长度
- 可以在设置页「记忆」里修改，保存后立即生效；模型写入和页面编辑都受此限制

## `config/llm.json`

```json
{
  "backend": "openai",
  "base_url": "http://host.docker.internal:11434/v1",
  "model": "qwen2.5:7b",
  "api_key": "sk-...",
  "thinking_enabled": true,
  "thinking_level": "default",
  "generate_timeout": 300,
  "updated_at": "2026-12-11T15:39:02"
}
```

- `backend`：`ollama` / `lmstudio` / `openai`
- `api_key` 只保存在本机文件里，接口不会返回；POSIX 下文件权限为 `600`
- `thinking_enabled`：是否允许模型思考，默认 `true`；为 `false` 时请求携带 `reasoning_effort: "none"` 关闭思考
- `thinking_level`：思考等级，`default`（不指定，由模型决定）/ `low` / `high` / `xhigh`，默认 `default`
- `generate_timeout`：响应等待时间（整数秒），范围 `1-3600`，默认 `300`。流式请求超过这段时间没有收到模型的新内容就判定超时；本地模型加载、预填充或长思考较慢时可调大。旧配置没有这个字段时按默认值处理；未使用设置页保存的配置时可用 `AIFRIEND_GENERATE_TIMEOUT`，设置页保存的值优先
- `config/llm.json` 已加入 `.gitignore`，不会提交
- Embedding / 知识库配置不在这里：它单独保存在 `config/rag.json`，不会读取或复用 `config/llm.json` 的地址和密钥；旧文件里遗留的 `embedding_model` / `rag_enabled` 字段会被忽略

## `config/rag.json`

向量知识库独立的 Embedding 配置，由设置页「Embedding / RAG」维护：

```json
{
  "base_url": "http://127.0.0.1:11434/v1",
  "api_key": "",
  "embedding_model": "nomic-embed-text",
  "rag_enabled": true,
  "updated_at": "2026-12-24T16:00:00"
}
```

- `base_url`：独立的 OpenAI 兼容服务地址（实际请求 `<base_url>/v1/embeddings`，地址已带 `/v1` 时不会重复拼接）；不会回退到 LLM 的 `base_url` 或环境变量
- `api_key`：只保存在本机文件里，接口不会返回；与 LLM 密钥分别保存。保存同一地址时留空会沿用已存的 Embedding 密钥，可用 `clear_api_key` 单独清除
- `embedding_model`：该独立服务支持的向量模型
- `rag_enabled`：是否启用聊天自动检索；启用时必须同时有 `base_url` 和 `embedding_model`。没有配置 LLM 时也可以单独保存和启用知识库
- `config/rag.json` 包含密钥，请勿提交到版本库

## `config/mcp.json`

外部 MCP 服务器配置，默认由设置页「MCP 工具」维护；文件不存在表示没有配置 MCP 服务器。新增后形如：

```json
{
  "servers": [
    {
      "id": "filesystem",
      "name": "文件系统",
      "enabled": true,
      "transport": "stdio",
      "timeout": 60,
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/workspace"],
      "cwd": "",
      "env": {}
    },
    {
      "id": "remote_tools",
      "name": "远程工具",
      "enabled": true,
      "transport": "http",
      "timeout": 60,
      "url": "http://127.0.0.1:3001/mcp",
      "headers": {"Authorization": "Bearer <token>"}
    }
  ]
}
```

- `servers`：服务器数组；每项的 `id` 只能包含字母、数字、`_`、`-`，最长 40，不填时按 `name` 自动生成（同名依次加 `_2`、`_3`…）。设置页接口不返回 `env` / `headers` 的值，只返回键名。
- `name`：显示名称，最长 80 个字符；`enabled`：是否启用（默认 `true`）；`timeout`：请求超时秒数，1-600，默认 60。
- `transport: "stdio"`：必填 `command`；`args` 是字符串数组（也可写成每行一个的字符串），`cwd` 为可选工作目录（相对路径以项目根目录为基准），`env` 是附加到当前进程环境的环境变量对象。
- `transport: "http"`：必填 `url`（`http://` 或 `https://` 的 Streamable HTTP 端点）；`headers` 是可选请求头对象。旧版 `transport: "sse"` 不支持。
- 也兼容直接粘贴 Claude Desktop 风格的映射：`{"mcpServers": {"名字": {"command": "...", "args": [...]}}}`。设置页保存后会写成上面的 `servers` 数组格式。
- 写入时用原子 JSON；文件含环境变量 / 请求头等敏感信息，POSIX 下尝试设置权限 600，不要提交到公开仓库。

## `data/memory.md`（已停用）

长期记忆不再读写 `data/memory.md`，而是直接作为这个 agent 自己的日历里的记忆事项保存在
SQLite `data/friend.db` 的 `calendar_events` 表里。旧 `memory.md` 不会被读取、写入或自动迁移；需要保留的旧内容
请手动整理到日历，或确认不需要后删除。

记忆事项是 `type=memory` 的日历事项：

- `date` 是**记录日期**，`title` 放内容预览（最多 200 字），超长时 `notes` 放完整内容
- `remind_minutes` 固定为 `0`，不会触发提醒
- `save_memory` 默认记在今天，也可传 `date`（`YYYY-MM-DD`）指定记录日期；只追加，完全重复的内容跳过
- 记忆统一用日历存储：模型保存新记忆调用 `save_memory`；删除用 `delete_memory`（先用 `search_memory` 确认 ID，写入 `deleted_at` 做逻辑删除），用户可在日程页的回收站查看并手动彻底删除。聊天页和其他页面只读查看

## `work/`（工作空间）

支线可以查看、读取、写入、编辑文件并执行命令，根目录默认是容器里的 `/work`：

- Docker 会把宿主机 `./work`（或 `friends/<name>/work`）挂载到 `/work`
- 本地 Windows 直接运行时默认使用项目下的 `work/`
- 可用环境变量 `AIFRIEND_WORKSPACE` 覆盖
- 文件工具只能访问工作空间内的路径；`run_command` 的工作目录也在工作空间内，但命令本身仍能访问容器文件系统

工作空间没有固定结构，由用户和支线自行组织。

## `data/friend.db`（SQLite：会话与消息）

对话记录保存在 SQLite 的 `sessions` / `messages` 表；旧版 `data/main.json`、`data/sessions/*.json`、`data/archive/*.json` 首次启动时自动导入，旧文件改名为 `*.migrated`。

- `sessions`：`id`（唯一主会话 `main`、只读历史归档 `main-<YYYYMMDD-HHMMSS>` / 旧版 `s-...`）、`kind`（`live` / `archive`）、`title`、`started_at`、`archived_at`、`updated_at`、`deleted_at`、`memory_session_id`、`meta` JSON、`level`（会话层级：主会话恒为 1，历史会话为 2、3、4……越大越旧）
- `messages`：`session_id`、`id`、`seq`、`role`、`content`、`timestamp`、`hidden`、`kind`、`data` JSON。单条消息的完整内容（`steps` / `reasoning` / `options` / `answered` / `attachments` / `turn_id` 等展示字段）都在 `data` 里，`content` 列用于搜索与计数
- 只记录会话对话；支线内部的执行过程不会自动写入。用户消息在发送时立即写入，AI 回复在生成完成后写入；刷新页面不会丢已发送的消息
- 询问消息带 `options`（选项）和 `answered`（是否已回答）；未回答的提问刷新后仍可继续选择
- 带思考或工具的 AI 消息带 `steps`（展示步骤：`thinking` / `message` / `tool_call` / `tool_result`）和 `reasoning` / `reasoning_field`（思考原文，供带 tools 的请求回传）
- `distill` 把提炼结果和被提炼的原消息保存到 `data/distill/<时间>.json`，来源字段记录这次压缩：`summary_message_id`（主会话里的摘要消息 id）、`source_message_ids`（被压缩的原消息 id 列表）、`source_count` / `declared_content_count`、`source_start` / `source_end`（原消息在主会话中的起止序号）与 `archived_session_id`（归档会话 id）。被压缩的前缀会归档为新的历史会话（层级 2），全部旧历史层级 +1；主会话（层级 1）中原来的前缀被一条 `role=ai`、`kind=distill_summary` 的压缩摘要消息代替，后面保留最后 `keep_latest` 条，仍是同一条 `main`。摘要消息的 `data.distill` 存有 `time`（提炼记录时间）、`source_ids`、`source_count`、`archived_session_id` 等，页面据此展开查看原对话。随后通过 `read_distill` 读取最近一次 / 指定时间的提炼结果或原聊天记录
- 发送 `/new`（或 `POST /api/chat/new`）主动开启新会话：当前主会话消息归档为历史层级 2，全部旧历史层级 +1，`main` 清空消息并换新的 `memory_session_id` / `started_at`，层级重置为 1。只有第一次打开（库里还没有主会话）或旧主会话被逻辑删除后才会自动新建空白 `main`；旧版并行 live 会话首次启动时转为只读 `archive`。`/new` 不是普通消息，不写入聊天记录
- 分叉完成后的分支输出是 `delegate_task` 的工具结果：`hidden: true`、`role: "tool"`、`kind: "branch_result"`，附带原 `tool_call_id`、`tool_name`、`tool_arguments`。定时任务结果（`kind=scheduled_task`）和日历提醒（`kind=calendar_reminder`）保存为 `role: "user"` 的后台数据；旧会话可能还留有 `kind=auto_trigger` 的固定触发话术，新流程不再生成
- 日历提醒消息带 `kind=calendar_reminder` 和 `event_id`；用户确认后 `/api/history` 里的 `ackable` 变为 `false`

### 会话层级、历史会话与逻辑删除

- 聊天页不再显示左侧会话列表；聊天始终使用唯一主会话 `main`。各页面顶部统一显示「聊天」「日程」「知识库」「设置」（启用登录时还有「退出登录」）这组主导航，当前页高亮
- 会话层级 `level`：主会话恒为 1，历史会话 2、3、4……越大越旧。`/new`、`distill` 压缩或 `POST /api/context/conversation` 实际修改 / 删除消息时，`ConversationStore.advance_levels()` 把全部历史会话（含回收站）层级 +1；`/api/history` 的 `session` 与工具结果带 `level` / `current_level`
- 历史归档为只读：`GET /api/history/sessions` 列出摘要（带 `level`），`GET /api/history/sessions/<id>` 读取原文；已删除会话在设置页「已删除会话」查看原文并用 `POST /api/sessions/purge` 彻底删除（只能删已逻辑删除的会话）
- 模型工具：`list_history_sessions` 列出全部未删除会话摘要（含 `level`），支持 `query` 搜索与 `level` 过滤；`read_history_session` 读取简洁转录（`role` / `content` / `timestamp`，`limit` / `offset` 分页，返回 `level`）；`search_conversation_history` 逐条搜索并分页返回片段（带 `level`，支持 `level` 过滤）。已逻辑删除的会话对工具与搜索不可见
- `search_memory` 同时搜索记忆和全部未删除会话的对话记录（SQLite 全文关键词匹配，多个关键词需全部命中），对话结果带 `level`，可选 `level` 过滤
- 归档标题跳过以旧版固定自动提示开头的用户消息（消息本身仍保留在正文中）；`data/distill/` 的提炼记录与归档相互独立

## `data/friend.db`（SQLite：日历与提醒）

日历事项保存在 SQLite `calendar_events` 表（旧版 `data/calendar/YYYY-MM.json` 与 `data/calendar.json` 首次启动自动迁移，旧文件改名为 `*.migrated`）：

- 字段：`id`、`title`、`type`、`date`（`YYYY-MM-DD`）、`time`（可空 `HH:MM`）、`notes`、`remind_minutes`（默认 15，`0` 不提醒）、`reminded_at`、`acknowledged_at`、`created_at`、`updated_at`、`deleted_at`
- 这是这个 agent 自己的日历：日历归 agent 所有，用来记录它自己的信息、正在做的事和它周遭的信息，只是以「日历 / 日期事项」的概念存储；也可以记录与用户相关的事项
- `type`：`user` 表示与用户相关的事项，`friend` 表示 agent 自己的事项，`memory` 表示记忆事项（不提醒）；其他非空文本作为自定义分类保存（最多 40 个字符）
- 没有填 `time` 的事项按当天 `09:00` 计算开始时间；`reminded_at` 是已推送时间，`acknowledged_at` 是用户点「我看到了」的时间，之后不再提醒
- 修改日期或时间会清空这两个状态，重新计时；单个自然月最多 `2000` 条未删除事项
- **逻辑删除**：页面或模型工具删除只写入 `deleted_at`，不再显示 / 提醒，但事件仍保存在数据库；日程页的「回收站」标签显示已删除事项（含记忆），用户点「彻底删除」调用 `POST /api/calendar/events/purge` 才会真正删除
- 页面仍可编辑事项（`POST /api/calendar/events/update`）；模型工具只有 `add_calendar_event` / `list_calendar_events` / `delete_calendar_event`（逻辑删除），**没有修改工具**

### 定时任务（`scheduled_tasks` 表）

- 任务字段与旧 `data/tasks.json` 一致（首次启动自动迁移），支持 `daily` / `weekly` / `once` / `interval` 四种重复方式；`next_run_at` 由调度器检查
- 执行结果保存在 `last_result` / `last_error` 和最近 20 条 `runs` 里；`notify_chat=true` 时推送到主线
- 模型工具只有 `add_scheduled_task` / `list_scheduled_tasks` / `delete_scheduled_task`（逻辑删除），**没有修改工具**；页面仍可编辑 / 启停任务
- 删除写 `deleted_at`，任务不再执行、不再出现在任务列表；日程页「回收站」显示 `deleted_tasks`，用户可 `POST /api/tasks/purge` 彻底删除

## 分叉记录

每次分叉会写一个独立的 Markdown 文件：`data/branches/<时间>.md`，记录任务和最终结果。
同一秒内重复会追加序号。它只用于回看，不会进入模型上下文。

## `data/blackboard.json`（看板，多条事项）

```json
{
  "items": [
    {"id": "6eb3...", "content": "待办：周五前确认行程", "created_at": "2026-12-30T10:09:40",
     "updated_at": "2026-12-30T10:09:40", "updated_by": "model"}
  ],
  "updated_at": "2026-12-30T10:09:45",
  "updated_by": "model"
}
```

- 每条事项是独立记录，最多 `blackboard_max_chars` 字（默认 4000，可在设置页修改）；模型通过 `read_blackboard` / `write_blackboard` 工具增删改，用户可在 planner 页面的「看板」标签页逐条编辑
- 每次编辑（新增、修改、删除、覆盖、清空）前，会把所有事项拼接的旧内容备份到 `data/blackboard-backups/blackboard-<时间>.txt`；备份是纯文本，失败时不会写入新内容
- 旧版 `data/blackboard.txt`（纯文本黑板）或旧 `content` 格式的 `data/blackboard.json` 首次读取时会自动导入为一条事项，旧文件改名保留（`.migrated`）
- 看板内容不会自动注入模型上下文

## 旧文件

启动时不会读取、也不会自动迁移旧格式文件（`friend.md`、`llm.md`、`memory.json`、
`memory.md`）。需要保留的内容请手动转成当前格式，确认不需要后可以直接删除。
例外：旧版对话 JSON（`main.json` / `sessions/*.json` / `archive/*.json`）、日历 JSON
（`data/calendar/*.json` 与 `data/calendar.json`）和 `data/tasks.json` 会自动迁移进
`data/friend.db`，旧文件改名为 `*.migrated` 保留作备份，不会重复导入。
