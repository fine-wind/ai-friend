# 系统配置

打开 <http://127.0.0.1:5000/settings>（任意页面顶部主导航的「设置」也可进入）。页面包含七张可折叠卡片，默认收起为紧凑的单行（图标、标题、摘要、箭头都在同一行，整行都可点击）并排成两列；点击展开（每次只展开一张，展开后占据整行），再次点击收起；卡片标题会显示当前配置摘要。刷新页面后（包括带 `#ragBody` 等锚点刷新）全部恢复收起，从聊天页携带锚点新进入时仍会自动展开对应卡片。

- **朋友设定**：朋友名称、你的名称（用户名称）、系统提示词，保存到 `config/friend.json`，立即生效
- **系统设定**：发送消息快捷键、内部开关「是否动态更新会话标题」，保存到 `config/system.json`，立即生效
- **记忆**：小黑板内容最大长度，保存到 `config/memory.json`，立即生效
- **LLM 后端**：选择后端、填写地址和密钥、获取模型列表，可设置是否允许思考、思考等级（`reasoning_effort`）及响应等待时间，保存到 `config/llm.json`，立即生效
- **Embedding / RAG**：单独填写 Embedding 接口地址、密钥、模型并启停 RAG，写入 `config/rag.json`；与 LLM 后端的地址和密钥完全独立，知识文档的日常维护在 `/knowledge` 页面完成
- **MCP 工具**：添加 / 编辑 / 启停 / 重连 / 删除外部 MCP 服务器，保存到 `config/mcp.json`，连接成功后工具立即注册给模型
- **已删除会话**：查看已逻辑删除的历史会话（含旧主会话），可展开原文并手动「彻底删除」；数据在 SQLite 的 `sessions` / `messages` 表

> 设置页没有登录鉴权，默认只监听 `127.0.0.1`，不要直接暴露到公网。

## 发送快捷键

在「系统设定」里选择聊天页的发送方式：

- `Ctrl+Enter 发送，Enter 换行`：默认
- `Enter 发送，Shift+Enter 换行`

保存后刷新聊天页生效。配置保存在 `config/system.json` 的 `send_key` 字段；旧版本保存在 `config/friend.json` 的 `send_key` 会在首次启动时沿用，朋友设定接口仍保留该字段以兼容旧调用方。

## 动态更新会话标题

「系统设定」里的内部开关「是否动态更新会话标题」默认开启：

- 开启时，当前会话的 `session.title` 根据会话内容（第一条真正的用户消息）自动生成并用于浏览器标签标题；修改或删除消息后标题也会跟着更新
- 关闭时，`session` 不返回 `title`，浏览器标签标题只显示朋友名称
- 历史会话归档的标题仍按归档内容生成，不受这个开关影响
- 开关保存在 `config/system.json` 的 `dynamic_session_title` 字段，刷新聊天页生效

## 模型响应等待时间

「LLM 后端」里的「响应等待时间（秒）」决定模型连续多久没有返回新内容时判定为超时：

- 默认 `300` 秒，范围 `1-3600` 秒；保存在 `config/llm.json` 的 `generate_timeout` 字段，点「保存并应用」后对后续请求立即生效
- 时间按流式请求中两次收到数据的最大间隔计算，不是整轮回复的总时长；工具循环中的每轮模型请求分别计时
- 本地模型首次加载、长上下文预填充或长思考较慢时，可把它调大；如果模型持续返回内容，即使整轮超过这个时间也不会因此超时
- 没有使用设置页保存的配置时，仍可用环境变量 `AIFRIEND_GENERATE_TIMEOUT`；设置页保存的值优先

## 用户名称

在「朋友设定」里填写「你的名称」，用于日程里区分并显示用户的事项（右上角过滤和事项标签会显示这个名称）。不填时显示「用户」。配置保存在 `config/friend.json` 的 `user_name` 字段。

## 记忆

| 设置 | 默认值 | 说明 |
| ---- | ------ | ---- |
| 小黑板内容最大长度（字） | `4000` | 范围 `100-20000`；模型写入和页面编辑都受此限制，不能小于当前内容长度 |

- 上下文窗口由后端 LLM 返回；后端没有返回时，百分比预算暂不可用，也不会用本地默认窗口代替。
- 主线和分叉都不会自动注入记忆，需要时由模型调用 `search_memory` 检索。消息列表只有一条 system（规则）；工具定义通过请求体的 `tools` 参数发送，不再写进 system。

配置用 JSON；对话记录、日历和定时任务用 SQLite `data/friend.db`；小黑板正文及其备份用纯文本；格式见
[配置与记忆](FRIEND-CONFIG.md)。

### 已删除会话

