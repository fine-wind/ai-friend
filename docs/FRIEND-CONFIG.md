# 配置与记忆

配置和本次会话用 JSON，**记忆**与**人格**用 Markdown，**深度记忆归档**按层级分别使用 Markdown 和 JSON。

发给模型的消息列表按「系统提示词 + 工具 + 人格 + 记忆 + 本次会话」拼：
system 只放规则与工具，人格和记忆放在紧随其后的 `<context>` 用户消息里作为背景
资料。详见 [系统设计](DESIGN.md#消息拼装每轮发给模型的内容)。

## `config/friend.json`

```json
{
  "name": "小虾",
  "system_prompt": "你是一个智慧、深思熟虑的同伴。",
  "send_key": "ctrl+enter"
}
```

- `name`：朋友名称，最多 80 个字符
- `send_key`：聊天页发送快捷键，`ctrl+enter`（默认，Enter 换行）或 `enter`（Enter 发送，Shift+Enter 换行）
- `system_prompt`：系统提示词，不能为空

可以在设置页「朋友设定」里修改，保存后立即生效。

## `config/memory.json`

```json
{
  "compress_percent": 10,
  "persona_percent": 20,
  "memory_percent": 20
}
```

- `compress_percent`：会话归档阈值（占上下文窗口），`1-100`，默认 `10`
- `persona_percent`：人格（内在感觉）最多占上下文窗口的百分比，`1-100`，默认 `20`
- `memory_percent`：记忆（记录的事项）最多占上下文窗口的百分比，`1-100`，默认 `20`
- 上下文窗口由后端 LLM 返回；后端没有返回时，百分比和自动归档暂不可用
- 可以在设置页「记忆与人格」里修改，保存后立即生效

## `config/llm.json`

```json
{
  "backend": "openai",
  "base_url": "http://host.docker.internal:11434/v1",
  "model": "qwen2.5:7b",
  "api_key": "sk-...",
  "embedding_model": "",
  "rag_enabled": false,
  "updated_at": "2026-12-11T15:39:02"
}
```

- `backend`：`ollama` / `lmstudio` / `openai`
- `api_key` 只保存在本机文件里，接口不会返回；POSIX 下文件权限为 `600`
- `embedding_model`、`rag_enabled` 也可以由设置页「Embedding / RAG」单独保存
- `config/llm.json` 已加入 `.gitignore`，不会提交

## `data/memory.md`（记忆：记录的事项）

只保存用户偏好、最近事件和长期记忆条目，不记录聊天流水账：

```markdown
# 记忆

- 用户 ID：89a7f9fe-...
- 创建时间：2026-12-11T15:02:41
- 更新时间：2026-12-11T16:30:00

## 当前状态

- 情绪：neutral
- 最近事件：

## 用户偏好

- 称呼：小明

## 长期记忆

> 用户喜欢喝咖啡。
> 2026-12-14 会话纪要：聊了咖啡偏好和早起习惯（归档 20261214-120000-abc123）
```

- 「当前状态」只用于页面展示：情绪每轮都会变，**不会**进入模型上下文；注入的是用户偏好、最近事件和长期记忆条目
- 可以直接阅读、搜索，也可以手动改；**运行期间修改可能被下一轮对话覆盖，建议改完重启**
- 复杂字段（如旧版本遗留的 `knowledge_base`、`relationships`）非空时会放进文末
  `## 附加数据` 的 JSON 代码块，正常使用不会出现

## `data/persona.md`（人格：内在感觉）

归档会话时，会把对话中确定下来、今后应保持的行为调整沉淀到这里：

```markdown
# 主线人格

- 更新时间：2026-12-14T12:00:00

## 行为调整

- [2026-12-14T12:00:00] 回答尽量简短。
- [2026-12-14T13:10:00] 称呼我为小明。
```

- 注入上下文时只取「行为调整」这一段，受 `config/memory.json` 的 `persona_percent` 限制；后端没有返回上下文窗口时不做截断
- 可以直接编辑；程序会自动去重并最多保留 50 条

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

- 只保存**本次会话**：会话归档后 `messages` 清空、`session.id` 换新
- 只记录主线对话；支线内部的执行过程不会写进来
- 用户消息在发送时立即写入，AI 回复在生成完成后写入；刷新页面不会丢已发送的消息
- 询问消息会额外带 `options`（选项）和 `answered`（是否已回答）；未回答的提问刷新后仍可继续选择
- 带思考或工具的 AI 消息会带 `steps`（展示步骤：`thinking` / `message` / `tool_call` / `tool_result`），以及 `reasoning` / `reasoning_field`（思考原文，供带 tools 的请求回传）；手工改写消息正文会清掉这些字段
- `distill` 提炼出的消息带 `kind: "distill"`、`sourceMsg` 数组（被替换的原消息，递归保存，可多层嵌套）、`instruction`（调用方生成的总结正文）和 `content_count`（提炼覆盖的原消息条数）；`steps` 记录总结正文。只有顶层消息进入模型上下文，`sourceMsg` 仅用于页面展示和保留原文
- 消息可能带 `turn_id`，用于刷新页面后把“已从历史加载的消息”和“正在续接的 SSE 回复”去重
- 分叉完成后的分支输出是 `delegate_task` 的工具结果：`hidden: true`、`role: "tool"`、`kind: "branch_result"`，附带原 `tool_call_id`、`tool_name`、`tool_arguments`（以及可选的 `tool_call_reasoning` / 字段名）。拼请求时会补出配对的 assistant `tool_calls`
- 定时任务结果（`kind=scheduled_task`）和日历提醒（`kind=calendar_reminder`）不是工具，保存为 `role: "user"` 的后台数据；拼请求时包成 `<background_event kind="...">`，`system` 只放规则与工具
- 旧会话里可能还留有 `kind=auto_trigger` 的固定触发话术；新流程不再生成，页面也不展示
- 日历提醒消息带 `kind=calendar_reminder` 和 `event_id`，是可见的后台提醒；用户确认后
  `/api/history` 里的 `ackable` 变为 `false`
- 由程序自动维护，手动改完需要重启

## `data/calendar.json`（日历与提醒）

```json
{
  "version": "2.0",
  "updated_at": "2026-12-14T12:00:00",
  "events": [
    {
      "id": "uuid",
      "title": "项目上线",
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

- `remind_minutes`：提前多少分钟推送到主线；`0` 表示不提醒，默认 `15`，提前量不设上限
- 没有填 `time` 的事项按当天 `09:00` 计算开始时间
- `reminded_at`：已经推送的时间；`acknowledged_at`：用户点「我看到了」的时间，之后不再提醒
- 修改日期或时间会清空这两个状态，重新计时

## `data/deep_memory/`（深度记忆归档）

按日期建文件夹，每条归档一个记录目录，每一层单独一个文件：

```text
data/deep_memory/
└── 2026-12-14/
    └── 20261214-120000-abc123/
        ├── meta.json      # 主题、时间、消息数、行为调整
        ├── brief.md       # 简要
        ├── overview.md    # 概况
        ├── detail.md      # 详细
        └── raw.json       # 原生数据（原始消息）
```

- `brief.md`：一句话，写进记忆条目的就是这一层
- `overview.md`：一段话，保留关键事实、结论和当前状态
- `detail.md`：结构化列表，记录事件、决定、偏好和未决问题
- `raw.json`：原始消息数组，每条包含 `role` / `content` / `timestamp` / `id`
- `meta.json`：归档 ID、创建时间、主题、消息数、行为调整等元数据

示例：

```markdown
<!-- brief.md -->
用户喜欢早上喝咖啡。
```

```json
{
  "version": "2.0",
  "id": "20261214-120000-abc123",
  "created_at": "2026-12-14T12:00:00",
  "topic": "咖啡偏好",
  "message_count": 12,
  "behavior_changes": ["回答尽量简短"]
}
```

- 四个层级：`brief`（简要）→ `overview`（概况）→ `detail`（详细）→ `raw`（原生数据）
- 主线不直接读取；需要时由主线委派支线，支线用 `search_deep_memory` 逐级检索并汇总
- 由程序自动维护，可以手动阅读；手动改坏会在读取时被跳过
- 旧版根目录单文件 `data/deep_memory/<id>.json` 会在启动时自动迁移到新结构，原文件移到
  `data/deep_memory/_legacy/` 留档

## 分叉记录

每次分叉会写一个独立的 Markdown 文件：`data/branches/<时间>.md`，记录任务和最终结果。
同一秒内重复会追加序号。它只用于回看，不会进入模型上下文。

## 旧文件

启动时不会读取、也不会自动迁移旧格式文件（`friend.md`、`llm.md`、`memory.json`，
以及旧 `memory.md` 里的 `## 对话历史`）。需要保留的内容请手动转成当前格式，
确认不需要后可以直接删除。
