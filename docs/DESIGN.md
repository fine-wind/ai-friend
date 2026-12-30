# 系统设计

## 消息拼装（每轮发给模型的内容）

每轮发给模型的消息固定按这个顺序拼：

```text
messages = [
    {"role": "system", "content": 系统提示词 + 背景数据说明},
    ...本次会话（user / assistant 逐条）,
]
```

| 段 | 内容 | 角色 | 来源 |
| --- | --- | --- | --- |
| 系统提示词 | 身份设定 | system | `config/friend.json` 的 `system_prompt` |
| 本次会话 | 当前会话的消息（含隐藏的后台事件） | user / assistant | SQLite `sessions` / `messages`（`data/friend.db`） |

规则：

- **工具定义不写进 messages**：主线工具注册表通过请求体的 `tools` 参数随每次模型请求发送，`messages` 里不再重复工具清单（工具调用历史仍按 `assistant.tool_calls` / `tool` 消息保留）。
- **只有一条 system**：放规则。长期记忆不再自动注入 messages（主线和分叉都不放进 system，也不作为 user 消息附带），需要时由模型调用 `search_memory` 工具检索；这样也避免记忆内容被当成规则或用户输入。
- **后台任务输出不是 system 消息**：分叉完成后的输出是 `delegate_task` 的工具结果，保存为 `role=tool` 的后台消息（带对应的 `tool_call_id`），拼请求时在它前面补出配对的 assistant `tool_calls`，保证工具结果协议合法。定时任务结果和日历提醒不是工具，作为 user 角色的后台数据保存，拼请求时包成 `<background_event kind="...">…</background_event>`。这样 system 始终只放规则，后台输出也不会获得比用户输入更高的指令优先级。
- **不再追加固定触发话术**：新的后台事件完成时只写入结果本身，随后直接续接一轮主线（不新增 user 消息、不追加 `（后台事件）……回复用户` 之类的固定话术）；模型根据最后一条后台事件 / 工具结果继续生成回复。旧会话里遗留的 `auto_trigger` 消息仍可留在模型历史中，但页面不再展示。
- **稳定性**：没有改系统提示词时，这条前缀消息逐字节不变，方便复用前缀缓存。所以时间、记忆、RAG 检索结果都不进入它。
- **知识库检索结果**附在本次会话最后一条用户消息后面（`[知识库检索结果] …`），不会改动前缀。
- **知识库是软删除**：`data/knowledge_catalog.json` 保存稳定 ID 和 `deleted_at`；删除只写标记，原文件保留。所有列表/读取/修改/索引/检索都排除已删除文档，只有知识库页面的回收站可以查看和恢复。
- `config/memory.json` 的 `blackboard_max_chars` 控制看板内容最大长度（默认 4000 字，范围 100-20000）；主线和分叉都不会自动注入记忆。
- 消息里有 `hidden=true` 的程序内部事件：分叉结果（`role=tool`）、定时任务结果（user 后台数据），以及旧版本残留的自动轮次触发词。它们会进入模型上下文；`GET /api/history` 默认过滤，聊天页请求 `include_hidden=1` 后，分叉结果按 `tool_call_id` 汇入原工具折叠块，定时任务结果按后台消息展示；旧 `auto_trigger` 不在页面显示。
- **提炼（distill）**：消息 ID 只在程序内部使用，不进入模型请求或回复正文。`distill` 中，主线模型自己生成总结正文，通过 `instruction` 传入，并用 `content_count` 说明覆盖了多少条原消息；工具用 `keep_latest` 指定主线历史最后面保留多少条消息（默认 4），把前面的连续消息作为原内容，和提炼结果一起按时间保存到 `data/distill/<时间>.json`，把被压缩的前缀归档为**历史层级 2**，旧历史层级全部 +1，并在主会话（层级恒为 1）里用一条带来源记录的压缩摘要消息（`kind=distill_summary`）代替前缀，后面保留最后 `keep_latest` 条消息——不会新建会话；页面可展开摘要逐层查看被压缩的原对话。随后主线必须调用 `read_distill` 读取最近一次提炼结果；需要某一次时传 `time`，需要原聊天记录时再传 `raw=true`。

## 本次会话（唯一主会话 + 会话层级）