- 聊天页不再有会话列表和删除入口；`POST /api/sessions/delete`、`/api/history/sessions/delete` 等接口已移除
- 「已删除会话」卡片通过 `GET /api/sessions/deleted` 列出全部已逻辑删除会话（每条带 `level`）；「查看消息」调用 `GET /api/history/sessions/<id>?include_deleted=1&include_hidden=1`
- 「彻底删除」调用 `POST /api/sessions/purge`，从 SQLite 真正删除会话和消息，无法恢复；只能删除已逻辑删除的会话

## 知识库

知识库的向量服务在「Embedding / RAG」卡片里单独配置，不复用 LLM 后端的地址或密钥。Embedding 接口使用 OpenAI 兼容的 `/v1/embeddings`，没有配置 LLM 时也可以先保存配置和维护文档。配置保存在 `config/rag.json`，接口只返回是否已设置密钥，不返回值。

打开 <http://127.0.0.1:5000/knowledge>（任意页面顶部主导航的「知识库」也可进入）可以：

- 按标题或正文关键词筛选并阅读文档全文，查看标题、源文件、字数、切片数与更新时间
- 新增文档、修改标题或完整正文，并自动更新向量索引
- 逻辑删除文档：只写入 `deleted_at` 标记，原文件保留、不参与列表和检索，可在「回收站」查看并恢复

存储格式：正文仍是 `data/knowledge/` 下的 Markdown/文本文件；稳定文档 ID、标题、创建/更新时间和逻辑删除标记保存在同级的 `data/knowledge_catalog.json`；向量索引保存在 `data/rag_index.json`。检索和索引重建都会排除逻辑删除的文档，旧索引中残留的已删除片段也会在检索时被过滤。

伙伴可以使用知识库工具（主线和分叉都可用）：

| 工具 | 作用 |
| ---- | ---- |
| `search_knowledge_base` | 在已启用向量检索的知识库中做语义检索，返回文档 `id`、标题、来源、命中的片段和相似度；向量检索未启用时提示改用列表工具 |
| `list_knowledge_documents` | 列出未删除的文档摘要，支持关键词、`limit`、`offset` |
| `read_knowledge_document` | 按 `id` 读取正文，支持 `offset` / `limit` 分页，默认最多 20000 字 |
| `add_knowledge_document` | 新建文档，返回新文档的 `id`；同名标题会生成新文件而不是覆盖 |
| `update_knowledge_document` | 按 `id` 修改标题和/或完整正文；`content` 会替换全文，修改前应先读取 |
| `delete_knowledge_document` | 按 `id` 做逻辑删除，只写 `deleted_at`；原文件保留，可由用户在知识库回收站恢复 |

修改和删除工具只接受文档 `id`，不接受任意文件路径；恢复操作只在知识库页面的回收站提供，伙伴不能自行恢复。被逻辑删除的文档对列表、读取、修改和检索都不可见。

## MCP 工具

