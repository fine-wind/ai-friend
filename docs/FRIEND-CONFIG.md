# 配置与记忆

配置、本次会话、提炼记录和记忆用 JSON；小黑板正文、备份和相关元信息用纯文本。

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
- `dynamic_session_title`：内部开关「是否动态更新会话标题」，布尔值，默认 `true`；开启后当前会话标题根据会话内容自动生成并显示在聊天页左侧，关闭后显示「当前会话」
- 旧版本只保存在 `config/friend.json` 的 `send_key` 会在首次启动（还没有 `config/system.json` 时）沿用；保存系统设定后写入 `config/system.json`
- 可以在设置页「系统设定」里修改，保存后立即生效；发送快捷键需要刷新聊天页

## `config/memory.json`

```json
{
  "blackboard_max_chars": 4000
}
```

- `blackboard_max_chars`：小黑板内容最大长度（字），范围 `100-20000`，默认 `4000`；不能小于小黑板当前已有内容的长度
- 可以在设置页「记忆」里修改，保存后立即生效；模型写入和页面编辑都受此限制

## `config/llm.json`

```json
{
  "backend": "openai",
  "base_url": "http://host.docker.internal:11434/v1",
  "model": "qwen2.5:7b",
  "api_key": "sk-...",
  "embedding_model": "",
  "rag_enabled": false,
  "thinking_enabled": true,
  "thinking_level": "default",
  "updated_at": "2026-12-11T15:39:02"
}
```

- `backend`：`ollama` / `lmstudio` / `openai`
- `api_key` 只保存在本机文件里，接口不会返回；POSIX 下文件权限为 `600`
- `embedding_model`、`rag_enabled` 也可以由设置页「Embedding / RAG」单独保存
- `thinking_enabled`：是否允许模型思考，默认 `true`；为 `false` 时请求携带 `reasoning_effort: "none"` 关闭思考
- `thinking_level`：思考等级，`default`（不指定，由模型决定）/ `low` / `high` / `xhigh`，默认 `default`
- `config/llm.json` 已加入 `.gitignore`，不会提交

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
`data/calendar/` 的按月文件里。旧 `memory.md` 不会被读取、写入或自动迁移；需要保留的旧内容
请手动整理到日历，或确认不需要后删除。

记忆事项是 `type=memory` 的日历事项：

- `date` 是**记录日期**，`title` 放内容预览（最多 200 字），超长时 `notes` 放完整内容
- `remind_minutes` 固定为 `0`，不会触发提醒
- `save_memory` 默认记在今天，也可传 `date`（`YYYY-MM-DD`）指定记录日期；只追加，完全重复的内容跳过
- 记忆统一用日历存储：模型保存新记忆调用 `save_memory`；删除用 `delete_memory`（先用 `search_memory` 确认 ID），用户仍可在日历页直接删除。聊天页和其他页面只读查看

## `work/`（工作空间）

支线可以查看、读取、写入、编辑文件并执行命令，根目录默认是容器里的 `/work`：

- Docker 会把宿主机 `./work`（或 `friends/<name>/work`）挂载到 `/work`
- 本地 Windows 直接运行时默认使用项目下的 `work/`
- 可用环境变量 `AIFRIEND_WORKSPACE` 覆盖
- 文件工具只能访问工作空间内的路径；`run_command` 的工作目录也在工作空间内，但命令本身仍能访问容器文件系统

工作空间没有固定结构，由用户和支线自行组织。

## `data/main.json`（本次会话）

主线的本次会话保存在一个 JSON 里：

```json
{
  "version": "2.0",
  "session": {
    "id": "b3c1...",
    "started_at": "2026-12-14T14:00:00"
  },
  "updated_at": "2026-12-11T16:30:00",
  "messages": [
    {
      "id": "f3d7fff4-...",
      "timestamp": "2026-12-11T16:21:25",
      "role": "user",
      "content": "你好"
    }
  ]
}
```

- 只保存**本次会话**：`distill`、点击名称右侧的 ＋ 开启新会话、或点击历史会话继续对话后 `session.id` 换新
- 只记录主线对话；支线内部的执行过程不会写进来
- 用户消息在发送时立即写入，AI 回复在生成完成后写入；刷新页面不会丢已发送的消息
- 询问消息会额外带 `options`（选项）和 `answered`（是否已回答）；未回答的提问刷新后仍可继续选择
- 带思考或工具的 AI 消息会带 `steps`（展示步骤：`thinking` / `message` / `tool_call` / `tool_result`），以及 `reasoning` / `reasoning_field`（思考原文，供带 tools 的请求回传）；手工改写消息正文会清掉这些字段
- `distill` 会把提炼结果和被提炼的原消息保存到 `data/distill/<时间>.json`（`{"提炼": ..., "原内容": [...]}`）并开启新会话，不往 `main.json` 写提炼消息；随后通过 `read_distill` 读取最近一次 / 指定时间的提炼结果或原聊天记录
- 开启新会话时只把当前主线备份到 `data/archive/main-<YYYYMMDD-HHMMSS>.json`，立即清空 `main.json` 并换新 `session.id`，**不再自动总结或自动写入记忆 / 小黑板**。新会话开始后保持空白，不会主动发送消息或启动回复；第一条消息由操作者自己发送。`/new` 不再是特殊命令
- 消息可能带 `turn_id`，用于刷新页面后把“已从历史加载的消息”和“正在续接的 SSE 回复”去重
- 分叉完成后的分支输出是 `delegate_task` 的工具结果：`hidden: true`、`role: "tool"`、`kind: "branch_result"`，附带原 `tool_call_id`、`tool_name`、`tool_arguments`（以及可选的 `tool_call_reasoning` / 字段名）。拼请求时会补出配对的 assistant `tool_calls`
- 定时任务结果（`kind=scheduled_task`）和日历提醒（`kind=calendar_reminder`）不是工具，保存为 `role: "user"` 的后台数据；拼请求时包成 `<background_event kind="...">`，`system` 只放规则
- 旧会话里可能还留有 `kind=auto_trigger` 的固定触发话术；新流程不再生成，页面也不展示
- 日历提醒消息带 `kind=calendar_reminder` 和 `event_id`，是可见的后台提醒；用户确认后
  `/api/history` 里的 `ackable` 变为 `false`