- **只有一条主会话**：聊天始终使用 SQLite `data/friend.db` 里的 `main`（`kind=live`）。聊天页没有 ＋ 按钮、没有会话列表；`/api/sessions/new`、`/api/sessions/delete`、`/api/history/sessions/continue` 等接口已移除。`main` 只在第一次打开（数据库里还没有主会话）时由 `ConversationStore.ensure_main_session()` 创建，之后每次打开（包括重启）都复用同一条主会话及其全部消息。旧主会话被逻辑删除后，再次打开才会新建空白 `main`，旧主会话改名为 `deleted-main-<时间>` 留在回收站。
- 全部会话（主会话 `main` 与只读历史归档 `main-...` / `s-...`）都存在 SQLite `sessions` + `messages` 表里：`sessions` 存会话元数据与 `started_at` / `archived_at` / `deleted_at` / `level`，`messages` 逐条保存消息（`data` 列是完整消息 JSON）。旧版 `main.json` / `sessions/*.json` / `archive/*.json` 首次启动自动迁移并改名为 `*.migrated`。
- **旧并行会话迁移**：新版本首次启动时，除 `main` 以外的旧 `live` 会话（`s-...`）自动转为 `kind=archive` 的历史会话（`archived_at` 取最后更新时间），消息一条不丢；它们不能再继续聊天，但可被历史会话工具检索。
- **会话层级 `level`**：`sessions.level` 列。主会话**恒为 1**（当前正在聊的永远是第一层）；历史会话按新旧排列为 2、3、4……（2 = 最近一段历史，数字越大越旧）。旧库首次升级时，其余历史会话按 `archived_at / updated_at` 从新到旧依次分配 2、3、4……。发生「其他动作」（`/new`、`distill` 压缩、手工修改 / 删除会话消息 `POST /api/context/conversation`）时，`ConversationStore.advance_levels(reason)` 把**全部历史会话**（含回收站）层级 +1（2→3、3→4……），主会话仍保持 1。`GET /api/history`、`get_current_session()` 等返回的 `session` 带 `level`，工具结果也带 `level`、`current_level` 与 `level_summary`。
- **`/new` 命令**：在聊天输入框发送 `/new`（或调用 `POST /api/chat/new`）会主动开启新会话：当前主会话的全部消息复制为一条 `kind=archive` 的历史会话（层级 2），所有旧历史层级 +1；`main` 仍是同一行但清空消息、换新的 `memory_session_id` 与 `started_at`、层级重置为 1。正在回复时会先取消旧轮次。聊天流返回 `done`（`history_changed=true`、`new_conversation=true`、`history_level=2`），页面刷新到空白新会话并显示提示。`/new` 不是普通消息，不会写入聊天记录。
- 系统设定 `config/system.json` 的 `dynamic_session_title`（默认开启）控制 `session.title`：开启时 `GET /api/history`、聊天流 `done` 事件等返回的 `session` 会附带根据第一条真实用户消息生成的 `title`，浏览器标签标题随之更新；关闭时 `session` 不带 `title`。会话标题不写入模型上下文。

### 历史会话与回收站（只读）

- 聊天页已移除左侧会话列表与「历史会话」只读查看条。各页面顶部统一使用同一组主导航：「聊天」「日程」「知识库」「设置」（启用登录时还有「退出登录」），当前页高亮；不再额外放置返回聊天、Embedding 配置、已删除会话等重复入口。
- 历史会话只读接口保留：`GET /api/history/sessions` 列出未删除归档会话摘要（每条带 `level`），`GET /api/history/sessions/<id>` 读取完整消息（`?include_hidden=1` / `?include_deleted=1`）。当前没有通过网页继续 / 载入历史会话的入口。
- 设置页「已删除会话」卡片：`GET /api/sessions/deleted` 列出全部逻辑删除的会话（标题、删除时间、消息数、预览、层级），点「查看消息」通过 `GET /api/history/sessions/<id>?include_deleted=1` 读取原文；点「彻底删除」调用 `POST /api/sessions/purge` 真正删除该会话及消息（只能删除已逻辑删除的会话），无法恢复。
- 模型工具（主线和分叉都可用，看不到已逻辑删除的会话）：`list_history_sessions` 列出未删除会话摘要（含 `archived`、`level`，支持 `query` 关键词搜索与 `level` 过滤，结果带 `current_level` 与 `level_summary` 各层级会话数）；`read_history_session` 按 `id` 读取任意未删除会话的简洁转录，支持 `limit` / `offset` 分页，返回会话的 `level`；`search_conversation_history` 逐条搜索并分页，支持 `level` 过滤，命中带 `level`。`search_memory` 的对话命中带 `level`，也可选 `level` 过滤。`read_distill` 返回该条提炼记录对应的历史层级。
- 搜索层级结构的推荐流程：先 `list_history_sessions()` 看 `level_summary` → 用 `list_history_sessions(level=N, query="关键词")` 找该层的会话 → `read_history_session(id=...)` 读全文；逐条搜索用 `search_conversation_history(query=..., level=N)`。

### 对话提炼（distill）

`distill` 把主线历史前面的一段连续消息提炼成总结，压缩主会话，把被压缩的前缀归档到历史层级 2 并把所有旧历史层级 +1；原消息被替换成一条有来源记录的**压缩摘要**：