「MCP 工具」卡片用来连接外部 [Model Context Protocol](https://modelcontextprotocol.io/) 服务器，把它们的工具交给模型调用。目前接入的是 MCP 的 **tools** 能力（`tools/list`、`tools/call`），不包含 resources、prompts、sampling 等其他能力。

- **stdio（本地命令行）**：填写启动命令、命令参数（每行一个）、可选工作目录和环境变量。AI 朋友会启动子进程，通过标准输入 / 输出交换换行分隔的 JSON-RPC 消息；服务器日志从标准错误读取。命令在 AI 朋友所在环境中执行，Docker 部署时还需要在容器内安装并可用（`python:3.13-slim` 默认没有 Node.js / `npx`）。
- **Streamable HTTP（远程服务）**：填写完整 URL（例如 `http://127.0.0.1:3001/mcp`）和可选请求头（每行 `Name: value`）。客户端处理 `Mcp-Session-Id`、`MCP-Protocol-Version` 与 SSE 响应；不支持旧版 HTTP+SSE 传输（`transport=sse` 会被拒绝）。
- **调用工具**：保存并连接后，服务器提供的每个工具会以 `mcp__<服务器 id>__<工具名>` 注册给模型（只保留字母、数字、`_`、`-`，总长不超过 64，重名自动加后缀），描述前带 `[MCP:服务器名]`，参数 schema 原样透传。主线和分叉都可以调用。
- **状态**：卡片列表显示每个服务器的状态（等待连接 / 连接中 / 已连接 / 连接失败 / 已停用）、工具数量和原始工具名；支持「重连」「停用 / 启用」「删除」。修改配置会让旧连接失效并立即重连；编辑已有服务器时，留空的环境变量 / 请求头保持原值，勾选「清除已保存的…」可清空。
- 工具列表在连接时通过分页 `tools/list` 获取；客户端不订阅 `tools/list_changed` 通知，服务器增删工具或改了参数后，在设置页点「重连」刷新即可。
- **密钥**：环境变量和请求头的值只保存在本机 `config/mcp.json`（POSIX 下权限 600），设置页接口只返回键名和是否已设置，不返回值。
- **超时与错误**：每个服务器可设置 1-600 秒请求超时（默认 60 秒）；连接失败会显示错误并保留配置。工具调用时如果发生进程退出、超时或 HTTP 错误，会把服务器标为异常并从下一轮工具定义中移除，可在设置页点「重连」。工具自身返回 `isError=true` 不会断开连接，只是这一次调用返回失败。
- 工具结果里的文本块会拼成 `content`，图片 / 音频 / 二进制资源以文字占位符说明（不会内嵌给模型）；`structuredContent` 在不超过 30000 字时一并返回。
- 配置文件也可以手动编辑，格式见 [配置与记忆](FRIEND-CONFIG.md#configmcpjson)；手动改完后重启服务生效，或者在设置页重新保存对应服务器。

## 内置工具

主线可以使用全部工具；分叉可以使用除主线专属工具（`delegate_task`、`ask_user`、`distill`、`read_distill`）之外的全部工具。工具在 `tools.py` 中按类型分组（时间、记忆、小黑板、知识库、工作空间、日历、定时任务、历史会话、对话提炼、主线控制）：

| 工具                    | 作用                                      |
| ----------------------- | ----------------------------------------- |
| `get_current_time`      | 当前日期、时间、时区                      |
| `search_memory`         | 搜索这个 agent 自己日历里的记忆事项和**全部未删除会话**的对话记录（SQLite）；多个关键词用空格或逗号分隔，需同时命中（不区分大小写）；返回 `truncated` / `has_more` 标记，对话结果带 `session_id` / `session_title` / `archived` |
| `save_memory`           | 保存用户的重要事实或偏好（统一按日期记入这个 agent 自己的日历；只追加，删除用 `delete_memory`） |
| `delete_memory`         | 按记忆 ID 对日历中的一条记忆做逻辑删除（写 `deleted_at`），用户可在日程页回收站查看并彻底删除；新记忆用 `save_memory` 保存 |
| `read_blackboard`       | 读取 planner 页面上的共享小黑板（纯文本存储） |
| `write_blackboard`      | 写入共享小黑板（默认追加，可覆盖或清空；每次编辑前自动备份旧正文） |
| `search_knowledge_base` | RAG 知识库语义检索；需要已配置独立的 Embedding 服务 |
| `list_knowledge_documents` | 列出未删除的知识文档摘要（可按关键词过滤） |
| `read_knowledge_document` | 按 id 读取知识文档正文，支持分页 |
| `add_knowledge_document` | 在知识库中新建文档 |
| `update_knowledge_document` | 按 id 修改标题和/或完整正文并重建索引 |
| `delete_knowledge_document` | 按 id 逻辑删除文档（保留原文件，可在页面回收站恢复） |
| `list_files`            | 查看工作空间中的文件和目录                |
| `read_file`             | 读取工作空间中的文本文件；按整行返回，`start_line` / `start_char` 可续读，超长时给 `next_start_line` 与 `hint` |
| `write_file`            | 写入工作空间文件（默认不覆盖）            |
| `edit_file`             | 替换工作空间文件中的文本                  |
| `run_command`           | 在工作空间中执行命令                      |
| `delegate_task`         | **仅主线可用**，把任务异步交给支线执行    |
| `ask_user`              | **仅主线可用**，向用户提问并给出 2-6 个选项 |
| `distill`（提炼）       | **仅主线可用**，把提炼结果与原消息按时间存盘、把被压缩前缀归档为历史层级 2、旧历史层级 +1，并在主会话写入带来源记录的压缩摘要（页面可展开查看原对话），主会话仍为层级 1（不新建会话） |
| `read_distill`（读取提炼内容） | **仅主线可用**，读最近一次 / 某次提炼结果，或 `raw=true` 读原聊天记录 |
| `list_history_sessions` | 列出全部未删除会话摘要（含 `archived` / `level`，结果带 `current_level` / `level_summary` 层级统计）；可传 `query` 按关键词搜索并返回 `match_count` / `snippet`，可传 `level` 过滤（1=主会话，2=最近历史，越大越旧；主线和分叉都可用） |
| `read_history_session` | 按 `id` 读取任意未删除会话的简洁转录，`limit` / `offset` 分页（主线和分叉都可用，只读；已删除会话不可见） |
| `search_conversation_history` | 按关键词在 SQLite 消息表里搜索全部未删除会话，返回命中的消息片段（`session_id` / `level` / `role` / `timestamp` / `content`），支持 `limit` / `offset` 分页与 `level` 过滤 |
| `add_calendar_event` / `list_calendar_events` / `delete_calendar_event` | 日历事项只有新增 / 查询 / 删除（逻辑删除），**没有修改工具**；删除后可在日程页回收站查看，并由用户手动彻底删除 |
| `add_scheduled_task` / `list_scheduled_tasks` / `delete_scheduled_task` | 定时任务只有新增 / 查询 / 删除（逻辑删除），**没有修改工具**；删除后不再执行，可在日程页回收站查看并彻底删除 |

主线可以直接调用上述内置工具，不必都通过分叉；只有需要异步执行、长时间运行或把完整任务交给分支时才使用 `delegate_task`。`distill` 的调用方（主线模型）自己生成总结正文，通过 `instruction` 传入，并用 `content_count` 说明这次提炼覆盖了多少条原消息；工具用 `keep_latest` 指定主线历史最后面保留多少条消息（默认 4），把前面的连续消息作为原内容，和提炼结果一起保存到 `data/distill/<时间>.json`，然后从同一条主会话中移除已提炼的前缀、把前缀归档到历史层级 2 并把旧历史层级 +1（主会话仍为层级 1），同时在主会话里用一条 `kind=distill_summary` 的压缩摘要消息代替前缀，摘要的来源元数据记录它由哪些原消息压缩而成，聊天页可以展开查看原对话（多次压缩可嵌套展开）。随后主线必须调用 `read_distill` 读取最近一次提炼结果；要读某次传 `time`，要读原聊天记录再传 `raw=true`。消息 ID 只在程序内部使用，不会出现在消息正文或工具参数里。

在聊天输入框发送 `/new` 会主动开启新会话：当前主会话归档为历史层级 2，所有旧历史层级 +1，主会话重置为空白且层级为 1（当前没有配置 LLM 时也能执行）。

长期记忆直接保存为这个 agent 自己的日历（SQLite `calendar_events` 表）里的 `type=memory` 事项：`save_memory` 默认用当天日期，可传 `date`（`YYYY-MM-DD`）指定记录日期；`search_memory` 返回记忆时会带上 `id` 和日期。返回的 `content` 超过 1000 字会截断并在末尾加 `…（已截断）`，同时该条结果的 `truncated=true`；结果受 `limit` 限制时顶层 `has_more=true` 表示还有更多匹配。删除记忆时模型先用 `search_memory` 确认 ID，再调用 `delete_memory` 做逻辑删除；用户也可以在日程页的回收站里手动彻底删除。日历不是朋友专属的日程表，而是这个 agent 自己的日历。

分叉是异步的：主线调用 `delegate_task` 后立刻告诉用户「已经在处理了」，分支完成后输出作为
`delegate_task` 的工具结果回到主线，并自动续接一轮回复；同一件事不要重复调用。

## 日历提醒

在顶部主导航的「日程」里给事项设置「提前提醒（分钟）」：

- `0` 表示不提醒；默认 `15`，提前量不设上限（可以提前几个月）
- 到点后事项会推送到主线：聊天里出现一条 `[日历提醒]` 后台提醒，并自动触发一轮回复
- 提醒消息旁边有「✓ 我看到了」按钮；确认后事项标记为已看到，之后不再提醒
- 推送过但没确认的事项也不会重复推送；修改事项的日期或时间会重新计时
- 没有填开始时间的事项按当天 `09:00` 计算；事项开始 1 小时后不再补推

## 工作空间

支线可以在一个固定根目录内查看、读取、写入、编辑文件，并执行命令：

- 容器内默认根目录：`/work`
- 本地直接运行（Windows）默认：项目下的 `work/`
- 可用环境变量 `AIFRIEND_WORKSPACE` 覆盖
- Docker 会把宿主机 `./work`（或 `friends/<name>/work`）挂载到容器 `/work`

路径工具会拒绝越出工作空间的路径。`run_command` 的工作目录限制在工作空间内，
但命令本身仍能访问容器文件系统；只应在可信环境中使用。

## 日志

运行日志输出到标准输出，Docker 用 `docker compose logs -f ai-friend` 查看：

- 默认级别 `INFO`：记录模型请求前后、工具调用前后、支线、提炼、后台推送、工作空间写入/命令等关键节点
- `DEBUG`：额外记录请求体摘要、工具参数和结果预览、消息预览
- 用环境变量 `AIFRIEND_LOG_LEVEL=DEBUG` 打开调试日志；Docker 可在 `.env` 中设置
- 日志会对长文本做截断，不打印 API Key