- 由程序自动维护，手动改完需要重启

## `data/archive/main-<时间>.json`（历史会话归档）

每次开启新会话前，旧会话的完整消息保存为一个独立 JSON：

```json
{
  "version": "1.0",
  "archived_at": "2026-12-23T15:26:44.352522",
  "messages": [
    {"id": "...", "timestamp": "...", "role": "user", "content": "..."}
  ]
}
```

- 自动流程不会改写已有归档；同一秒出现第二次归档时文件名追加 `-1`、`-2`；聊天页删除或继续会话时会移除对应归档文件
- 聊天页头部下方的「历史会话」列表直接扫描这个目录。点击一条会话会调用 `POST /api/history/sessions/continue`：当前会话有消息时先归档，再把选中归档的消息载入 `main.json` 并移出历史列表，随后可直接在当前会话继续发送消息；`GET /api/history/sessions/<id>?include_hidden=1` 仍提供只读详情。列表可收起，每条会话可确认后删除（`POST /api/history/sessions/delete`，只删除对应的归档文件，不影响当前会话 / 提炼记录）
- 模型可用 `list_history_sessions` 列出归档、`read_history_session` 读取简洁转录（`role` / `content` / `timestamp`，支持 `limit` / `offset` 分页）；归档读取工具主线和分叉都可用，不会修改文件
- 归档与 `data/distill/` 的提炼记录相互独立；归档标题仍会跳过以旧版固定自动提示开头的用户消息（消息本身仍保留在正文中）

## `data/calendar/YYYY-MM.json`（日历与提醒）

事项按日期所在的月份分文件保存，每个自然月一个文件，例如
`data/calendar/2026-12.json`：

```json
{
  "version": "3.0",
  "month": "2026-12",
  "updated_at": "2026-12-14T12:00:00",
  "events": [
    {
      "id": "uuid",
      "title": "项目上线",
      "type": "user",
      "date": "2026-12-20",
      "time": "09:30",
      "notes": "提前准备好发布说明",
      "remind_minutes": 15,
      "reminded_at": "",
      "acknowledged_at": "",
      "created_at": "2026-12-14T12:00:00",
      "updated_at": "2026-12-14T12:00:00"
    }
  ]
}
```

- 这是这个 agent 自己的日历：日历归 agent 所有，用来记录 agent 自己的信息、正在做的事和它周遭的信息，只是以「日历 / 日期事项」的概念存储；也可以记录与用户相关的事项，不只是用户的日程表
- `remind_minutes`：提前多少分钟推送到主线；`0` 表示不提醒，默认 `15`，提前量不设上限
- `type`：事项类型，`user` 表示与用户相关的事项，`friend` 表示 agent 自己的事项（沿用旧类型值），`memory` 表示记忆事项（由记忆功能写入，不提醒）；其他非空文本会作为自定义分类保存（最多 40 个字符，例如 `工作`）；没有该字段的旧事项按 `user` 处理
- 没有填 `time` 的事项按当天 `09:00` 计算开始时间
- `reminded_at`：已经推送的时间；`acknowledged_at`：用户点「我看到了」的时间，之后不再提醒
- 修改日期或时间会清空这两个状态，重新计时
- 新增、修改或删除事项时只重写它所在月份的文件，其他月份不受影响；某月最后一条事项被删除后，该月文件会被移除
- 单个自然月最多 `2000` 条事项；不再有跨月份的全局条数上限
- 旧版单文件 `data/calendar.json` 会在首次启动时自动迁移成按月文件，旧文件重命名为 `data/calendar.json.migrated` 保留作备份，不会重复导入

## 分叉记录

每次分叉会写一个独立的 Markdown 文件：`data/branches/<时间>.md`，记录任务和最终结果。
同一秒内重复会追加序号。它只用于回看，不会进入模型上下文。

## `data/blackboard.txt`（小黑板，纯文本）

```text
待办：周五前确认行程
```

- 正文文件只有黑板原文，最多 `blackboard_max_chars` 字（默认 4000，可在设置页修改）；模型通过 `read_blackboard` / `write_blackboard` 工具读写，用户可在 planner 页面的「小黑板」标签页编辑
- 最后更新时间与写入者保存在同目录的 `data/blackboard.meta.txt`，也是纯文本，每行一个 `键=值`（`updated_at=...`、`updated_by=model|user`）
- 每次编辑（覆盖、追加、清空）前，会把旧正文备份到 `data/blackboard-backups/blackboard-<时间>.txt`；备份是纯文本，失败时不会写入新内容
- 旧版 `data/blackboard.json` 首次读取时会自动把 `content` 导入 `data/blackboard.txt`，旧 JSON 改名为 `data/blackboard.json.migrated` 保留；之后不再读写 JSON
- 小黑板内容不会自动注入模型上下文

## 旧文件

启动时不会读取、也不会自动迁移旧格式文件（`friend.md`、`llm.md`、`memory.json`、
`memory.md`）。需要保留的内容请手动转成当前格式，确认不需要后可以直接删除。
日历是例外：旧版 `data/calendar.json` 会自动迁移到 `data/calendar/`（见上）。