- `keep_latest` 指定最后留多少条消息不提炼（默认 4）；这些消息留在主会话里，前面的连续消息作为原内容。压缩后主会话消息为 `[压缩摘要, ...最后 keep_latest 条原消息]`，摘要代替被压缩的原消息，不会丢下「这里曾经压缩过什么」的线索。
- 提炼结果与原内容保存到 `data/distill/<YYYYMMDD-HHMMSS>.json`，同一秒重复时追加 `-1`、`-2`：

```json
{
  "提炼": "提炼后的总结",
  "原内容": [
    {"id": "b", "role": "user", "content": "..."},
    {"id": "c", "role": "ai", "content": "..."}
  ],
  "level": 2,
  "session_id": "main",
  "summary_message_id": "summary-id",
  "source_message_ids": ["b", "c"],
  "source_count": 2,
  "source_start": 0,
  "source_end": 1,
  "archived_session_id": "main-20261216-110308"
}
```

- 保存后在同一把锁内：`advance_levels()` 把旧历史层级 +1；把被压缩的前缀 `archive_session(..., level=2)` 成新的历史会话（`archived_session_id`）并补写进提炼记录；再在主会话里写入一条 `role=ai`、`kind=distill_summary` 的摘要消息（id 为 `summary_message_id`，`content` 为 `instruction`），其 `distill` 元数据记录 `time`（提炼记录时间）、`source_ids`（被压缩的原消息 id 列表，对应 `原内容`）、`source_count` / `content_count`、`archived_session_id` 与 `level`；最后把主会话替换为 `[摘要, ...最后 keep_latest 条]`。`session_id` 始终是 `main`，`memory_session_id` 不变，不新建会话。提炼记录里 `level` 为对应的历史层级 2。
- 工具返回 `level`（主会话 1）、`history_level`（2）、`archived_session_id`、`shifted_sessions`、`summary_recorded`、`remaining_messages`（保留的尾部原消息数）、`history_messages`（摘要 + 尾部的总条数）与 `session`（含 `level`）；`read_distill` 的结果带记录的 `level`。消息 id 与来源 id 只在程序内部记录，不返回给模型。
- 工具返回保存时间（如 `20261216-110308`），模型随后必须调用 `read_distill`（不传参数）读取最近一次提炼结果，再继续回复。
- `read_distill` 的三个用法：不传 `time` 读最近一次结果；传 `time` 读某一次结果；再传 `raw=true` 读那次提炼的原聊天记录。指定时间不存在时返回错误和可用时间。
- 提炼是在模型工具循环中同步执行的；当前这一轮请求仍保留原有工具循环上下文，下一次请求和下一轮对话使用压缩后的主会话消息（同一 `main`，主会话层级仍为 1）：模型会看到压缩摘要，请求里给摘要加上「此前对话的压缩摘要，由 N 条原消息压缩而成」前缀，被压缩的原文不再逐条发给模型。多次压缩时，较早的摘要消息本身作为原消息被再次压缩，来源链可以嵌套追溯。
- 聊天页刷新或 `done(history_changed=true)` 后把 `kind=distill_summary` 渲染成「压缩摘要」卡片：默认折叠（摘要预览 +「由 N 条对话压缩而成」）；展开显示完整摘要，并按 `distill.time` 调 `GET /api/distill/<time>` 懒加载 `原内容`，逐条显示被压缩的原文（角色、时间、内容、附件名）。嵌套摘要卡片可继续展开更早的原对话。

## 聊天页的主线步骤展示

主线每轮调用模型时产生的过程会整理成一条 AI 消息里的 `steps`，按发生顺序展示：

```text
思考（折叠）
回复的消息（直接可见）
工具调用 / 工具返回结果（折叠成一组）
回复的消息（直接可见）
...
```

