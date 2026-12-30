# AI 朋友（ai-friend）

一个自托管 AI 朋友：只有一条对话主线，主线可以直接使用全部内置工具；需要异步执行或把完整任务交给分支时，再由主线**异步**分叉，主线先说「已经在处理了」，分叉完成后输出作为 `delegate_task` 的工具结果回到主线并自动续接一轮回复。**聊天永远使用唯一的主会话 `main`**：聊天页没有新建会话按钮与左侧会话列表，第一次打开时若数据库里还没有主会话才创建，之后每次打开都接着同一条主会话聊。会话带有**层级 `level`**：主会话恒为 1，历史会话为 2、3、4……（越旧越大）。在输入框发送 `/new` 会主动开启新会话：当前主会话归档为历史层级 2，所有旧历史层级 +1，并重新开始一条空白主会话。主线自己生成总结后，用 `distill`（提炼）把提炼结果与原消息按时间保存到 `data/distill/`、把被压缩的前缀归档为历史层级 2 并把旧历史 +1、主会话中原来的前缀被一条带来源记录的压缩摘要消息（`kind=distill_summary`）替换，后面保留最后 `keep_latest` 条消息（仍是一条 `main`，不新建会话）；页面可以把摘要逐层展开查看被压缩的原对话；之后用 `read_distill` 读取最近一次或指定时间的提炼结果（`raw=true` 读原聊天记录）。**全部对话记录、日历和定时任务都保存在 SQLite `data/friend.db`**（旧版 JSON 首次启动自动迁移）：旧版本遗留的并行会话会自动转为只读历史会话。模型可用 `list_history_sessions`（支持关键词搜索、按 `level` 过滤并返回 `level_summary` 层级统计）/ `read_history_session` / `search_conversation_history`（支持 `level` 过滤）检索 SQLite 里的对话记录（结果带会话层级）；`search_memory` 也会搜索全部会话并支持 `level` 过滤。日历与定时任务页面都有**回收站**：删除是逻辑删除，页面上可看到已删除的事项 / 任务并手动彻底删除；模型工具只有新增 / 查询 / 删除（逻辑删除），不再提供修改工具（页面仍可编辑）。聊天页右下角固定显示「日程」「知识库」「设置」入口（启用登录时还会显示「退出登录」）。发给模型的消息按「系统提示词 + 本次会话」拼装：system 只放规则，长期记忆不自动注入，需要时由模型调用 `search_memory` 检索；工具定义通过请求体的 `tools` 参数单独发送。长期记忆以 `type=memory` 的事项存在这个 agent 自己的日历里（日历用来记录 agent 自己的信息和周遭的信息，只是以日历概念存储），模型可用 `delete_memory` 逻辑删除记错或过期的记忆。向量知识库使用单独的 Embedding 接口地址、密钥和模型（`config/rag.json`，不复用 LLM 后端），`/knowledge` 页面可以查看、新增、编辑文档并从回收站恢复；伙伴可以用 `search_knowledge_base`、`list_knowledge_documents`、`read_knowledge_document`、`add_knowledge_document`、`update_knowledge_document`、`delete_knowledge_document` 查询、修改或逻辑删除知识内容。支持 SSE 流式对话、实时上下文占用、待发送插话/停止/无回应重试、图片/音频/视频与文件附件、工具调用、MCP（Model Context Protocol）外部工具扩展、后台事件实时推送、工作空间文件/命令、planner 共享看板（纯文本存储，每次编辑前自动备份）、独立 Embedding/RAG 与日历提醒，以及可选的单用户登录。

一个容器只运行一个朋友；配置、SQLite 数据库（对话记录 / 日历 / 定时任务）、提炼记录、知识库和附件保存在挂载的 `config/`、`data/` 目录里（日历归这个 agent 所有，记忆直接存在它自己的日历里；看板正文和备份都是纯文本）。

## [系统设计](DESIGN.md)

## [配置与记忆](FRIEND-CONFIG.md)

## [启动](RUN.md)

## [系统设置](SETTINGS.md)

## [项目代码信息](CODE.md)

## 许可

MIT