- **主线回复不折叠**，始终直接显示；折叠的是思考（单独的 `<details>`）、工具部分、后台消息和压缩摘要。
- 聊天页所有动态折叠块（思考、工具调用组、后台消息、压缩摘要）展开后，底部都有「收起」按钮：读到长内容末尾可直接从下方收起并把焦点 / 视野带回顶部标题；顶部 `summary` 仍可正常展开 / 收起，所以上下两侧都能收起。
- 连续的 `tool_call` / `tool_result` 放进同一个 `<details class="tool-group">`，标题类似「工具调用 · 分叉（delegate_task）」/「工具调用 · 提炼（distill）」，默认折叠；展开后能看到工具参数和工具返回结果。
- 分叉完成的输出就是 `delegate_task` 的工具返回结果：以 `role=tool`、`kind=branch_result`、带原 `tool_call_id` 的隐藏消息写进 SQLite 的当前会话消息。页面按 `tool_call_id` 把这段输出填进对应的工具调用项；当次同步的「已受理」回执不进入 steps，也不显示为工具结果。旧数据里按 `task_id` 关联的分支结果也会替换原来的「已受理」回执。
- 后台非工具事件（定时任务结果、日历提醒）按后台消息展示；旧版本的自动轮次触发词不再展示。
- 思考来自模型的 `reasoning_content` / `reasoning` 字段，也兼容 `content` 数组里的 thinking 分片；思考、工具调用和工具结果的原文都保留在 SQLite 的会话消息里，刷新页面后仍能展开查看。
- 思考内容不删除、不分页截断：展开区域显示完整原文并自动换行，不使用横向滚动。折叠标题「思考 ·」后在单行内按段预览，一段放不下时从最左侧开始显示下一段。
- **压缩摘要卡片**：默认折叠，标题行显示「压缩摘要」、来源数量、摘要预览和「点击展开原文」；展开后显示完整摘要和「被压缩的原对话（N 条）」。原对话按需请求 `/api/distill/<time>`，不把大段原文塞进 `/api/history`；加载失败时显示错误和「重试」。较早的摘要被再次压缩时，原文列表里嵌套一张更早的摘要卡片，可以继续展开。
- `tool_start` 实时追加工具调用；工具的正式结果由后台写回历史，页面在 `branch_done` / `turn_started` 后刷新历史时补进对应工具组。`ask_user` 的问题和选项直接可见，`ask_user` 工具调用本身放在工具折叠块里。
- `steps` 只用于页面展示，不会作为消息发给模型；AI 消息的 `content` 仍是模型回复正文，供本次会话上下文使用。
- 思考原文另存为 `reasoning` / `reasoning_field`。请求携带 tools 时按原字段回传给模型，因为 DeepSeek 等思考模型要求工具调用后续请求完整回传 `reasoning_content`；分叉上下文也保留这份字段。
- 设置页可以开关模型思考并选择思考等级：请求体通过 `reasoning_effort` 传递（关闭时为 `none`，指定等级时为 `low` / `high` / `xhigh`，默认不传、由模型决定）；支持哪些等级取决于模型模板。
- 分叉完成后写回 `role=tool` 的结果，并直接触发主线续接生成回复；不追加任何固定 user 话术。分叉仍在后台执行时，主线可以先回复「已经在处理了」；真正结果到达后由 `delegate_task` 的 tool 结果补齐。
- 聊天页默认跟随模型回复自动滚到底部；用户向上滑动或滚轮上滚后暂停跟随，滑回底部后恢复，发送新消息时重新回到底部。

## 主线与支线（异步）

- **只有一条主线**：用户消息在请求开始时立即写入 SQLite，AI 回复在完成后写入；回复在后台线程执行，页面刷新/断开不会中止，可用 `/api/chat/status` + `/api/chat/resume` 续接。
- **主线可以直接使用全部工具**：查时间、检索记忆 / 知识库、读写工作空间文件、执行命令、日历和定时任务等都不必再经过分叉；只有需要异步执行、长时间运行或把完整任务交给分支时才调用 `delegate_task`。
- **只有主线能触发支线**：主线调用 `delegate_task`，把完整任务描述交给分叉。支线的工具列表里没有 `delegate_task`、`ask_user`、`distill`、`read_distill`（只读的历史会话工具 `list_history_sessions` / `read_history_session` 主线和分叉都可用）；误调用会收到只能在主线使用的错误。
- **分叉是异步的**：`delegate_task` 立刻返回 `{"ok": true, "accepted": true, "task_id": ...}`，主线先告诉用户「已经在处理了」，**不等待**分支结果，也不该为同一件事重复调用。
- **结果回调**：分支在后台线程执行完后，输出作为 `delegate_task` 的工具结果写回主线（隐藏的 `role=tool` 消息，带 `tool_call_id`、`tool_arguments` 等）；随后直接续接一轮主线，模型基于这个 tool 结果用自己的语气回复用户，不追加固定触发话术。
- **支线上下文**：系统块（系统提示词 + 分叉指令 + 工作空间根目录）+ 主线最近的 10 条 `user` / `assistant` 纯文本 + `【分叉任务】…`；不自动注入记忆，需要时用 `search_memory` / `read_blackboard` 等工具查询；工具结果只在分叉内部使用。
- **分叉记录**：每次分叉写成 `data/branches/<时间>.md`，同一秒内重复会追加序号。

## 后台事件推送

后台线程（分叉、定时任务、日历提醒）通过 `AIFriend.event_sink` 发布事件，聊天页通过 `GET /api/events`（SSE）订阅：

| 事件 | 触发时机 |
| --- | --- |
| `turn_started` | 后台事件触发了新一轮主线（前端会刷新历史并续接这条回复） |
| `branch_done` | 分叉完成 |
| `scheduled_task` | 定时任务执行完成 |
| `calendar_reminder` | 日历提醒已推送 |
| `calendar_ack` | 用户确认已看到提醒 |

- **定时任务**：到期任务在独立上下文里执行，结果写进任务的 `last_result` / `last_error` 和 `runs`，并以隐藏后台事件（user 角色、模型侧包成 `<background_event>`）推送到主线，然后直接续接一轮回复（`notify_chat=true` 时）。
- **日历提醒**：每个事项自带 `remind_minutes`（提前多少分钟，`0` 表示不提醒，默认 `15`，**不设上限**）。调度器每 15 秒检查一次，到点推送给主线：一条可见的后台提醒消息（user 角色的 `calendar_reminder`，页面仍按系统提醒样式展示）+ 一轮自动续接回复。
- **确认收到**：提醒消息在聊天页带「✓ 我看到了」按钮，点击后写入事项的 `acknowledged_at`，之后不再提醒；推送过但没确认的事项也会因为 `reminded_at` 不再重复推送。修改事项日期或时间会清空这两个状态，重新计时。
- 没有时间的事项按当天 `09:00` 计算开始时间；事项开始 1 小时后不再补推。

## 记忆

- **记忆 = 记录下来的事项**：长期记忆直接保存在这个 agent 自己的日历（SQLite `calendar_events` 表）里，事项类型为 `memory`，按记录日期保存；`save_memory` / `search_memory` 直接读写日历，不再读写 `data/memory.md`。`save_memory` 默认记在今天，也可传 `date` 指定日期。标题放内容预览，超长内容放备注；记忆事项不提醒。`search_memory` 会把查询按空格/逗号等拆成多个关键词并要求全部命中；单条内容超过 1000 字时截断并标记 `truncated=true`，结果被 `limit` 截掉时标记 `has_more=true`。`search_memory` 除记忆外还会通过 SQLite 搜索**全部未删除会话**的对话记录，结果带 `session_id` / `session_title` / `archived`。
- **记忆用这个 agent 自己的日历存储和删除**：写入只追加，重复内容跳过但不会自动取代或删除旧条目。工具 `delete_memory` 按记忆 ID 从这个 agent 自己的日历里删除 `type=memory` 的事项；它的描述提示模型：这个日历归 agent 所有，用来记录它自己的信息和周遭的信息，记忆统一用日历存储，保存用 `save_memory`，删除前先用 `search_memory` 确认 ID。普通日历工具仍不能修改或删除记忆事项。用户也可以在日历页点击记忆事项删除（`/api/calendar/events/delete`，另保留 `/api/calendar/memories/delete` 作为删除记忆的别名）。
- 主线和分叉都不会自动把记忆块注入模型请求，模型需要时调用 `search_memory` 工具检索。
- 记忆块预览直接显示全部记忆记录，不再按百分比截断。

## 看板

- 用户和模型共享的记事板，由多条独立事项组成，保存在 `data/blackboard.json`（每条事项含 `id / content / created_at / updated_at / updated_by`，可以单独新增、修改、删除）。
- 每次编辑（新增、修改、删除、覆盖、清空，无论来自页面还是模型工具）前，先把所有事项按顺序拼接的旧内容备份到 `data/blackboard-backups/blackboard-<时间>.txt`；备份失败则本次编辑不执行。
- 模型通过 `read_blackboard` / `write_blackboard` 工具读写：`mode=append` 新增一条（默认）、`mode=update` 改指定事项、`mode=delete` 删除指定事项、`mode=replace` 用一条事项覆盖整个看板、`mode=clear` 清空。主线和分叉都可以使用这两个工具。
- 内容最大长度在设置页「记忆」里配置（`config/memory.json` 的 `blackboard_max_chars`，默认 4000 字，范围 100-20000）；模型写入、页面编辑和追加都受此限制，上限不能小于当前已有内容长度。
- 看板内容不会自动注入上下文，模型需要时调用 `read_blackboard` 读取。
- planner 页面有「看板」标签页，以看板形式展示事项（一条事项一张卡片，文本框高度随内容自适应），按更新时间倒序排列；未编辑时每 5 秒自动刷新，并显示最后更新时间与写入者（模型/用户）。接口为 `GET /api/blackboard` / `POST /api/blackboard`。
- 首次升级时如果只有旧版 `data/blackboard.txt`（纯文本黑板）或旧 `content` 格式的 `data/blackboard.json`，会自动导入为一条事项，旧文件改名保留。

## 工作空间

支线可以处理文件和命令，主线通过 `delegate_task` 把这类任务交给支线：

- 文件工具：`list_files`、`read_file`、`write_file`、`edit_file`、`view_image`（读取图片并直接展示给模型）
- 命令工具：`run_command`
- 默认根目录：容器内 `/work`；本地 Windows 为项目下的 `work/`；可用 `AIFRIEND_WORKSPACE` 覆盖
- Docker 把宿主机 `./work`（或 `friends/<name>/work`）挂载到 `/work`
- 所有路径参数都相对于工作空间根目录；路径解析后会检查是否越界
- `write_file` 默认不覆盖已有文件，需要覆盖时显式传 `overwrite=true`

## MCP 扩展工具

AI 朋友可以作为 MCP 客户端连接外部服务器，把对方的 tools 合并进自己的工具注册表：

- 配置保存在 `config/mcp.json`（格式见 [配置与记忆](FRIEND-CONFIG.md#configmcpjson)），由设置页「MCP 工具」卡片维护；`code/core/mcp.py` 用标准库实现 MCP 握手与 JSON-RPC 2.0，不引入第三方依赖。
- 支持两种传输：`stdio`（启动本地子进程，stdin/stdout 换行分隔 JSON-RPC，stderr 收集为错误详情）和 Streamable HTTP（POST JSON-RPC，响应可以是 `application/json` 或 `text/event-stream` 的 SSE，带 `Mcp-Session-Id` / `MCP-Protocol-Version` 请求头，断开时尽力 DELETE 会话）。
- 服务器连接在后台进行，不阻塞 Web 服务启动；状态为 `idle` → `connecting` → `ready` / `error`。`MCPManager` 通过 change callback 通知 `AIFriend._refresh_tool_definitions()` 重建主线和分叉的工具快照，因此下一轮模型请求就能看到新工具或不再看到已断开的工具。
- `ToolRegistry.groups()` 的动态 `mcp` 分组把 `MCPManager.tool_bindings()` 转成普通 OpenAI 函数定义和 handler。暴露名 `mcp__<服务器 id>__<清理后的工具名>` 最多 64 个字符、只含 `[A-Za-z0-9_-]`；多个工具或服务器重名时追加短哈希后缀保证唯一。参数 JSON Schema 原样透传（只补缺失的 `type: object` / `properties`），描述加 `[MCP:服务器名]` 前缀。
- 主线和分叉都能使用 MCP 工具；定时任务执行也有分叉工具列表，因此同样可用。`delegate_task`、`ask_user` 等主线专属限制不影响 MCP 工具。
- 调用 `tools/call` 的结果统一转成内置工具的 JSON 形态：文本块拼成 `content`，图片 / 音频 / 二进制资源用占位说明避免把 base64 塞进上下文，`structuredContent` 在 30000 字内附到 `structured_content`；`isError=true` 映射为 `{"ok": false, "error": ...}`，但不改变服务器连接状态。
- 传输失败（进程退出、请求超时、HTTP 错误、SSE 提前结束等）会把服务器置为 `error`，工具从下一轮快照中移除，并保留错误文本供设置页展示；使用「重连」重新走 `initialize` → `notifications/initialized` → `tools/list`。工具自身返回的 JSON-RPC 错误只影响本次调用结果。
- 生命周期：`AIFriend` 初始化完成后调用 `mcp.start()` 后台连接已启用的服务器，`AIFriend.close()`（Web 服务退出时调用）关闭客户端并结束子进程；有界进程退出用进程树终止，Windows 使用 `taskkill /T /F` 或 `terminate`。设置页保存后立即重连，不需要重启。
- 限制：只接入 MCP tools；resources、prompts、sampling 等能力未接入；不支持旧版 HTTP+SSE 传输；不订阅 `tools/list_changed` 通知，工具列表变化后通过「重连」刷新。stdio 命令在服务进程所在环境执行（Docker 内需自行保证运行时存在），属于受信任配置，设置页不应直接暴露公网。

## 停止、插话与重试

模型回复还没结束时，聊天页的发送与插话分成两步：

- 回复进行中发送消息会先进入「待发送」面板，不打断当前回复；可以编辑或取消
- 点击待发送面板里的「发送」才会立即插话：先停止旧回复，再把待发送消息发出；这个按钮始终可用（不是灰色）
- 不点击待发送的「发送」时，当前回复结束后会自动发送待发送消息
- 发送按钮在输入框为空时变为停止键；输入框有内容时变为发送键（发送后进入待发送）；旁边也会显示独立的停止键，随时可以停止推理（`POST /api/chat/stop`）
- 停止时已经生成的部分回复和思考会保存到历史，并标记为 `interrupted`；页面显示「已停止生成」
- 模型没有回应（报错、空回复或连接中断）时，错误提示旁提供「重试」按钮；重试不会重复写入用户消息（`POST /api/chat/retry`）
- 只有错误明确说明后端不接受 `tools` 参数、且本轮还没产出任何内容（思考 / 正文 / 工具调用）时，才会降级为不带工具的普通对话；超时、断线、限流、鉴权失败等仍按模型错误提示并可重试。生成回复的等待超时默认 300 秒，可在设置页「LLM 后端」调整为 1-3600 秒（保存到 `config/llm.json` 的 `generate_timeout`，优先于 `AIFRIEND_GENERATE_TIMEOUT`）
- 后端收到新的聊天请求时，如果上一轮仍在进行，会先取消旧轮次再开始新轮次

## 多模态附件

- 输入框支持选择文件、直接粘贴图片/文件，也支持图片、音频、视频和文档；上传后显示缩略图/文件名，可逐个移除
- 附件保存在 `data/uploads/<id>.bin`，元数据在 `<id>.json`；聊天历史只保存元数据，模型请求时再读取
- 模型请求按附件类型转成 OpenAI 兼容内容块：图片 `image_url`、音频 `input_audio`、视频 `video_url`、PDF `file`、文本文件截断后作为 `text`；其他二进制只附带文件名和类型说明
- 模型可以直接识别用户消息里的图片/视频；工作空间里的截图或图片通过 `view_image` 工具读取，工具会把图片作为视觉输入加入下一轮模型请求，模型不需要用 OCR 代替看图
- 附件接口：`POST /api/attachments`（原始二进制或 JSON base64）与 `GET /api/attachments/<id>`

## 上下文情况提示

聊天页发送按钮左侧的百分比圈圈显示当前上下文占窗口的比例，悬停/点击可以看到明细：

- `系统提示词`：`config/friend.json` 的身份设定
- `工具`：只读查看主线与分叉的工具定义
- `记忆（记录的事项）`：只读查看记忆块预览、偏好和长期记忆条目（主线和分叉都不自动注入）
- `本次会话`：逐条查看、修改或删除当前会话消息
- `知识库检索（最近一轮）`：最近一次命中的片段与索引状态

数据来自 `GET /api/context/usage`、`GET /api/context/detail`、生成过程中的 `context_usage` 事件和每轮结束时的 `done` 事件。生成过程中会随着思考、正文和工具结果实时估算尚未落盘的草稿，圈圈不必等到回复结束才变化。上下文窗口由 LLM 后端返回；后端没有返回时圈圈显示 `?`，不做百分比的假设。数值是按字符近似估算的 token 数。

## 日历与定时任务

### 日历

- 这是这个 agent 自己的日历，不是朋友专属的日程表：日历归 agent 所有，用来记录 agent 自己的信息、正在做的事和它周遭的信息，只是借用「日历」的概念按日期存储；也可以记录与用户相关的事项
- 事项保存在 SQLite `calendar_events` 表，字段：标题、类型（`type`：`user` 与用户相关的事项 / `friend` agent 自己的事项（沿用旧类型值）/ `memory` 记忆事项，或其他自定义分类文本）、日期（`YYYY-MM-DD`）、可选时间（`HH:MM`）、备注、`remind_minutes`、`reminded_at`、`acknowledged_at`、`deleted_at`；旧数据没有 `type` 时按 `user` 处理，记忆事项不提醒。旧版 `data/calendar/YYYY-MM.json` 与 `data/calendar.json` 首次启动自动迁移并改名为 `*.migrated`
- 单个自然月最多 `2000` 条（只统计未删除）；删除（页面或工具）只写 `deleted_at`（逻辑删除），不再显示或提醒；只有日程页的「回收站」可以看到已删除事项并手动「彻底删除」（`POST /api/calendar/events/purge`），彻底删除后无法恢复
- 日历页按月展示并说明这是 agent 自己的日历，默认选中今天；**点击任意日期一次**即可：当天有事项时弹出当天事项列表（标题右侧显示条数和「添加事项」按钮），没有事项时直接新建；点事项编辑，支持修改和逻辑删除；表单可选事项类型（用户 / Agent 自己 / 记忆），也可以在「其他分类」输入框里填写自定义分类，填写后会取代上面的选择；日历与本月列表用颜色和标签区分用户 / Agent 自己 / 记忆 / 自定义分类，过滤和标签显示 agent 名称与用户名称（来自 `config/friend.json` 的 `name` / `user_name`），并可按类型筛选（自定义分类会自动加入筛选选项）；记忆事项和普通事项一样显示在日历与本月列表里，点击后可在日历中逻辑删除，在回收站彻底删除
- 分叉和定时任务可以用工具操作日历：`add_calendar_event`、`list_calendar_events`、`delete_calendar_event`（逻辑删除）。**不再提供 `update_calendar_event`**：工具只有新增 / 查询 / 删除，没有修改
- 工具保存事项时会明确提示：`title` 是必填的事项标题，`notes` 是可选备注，可写详细背景、经过、地点、准备事项等补充信息
- 关联接口：`GET /api/calendar/events`（`events` 含记忆事项，另返回当月的 `memories` 视图与回收站用的 `deleted_events` / `deleted_count`）、`POST /api/calendar/events`、`POST /api/calendar/events/update`（页面编辑）、`POST /api/calendar/events/delete`（逻辑删除）、`POST /api/calendar/events/purge`（页面回收站彻底删除）、`POST /api/calendar/memories/delete`（删除记忆的别名）、`POST /api/calendar/reminder/ack`

### 定时任务

- 任务保存在 SQLite `scheduled_tasks` 表，支持 `daily` / `weekly` / `once` / `interval` 四种重复方式；旧 `data/tasks.json` 首次启动自动迁移并改名为 `tasks.json.migrated`
- 每个任务保存 `next_run_at`，Web 服务启动后由后台调度器每 15 秒检查一次，到期任务在独立上下文里执行
- 执行结果保存在 `last_result` / `last_error` 和最近 20 条 `runs` 里；`notify_chat=true` 时推送到主线
- 创建任务可以通过分叉调用 `add_scheduled_task`、`list_scheduled_tasks`、`delete_scheduled_task`；**没有修改工具**（工具只有新增 / 查询 / 删除），需要调整时删除后重新新增；页面仍可编辑 / 启停任务
- 删除只写 `deleted_at`（逻辑删除），不再执行、不再出现在任务列表；日程页「回收站」读取 `deleted_tasks`，用户可 `POST /api/tasks/purge` 彻底删除
- 关联接口：`GET /api/tasks`（含 `deleted_tasks`）、`GET /api/tasks/detail`、`POST /api/tasks`、`POST /api/tasks/update`（页面编辑）、`POST /api/tasks/delete`（逻辑删除）、`POST /api/tasks/purge`（彻底删除）、`POST /api/tasks/run`

## 等待工具

分叉和定时任务可以调用 `wait` 工具等待一段时间：

- 参数 `milliseconds` 是毫秒数，单次最多 `120000` 毫秒（2 分钟）
- 等待期间会占用当前对话锁，因此同一时间的新对话和其他定时任务会排队

## 运行边界

- **轮数上限**：主线工具调用不设固定轮数，模型不再调用工具时结束；单个支线最多 6 轮 LLM 调用（`MAX_BRANCH_ROUNDS`），避免后台任务无限运行。
- **串行对话**：服务用一把全局锁串行处理对话请求，定时任务执行也使用同一把锁；后台分叉本身不占锁，只有写回主线结果时才排队。
- **自动轮次**：后台事件触发的轮次会等当前轮次结束后再开始，最多等 5 分钟；等待期间新消息优先。
- **原子写入**：配置 JSON（`friend.json`、`memory.json`、`llm.json`、`rag.json`）、知识文档/目录/索引、提炼记录、看板 txt / 元信息 / 备份、工作空间文件、分叉记录都先写 `.tmp` 再替换；对话记录、日历、定时任务使用 SQLite 事务（`data/friend.db`）；`memory.md` 已停用。
- **日志**：默认 `INFO`，记录模型请求前后、工具调用前后、支线、提炼、后台推送等关键节点；`AIFRIEND_LOG_LEVEL=DEBUG` 可查看请求体摘要，长文本会截断，不打印 API Key。

## 已知限制

- 分叉没有独立的超时/取消按钮；服务重启时进行中的分叉会丢结果。
- 分叉只回传最终文本，工具调用明细、证据和中间产物不会进入主线。
- 设置页没有鉴权，默认只监听 `127.0.0.1`；支线拥有除 `delegate_task` / `ask_user` / `distill` / `read_distill` 外的全部工具，知识库或外部内容里的提示注入可能诱导 `save_memory` 等操作。
- 知识库同样没有分用户权限：主线和分叉都可以调用知识库工具新增、修改或逻辑删除内容，`/knowledge` 页面也没有鉴权。删除始终只写逻辑标记且可通过回收站恢复，但不要让不可信内容诱导伙伴覆盖或删除重要知识文档。
- 支线可以调用 `save_memory` 往这个 agent 自己的日历里追加记忆，也可以调用 `delete_memory` 逻辑删除记忆（用户在回收站彻底删除），所以「不污染主线历史」只对会话记录成立；普通日历工具仍不能修改或删除记忆事项。
- `ask_user` 只在主线可用；支线里需要用户回答时，只能把问题写进结果，由主线转达。
- `distill` 的 `instruction` 由调用方生成，参数不合法或选区为空时不保存记录、不压缩主会话、不改层级；它只能提炼当前会话顶层的前缀消息。压缩后提炼结果不会自动注入消息，需要主线按流程调用 `read_distill` 读取。
- 进行中的轮次和 SSE 事件只保存在内存里，服务重启后会丢失，无法续接。
- 定时任务和日历提醒只在 Web 服务运行期间检查；停机期间错过的提醒不会补推（超出 1 小时的直接跳过）。
- 聊天页的实时推送依赖浏览器的 EventSource；页面关掉时事件不会补发，下次打开会从 SQLite 的会话记录看到结果。
- 示例里的「查天气」需要模型自己找到数据来源（例如通过网络命令或知识库）；项目没有内置天气 API。
