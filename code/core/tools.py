"""
内置工具注册表

所有工具按类型分组，每个分组由一个方法返回 ``ToolGroup``（工具定义 + 处理函数）：

    - 时间工具（time）        get_current_time / wait
    - 记忆工具（memory）      search_memory / save_memory / delete_memory
    - 小黑板（blackboard）     read_blackboard / write_blackboard
    - 知识库工具（knowledge） search_knowledge_base
    - 工作空间（workspace）   list_files / read_file / write_file / edit_file / run_command
    - 日历工具（calendar）    add / list / update / delete_calendar_event
    - 定时任务（tasks）       add / list / update / delete_scheduled_task
    - 历史会话（history）     list_history_sessions / read_history_session（只读归档）
    - 对话工具（conversation）distill（提炼）/ read_distill（读取提炼内容）仅主线可用
    - 主线控制（mainline）    delegate_task / ask_user（仅主线可用）
    - MCP 扩展（mcp）         外部 MCP 服务器提供的工具（动态注册）

这些工具供 LLM 通过 function calling 调用。主线可以使用全部工具；分叉可以使用除
主线专属工具（delegate_task / ask_user / distill / read_distill）之外的全部工具。
"""

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .distill_store import DistillStore
from .archive_store import (
    TRANSCRIPT_DEFAULT_LIMIT,
    TRANSCRIPT_MAX_LIMIT,
    ArchiveStore,
)
from .attachments import (
    MAX_ATTACHMENT_BYTES,
    attachment_kind,
    guess_attachment_mime,
)
from .logging_utils import elapsed_ms, get_logger, preview
from .memory import MemoryManager

logger = get_logger("tools")

MAX_WAIT_MS = 120000

DELEGATE_TOOL_NAME = "delegate_task"
ASK_TOOL_NAME = "ask_user"
DISTILL_TOOL_NAME = "distill"
READ_DISTILL_TOOL_NAME = "read_distill"
VIEW_IMAGE_TOOL_NAME = "view_image"

DISTILL_DEFAULT_KEEP_LATEST = 4
SEARCH_RESULT_CONTENT_LIMIT = 1000
SEARCH_TRUNCATED_SUFFIX = "…（已截断）"
_SEARCH_SPLIT_RE = re.compile(r"[\s,，、;；]+")


@dataclass
class ToolGroup:
    """一组同类型工具：定义与处理函数放在一起。"""

    name: str
    definitions: List[Dict[str, Any]] = field(default_factory=list)
    handlers: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = field(
        default_factory=dict
    )
    mainline_only: bool = False


def _tool(
    name: str,
    description: str,
    properties: Optional[Dict[str, Any]] = None,
    required: Optional[List[str]] = None,
) -> Dict[str, Any]:
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
    }
    if required:
        parameters["required"] = list(required)
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }


def parse_ask(arguments: Dict[str, Any]) -> Optional[Tuple[str, List[str]]]:
    """校验 ask_user 参数：返回 (question, options) 或 None。"""
    question = str(arguments.get("question") or "").strip()[:500]
    raw_options = arguments.get("options")
    options: List[str] = []
    if isinstance(raw_options, list):
        for item in raw_options:
            text = str(item or "").strip()[:100]
            if text and text not in options:
                options.append(text)
    if not question or len(options) < 2:
        return None
    return question, options[:6]


def split_search_terms(query: str) -> List[str]:
    """把搜索词按空格/逗号/顿号/分号拆成多个关键词并去重。"""
    terms: List[str] = []
    for raw in _SEARCH_SPLIT_RE.split(str(query or "").lower()):
        term = raw.strip()
        if term and term not in terms:
            terms.append(term)
    return terms


def truncate_search_content(content: str) -> Tuple[str, bool]:
    """截断过长的搜索结果，返回（内容, 是否截断）。"""
    text = str(content or "")
    if len(text) <= SEARCH_RESULT_CONTENT_LIMIT:
        return text, False
    return text[:SEARCH_RESULT_CONTENT_LIMIT] + SEARCH_TRUNCATED_SUFFIX, True


class ToolRegistry:
    """把本地能力暴露成 LLM 可调用的工具"""

    def __init__(
        self,
        memory: MemoryManager,
        rag: Optional[Any] = None,
        workspace: Optional[Any] = None,
        calendar: Optional[Any] = None,
        tasks: Optional[Any] = None,
        blackboard: Optional[Any] = None,
        llm_provider: Optional[Callable[[], Optional[Any]]] = None,
        distill_store: Optional[Any] = None,
        archive_store: Optional[Any] = None,
        attachments: Optional[Any] = None,
        mcp: Optional[Any] = None,
    ) -> None:
        self.memory = memory
        self.rag = rag
        self.workspace = workspace
        self.calendar = calendar
        self.tasks = tasks
        self.blackboard = blackboard
        # 返回当前 LLM 适配器的回调，供需要调用模型的工具使用。
        self.llm_provider = llm_provider
        self.attachments = attachments
        # MCPManager：提供外部 MCP 服务器动态注册的工具
        self.mcp = mcp
        if distill_store is not None:
            self.distill_store = distill_store
        else:
            memory_path = getattr(memory, "memory_path", None)
            directory = (
                Path(memory_path).resolve().parent / "distill"
                if memory_path is not None
                else None
            )
            self.distill_store = DistillStore(
                str(directory) if directory is not None else None
            )
        if archive_store is not None:
            self.archive_store = archive_store
        else:
            main_path = getattr(memory, "main_path", None)
            directory = (
                Path(main_path).resolve().parent / "archive"
                if main_path is not None
                else None
            )
            self.archive_store = ArchiveStore(
                str(directory) if directory is not None else None
            )

    def set_llm_provider(
        self, llm_provider: Optional[Callable[[], Optional[Any]]]
    ) -> None:
        self.llm_provider = llm_provider

    # ------------------------- 分组 -------------------------
    def groups(self) -> List[ToolGroup]:
        """全部工具分组；每组由独立方法返回。"""
        return [
            self._time_tools(),
            self._memory_tools(),
            self._blackboard_tools(),
            self._knowledge_tools(),
            self._workspace_tools(),
            self._calendar_tools(),
            self._scheduled_task_tools(),
            self._history_tools(),
            self._conversation_tools(),
            self._mainline_control_tools(),
            self._mcp_tools(),
        ]

    def definitions(self, mainline: bool = False) -> List[Dict[str, Any]]:
        """OpenAI 风格的 tools 定义；主线模式会额外包含主线专属工具。"""
        tools: List[Dict[str, Any]] = []
        for group in self.groups():
            if group.mainline_only and not mainline:
                continue
            tools.extend(group.definitions)
        return tools

    def execute(
        self,
        name: str,
        arguments: Dict[str, Any],
        *,
        mainline: bool = True,
    ) -> str:
        """执行工具并返回 JSON 字符串；异常也会转成 JSON 错误"""
        started = time.monotonic()
        logger.info(
            "工具开始 -> %s args=%s",
            name,
            preview(json.dumps(arguments, ensure_ascii=False), 300),
        )
        try:
            if not isinstance(arguments, dict):
                arguments = {}
            target: Optional[ToolGroup] = None
            for group in self.groups():
                if name in group.handlers:
                    target = group
                    break
            if target is None:
                result = {"ok": False, "error": f"未知工具：{name}"}
                logger.warning("工具不存在：%s", name)
            elif target.mainline_only and not mainline:
                result = {
                    "ok": False,
                    "error": f"{name} 只能在主线使用",
                }
            else:
                result = target.handlers[name](arguments)
        except Exception as e:
            logger.exception("工具执行失败：%s", name)
            result = {"ok": False, "error": str(e)}
        text = json.dumps(result, ensure_ascii=False)
        logger.info(
            "工具结束 <- %s ok=%s chars=%d（%dms）",
            name,
            result.get("ok", False) if isinstance(result, dict) else False,
            len(text),
            elapsed_ms(started),
        )
        logger.debug("工具结果预览：%s", preview(text, 500))
        return text

    # ------------------------- 分组：时间 / 记忆 -------------------------
    def _time_tools(self) -> ToolGroup:
        return ToolGroup(
            name="time",
            definitions=[
                _tool(
                    "get_current_time",
                    "获取当前本地日期、时间和时区。当用户询问现在几点、今天日期等时使用。",
                ),
                _tool(
                    "wait",
                    "等待指定毫秒数后再继续，用于需要等待外部任务或控制执行节奏的长时间任务。"
                    "单次最多等待 120000 毫秒（2 分钟）；需要更久时可以分多次调用。",
                    {
                        "milliseconds": {
                            "type": "integer",
                            "description": "要等待的毫秒数，例如 5000 表示等待 5 秒",
                        },
                    },
                    ["milliseconds"],
                ),
            ],
            handlers={
                "get_current_time": self._get_current_time,
                "wait": self._wait,
            },
        )

    def _memory_tools(self) -> ToolGroup:
        return ToolGroup(
            name="memory",
            definitions=[
                _tool(
                    "search_memory",
                    "搜索保存在日历里的记忆事项和过去的对话记录。当需要回忆用户偏好、过去聊过的内容时使用。"
                    "记忆统一以 type=memory 的日历事项存储；返回结果里的 id 可用于 delete_memory。"
                    "多个关键词用空格或逗号分隔，结果必须包含全部关键词（不区分大小写）；"
                    "content 过长被截断时 truncated=true，还有更多匹配未返回时 has_more=true。",
                    {
                        "query": {
                            "type": "string",
                            "description": "搜索关键词或短语",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "最多返回多少条结果，默认 5",
                        },
                    },
                    ["query"],
                ),
                _tool(
                    "save_memory",
                    "保存一条关于用户的重要事实或偏好，供以后对话使用。"
                    "记忆统一使用日历存储（type=memory 的日历事项），不要写到工作空间文件或其他地方。"
                    "默认记在今天的日期；如果这条记忆对应其他日期，可以传 date（YYYY-MM-DD）。"
                    "当你认为需要记录某事或用户明确让你记住某事时使用。"
                    "保存只追加，不会删除已有记忆；同一内容重复保存会跳过。"
                    "要删除记错或过期的记忆，先查找确认 ID，再调用 delete_memory。",
                    {
                        "content": {
                            "type": "string",
                            "description": "要记住的内容，尽量简洁",
                        },
                        "date": {
                            "type": "string",
                            "description": "可选，记录日期 YYYY-MM-DD，默认今天",
                        },
                    },
                    ["content"],
                ),
                _tool(
                    "delete_memory",
                    "删除一条已保存的记忆。记忆统一以 type=memory 的日历事项存储在日历里；"
                    "日历用来记录它自己的信息和周遭的信息。"
                    "需要记住新内容时请用 save_memory 存入日历，不要存到别处。"
                    "删除前先用 search_memory 或 list_calendar_events(type=memory) 确认要删除的记忆 ID；"
                    "本工具会从日历中永久删除该条记忆，无法撤销，不要批量猜测删除。",
                    {
                        "id": {
                            "type": "string",
                            "description": "要删除的记忆 ID（可从 search_memory 返回的 id 获取）",
                        },
                    },
                    ["id"],
                ),
            ],
            handlers={
                "search_memory": self._search_memory,
                "save_memory": self._save_memory,
                "delete_memory": self._delete_memory,
            },
        )

    # ------------------------- 分组：知识库 -------------------------
    def _knowledge_tools(self) -> ToolGroup:
        definitions: List[Dict[str, Any]] = []
        handlers: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {}
        if self.rag is not None:
            definitions.append(
                _tool(
                    "search_knowledge_base",
                    "在本地知识库中进行语义检索。当用户询问知识库、文档或资料中的内容时使用。",
                    {
                        "query": {
                            "type": "string",
                            "description": "检索问题或关键词",
                        },
                        "top_k": {
                            "type": "integer",
                            "description": "返回结果数量，默认 3",
                        },
                    },
                    ["query"],
                )
            )
            handlers["search_knowledge_base"] = self._search_knowledge_base
        return ToolGroup("knowledge", definitions, handlers)

    # ------------------------- 分组：工作空间 -------------------------
    def _workspace_tools(self) -> ToolGroup:
        if self.workspace is None:
            return ToolGroup("workspace")
        return ToolGroup(
            name="workspace",
            definitions=[
                _tool(
                    "list_files",
                    "列出工作空间中的文件和目录。路径相对于工作空间根目录。",
                    {
                        "path": {
                            "type": "string",
                            "description": "目录或文件路径，默认 .",
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": "是否递归列出子目录，默认 false",
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "最多返回多少项，默认 200",
                        },
                    },
                ),
                _tool(
                    "read_file",
                    "读取工作空间中的文本文件。按整行返回内容；文件过长时只返回"
                    "前一段，结果里会给出 next_start_line（以及 next_start_char）"
                    "和 hint，照着它们再调一次本工具即可接着读，不要改用 run_command 去 cat。"
                    "truncated=true 表示后面还有内容。",
                    {
                        "path": {
                            "type": "string",
                            "description": "文件路径，相对于工作空间根目录",
                        },
                        "max_chars": {
                            "type": "integer",
                            "description": "本次最多返回多少个字符，默认 20000，上限 100000",
                        },
                        "start_line": {
                            "type": "integer",
                            "description": "从第几行开始读（从 1 起），默认 1；"
                            "想接着上次往下读时填上一次结果里的 next_start_line",
                        },
                        "start_char": {
                            "type": "integer",
                            "description": "起始行内再跳过多少个字符，默认 0；"
                            "只有单行特别长（比如压缩过的 JSON）才用得上",
                        },
                    },
                    ["path"],
                ),
                _tool(
                    "view_image",
                    "直接查看工作空间里的图片（截图、照片等）。"
                    "调用后图片会直接作为视觉输入给你，能自己看到图片内容；"
                    "需要查看屏幕截图或图片时优先调用它，不要先用 OCR 文本代替。",
                    {
                        "path": {
                            "type": "string",
                            "description": "图片路径，相对于工作空间根目录",
                        },
                    },
                    ["path"],
                ),
                _tool(
                    "write_file",
                    "把内容写入工作空间文件；默认不覆盖已存在的文件。",
                    {
                        "path": {
                            "type": "string",
                            "description": "文件路径，相对于工作空间根目录",
                        },
                        "content": {
                            "type": "string",
                            "description": "要写入的完整内容",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "description": "文件已存在时是否覆盖，默认 false",
                        },
                    },
                    ["path", "content"],
                ),
                _tool(
                    "edit_file",
                    "把工作空间文件中的一段文本替换成新文本。",
                    {
                        "path": {
                            "type": "string",
                            "description": "文件路径，相对于工作空间根目录",
                        },
                        "old_string": {
                            "type": "string",
                            "description": "要替换的原文；必须能唯一匹配，或用 replace_all",
                        },
                        "new_string": {
                            "type": "string",
                            "description": "替换后的文本",
                        },
                        "replace_all": {
                            "type": "boolean",
                            "description": "是否替换所有匹配项，默认 false",
                        },
                    },
                    ["path", "old_string", "new_string"],
                ),
                _tool(
                    "run_command",
                    "在工作空间中执行 shell 命令并返回输出。"
                    "命令仍可访问容器内其他路径，只应在可信环境使用。",
                    {
                        "command": {
                            "type": "string",
                            "description": "要执行的命令",
                        },
                        "cwd": {
                            "type": "string",
                            "description": "工作目录，相对于工作空间根目录，默认 .",
                        },
                        "timeout_seconds": {
                            "type": "integer",
                            "description": "超时秒数，默认 30，最大 120",
                        },
                    },
                    ["command"],
                ),
            ],
            handlers={
                "list_files": self._list_files,
                "read_file": self._read_file,
                "view_image": self._view_image,
                "write_file": self._write_file,
                "edit_file": self._edit_file,
                "run_command": self._run_command,
            },
        )

    # ------------------------- 分组：日历 -------------------------
    def _calendar_tools(self) -> ToolGroup:
        if self.calendar is None:
            return ToolGroup("calendar")
        return ToolGroup(
            name="calendar",
            definitions=[
                _tool(
                    "add_calendar_event",
                    "在日历里记录一个日期事项。"
                    "日历用来记录信息、正在做的事和它周遭的信息，只是以日历的概念按日期存储；"
                    "也可以记录与用户相关的重要日期，例如约会、生日、截止日期等。"
                    "保存时 title（标题）必填，用简短明确的话写事项名称（最多 50 字）；"
                    "notes（备注）可选，用来记录详细背景、经过、地点、准备事项等补充信息（最多 4000 字）。"
                    "remind_minutes 控制提前多少分钟推送到主线，0 表示不提醒。"
                    "type 区分事项类型：user 是与用户相关的事项（默认），friend 是 agent 自己的事项，"
                    "也可以传其他自定义分类（例如 工作、学习）；memory 仅供记忆功能使用。",
                    {
                        "title": {
                            "type": "string",
                            "description": "事项标题（必填，最多 50 字，简短明确）",
                        },
                        "type": {
                            "type": "string",
                            "description": "可选，事项类型：user 是与用户相关的事项，friend 是 agent 自己的事项，也可以传自定义分类；默认 user",
                        },
                        "date": {
                            "type": "string",
                            "description": "日期，格式 YYYY-MM-DD",
                        },
                        "time": {
                            "type": "string",
                            "description": "可选，开始时间 HH:MM；不填表示全天",
                        },
                        "notes": {
                            "type": "string",
                            "description": "可选备注（最多 4000 字）：详细背景、经过、地点、准备事项等补充信息",
                        },
                        "remind_minutes": {
                            "type": "integer",
                            "description": "可选，提前多少分钟提醒，默认 15；0 表示不提醒，不设上限",
                        },
                    },
                    ["title", "date"],
                ),
                _tool(
                    "list_calendar_events",
                    "查看日历里的事项，可按日期范围或关键词筛选。",
                    {
                        "start": {
                            "type": "string",
                            "description": "可选，开始日期 YYYY-MM-DD",
                        },
                        "end": {
                            "type": "string",
                            "description": "可选，结束日期 YYYY-MM-DD",
                        },
                        "query": {
                            "type": "string",
                            "description": "可选，按标题或备注搜索",
                        },
                        "type": {
                            "type": "string",
                            "description": "可选，只看某一分类的事项：user 是与用户相关的，friend 是 agent 自己的，也可以传自定义分类",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "最多返回多少条，默认 20",
                        },
                    },
                ),
                _tool(
                    "update_calendar_event",
                    "修改日历里已有的事项；只传需要修改的字段。"
                    "title 是事项标题，notes 是备注（可记录详细背景、经过、地点、准备事项等）。",
                    {
                        "id": {
                            "type": "string",
                            "description": "事项 ID",
                        },
                        "title": {"type": "string", "description": "新标题（最多 50 字）"},
                        "type": {
                            "type": "string",
                            "description": "新的事项类型：user 是与用户相关的，friend 是 agent 自己的，也可以传自定义分类",
                        },
                        "date": {
                            "type": "string",
                            "description": "新日期 YYYY-MM-DD",
                        },
                        "time": {
                            "type": "string",
                            "description": "新时间 HH:MM；传空字符串表示改为全天",
                        },
                        "notes": {
                            "type": "string",
                            "description": "新备注（最多 4000 字，可记录背景、经过、地点、准备事项等；传空字符串可清空）",
                        },
                        "remind_minutes": {
                            "type": "integer",
                            "description": "新提醒提前量（分钟），0 表示不提醒",
                        },
                    },
                    ["id"],
                ),
                _tool(
                    "delete_calendar_event",
                    "删除日历里的一个非记忆事项；删除记忆请用 delete_memory。",
                    {
                        "id": {
                            "type": "string",
                            "description": "事项 ID",
                        },
                    },
                    ["id"],
                ),
            ],
            handlers={
                "add_calendar_event": self._add_calendar_event,
                "list_calendar_events": self._list_calendar_events,
                "update_calendar_event": self._update_calendar_event,
                "delete_calendar_event": self._delete_calendar_event,
            },
        )

    # ------------------------- 分组：定时任务 -------------------------
    def _scheduled_task_tools(self) -> ToolGroup:
        if self.tasks is None:
            return ToolGroup("tasks")
        return ToolGroup(
            name="tasks",
            definitions=[
                _tool(
                    "add_scheduled_task",
                    "创建一个定时任务，到点后让 AI 在独立上下文里执行任务内容。"
                    "例如每天早上的天气提醒。",
                    {
                        "name": {
                            "type": "string",
                            "description": "任务名称，例如「早上查天气」",
                        },
                        "prompt": {
                            "type": "string",
                            "description": "到点后要执行的任务内容",
                        },
                        "schedule": {
                            "type": "string",
                            "enum": ["daily", "weekly", "once", "interval"],
                            "description": "重复方式：daily 每天、weekly 每周、once 一次性、interval 每隔 N 分钟",
                        },
                        "time": {
                            "type": "string",
                            "description": "daily/weekly/once 的执行时间 HH:MM",
                        },
                        "weekdays": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "weekly 使用，1=周一 … 7=周日，例如 [1,3,5]",
                        },
                        "date": {
                            "type": "string",
                            "description": "once 使用，日期 YYYY-MM-DD",
                        },
                        "interval_minutes": {
                            "type": "integer",
                            "description": "interval 使用，间隔分钟数（1-10080）",
                        },
                        "notify_chat": {
                            "type": "boolean",
                            "description": "执行后是否把结果写入聊天，默认 true",
                        },
                        "enabled": {
                            "type": "boolean",
                            "description": "是否启用，默认 true",
                        },
                    },
                    ["name", "prompt", "schedule"],
                ),
                _tool(
                    "list_scheduled_tasks",
                    "查看已创建的定时任务、下次执行时间和最近一次结果。",
                ),
                _tool(
                    "update_scheduled_task",
                    "修改定时任务；只传需要修改的字段。",
                    {
                        "id": {"type": "string", "description": "任务 ID"},
                        "name": {"type": "string", "description": "新名称"},
                        "prompt": {"type": "string", "description": "新任务内容"},
                        "schedule": {
                            "type": "string",
                            "enum": ["daily", "weekly", "once", "interval"],
                            "description": "新的重复方式",
                        },
                        "time": {
                            "type": "string",
                            "description": "新的执行时间 HH:MM",
                        },
                        "weekdays": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "weekly 的星期列表，1=周一 … 7=周日",
                        },
                        "date": {
                            "type": "string",
                            "description": "once 的新日期 YYYY-MM-DD",
                        },
                        "interval_minutes": {
                            "type": "integer",
                            "description": "interval 的间隔分钟数",
                        },
                        "notify_chat": {
                            "type": "boolean",
                            "description": "执行后是否写入聊天",
                        },
                        "enabled": {
                            "type": "boolean",
                            "description": "是否启用",
                        },
                    },
                    ["id"],
                ),
                _tool(
                    "delete_scheduled_task",
                    "删除一个定时任务。",
                    {
                        "id": {"type": "string", "description": "任务 ID"},
                    },
                    ["id"],
                ),
            ],
            handlers={
                "add_scheduled_task": self._add_scheduled_task,
                "list_scheduled_tasks": self._list_scheduled_tasks,
                "update_scheduled_task": self._update_scheduled_task,
                "delete_scheduled_task": self._delete_scheduled_task,
            },
        )

    # ------------------------- 分组：小黑板 -------------------------
    def _blackboard_tools(self) -> ToolGroup:
        if self.blackboard is None:
            return ToolGroup("blackboard")
        return ToolGroup(
            name="blackboard",
            definitions=[
                _tool(
                    "read_blackboard",
                    "读取小黑板上的当前内容。小黑板是用户和你的共享记事板，"
                    "显示在planner页面上；内容不会自动进入上下文，需要时调用本工具读取。"
                    ,
                ),
                _tool(
                    "write_blackboard",
                    "把信息写到小黑板（planner 页面上的共享记事板），可以随时记录临时信息。"
                    "默认追加一段；mode=replace 覆盖全部内容；mode=clear 清空。"
                    "内容长度上限由设置页的小黑板内容长度设定，read_blackboard 会返回 max_chars。"
                    "需要修改已有内容时，先用 read_blackboard 读取再覆盖写入。",
                    {
                        "content": {
                            "type": "string",
                            "description": "要写入的内容；mode=clear 时可不传",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["append", "replace", "clear"],
                            "description": "写入方式：append 追加（默认）、replace 覆盖、clear 清空",
                        },
                    },
                ),
            ],
            handlers={
                "read_blackboard": self._read_blackboard,
                "write_blackboard": self._write_blackboard,
            },
        )

    # ------------------------- 分组：历史会话（只读归档） -------------------------
    def _history_tools(self) -> ToolGroup:
        return ToolGroup(
            name="history",
            definitions=[
                _tool(
                    "list_history_sessions",
                    "列出已经归档的历史会话，按归档时间从新到旧排列；"
                    "每条包含 id、标题、归档时间和消息数，不包含当前进行中的会话。"
                    "需要查看某次历史会话的内容时，把对应的 id 传给 read_history_session。",
                    {
                        "limit": {
                            "type": "integer",
                            "description": "最多返回多少条，默认 20，最多 100",
                        },
                    },
                ),
                _tool(
                    "read_history_session",
                    "读取一次已归档的历史会话内容（只读）。先用 list_history_sessions 获取 id；"
                    "返回按时间顺序的对话记录（role / content / timestamp，不含思考与工具过程），"
                    "可用 limit 和 offset 分页读取后续消息。"
                    "如果要找的是之前的提炼总结而不是完整对话，请用 read_distill。",
                    {
                        "id": {
                            "type": "string",
                            "description": "历史会话 id（list_history_sessions 返回的 id，如 main-20261223-152644）",
                        },
                        "limit": {
                            "type": "integer",
                            "description": (
                                f"本次返回多少条消息，默认 {TRANSCRIPT_DEFAULT_LIMIT}，"
                                f"最多 {TRANSCRIPT_MAX_LIMIT}"
                            ),
                        },
                        "offset": {
                            "type": "integer",
                            "description": "跳过最前面多少条消息，默认 0；用于分页",
                        },
                    },
                    ["id"],
                ),
            ],
            handlers={
                "list_history_sessions": self._list_history_sessions,
                "read_history_session": self._read_history_session,
            },
        )

    # ------------------------- 分组：对话提炼 -------------------------
    def _conversation_tools(self) -> ToolGroup:
        return ToolGroup(
            name="conversation",
            definitions=[
                _tool(
                    DISTILL_TOOL_NAME,
                    "把调用方已经生成好的提炼结果保存下来并开启新会话。"
                    "用 keep_latest 指定最后面保留多少条消息（默认 4）；"
                    "前面的连续消息作为原内容，和 instruction 的提炼结果一起按时间存盘，"
                    "然后开始新会话。新会话必须立即调用 read_distill 读取最近一次提炼结果，"
                    "再继续回复。",
                    {
                        "keep_latest": {
                            "type": "integer",
                            "description": "可选，主线历史最后面保留多少条消息不提炼，默认 4",
                        },
                        "instruction": {
                            "type": "string",
                            "description": (
                                "必选，由调用方直接生成好的提炼结果（总结正文）。"
                                "这段内容会和被提炼的原消息一起存盘。"
                                "不要寒暄、不要标题、不要额外解释；保留关键事实、结论、决定、"
                                "偏好、情绪和未决问题，简洁客观。"
                            ),
                        },
                        "content_count": {
                            "type": "integer",
                            "description": (
                                "这次提炼覆盖了多少条原消息（合并进 instruction 结果的消息数量），"
                                "用于记录和展示"
                            ),
                        },
                    },
                    ["instruction", "content_count"],
                ),
                _tool(
                    READ_DISTILL_TOOL_NAME,
                    "读取已保存的提炼记录。不传 time 读取最近一次提炼结果；"
                    "传 time（distill 返回的时间，如 20261216-110308）读取那一次；"
                    "传 raw=true 读取那次提炼的原消息（原聊天记录）。",
                    {
                        "time": {
                            "type": "string",
                            "description": "可选，某次提炼的时间；不传表示最近一次",
                        },
                        "raw": {
                            "type": "boolean",
                            "description": "是否读取原消息（原聊天记录），默认 false",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["latest", "specific", "raw"],
                            "description": (
                                "可选，latest 最近一次 / specific 指定某次 / raw 读取原数据；"
                                "通常直接用 time 和 raw 即可"
                            ),
                        },
                    },
                ),
            ],
            handlers={
                DISTILL_TOOL_NAME: self._distill,
                READ_DISTILL_TOOL_NAME: self._read_distill,
            },
            mainline_only=True,
        )

    # ------------------------- 分组：主线控制 -------------------------
    def _mainline_control_tools(self) -> ToolGroup:
        return ToolGroup(
            name="mainline",
            definitions=[
                _tool(
                    DELEGATE_TOOL_NAME,
                    "把需要长时间执行或适合后台处理的任务分叉给执行分支处理。"
                    "查时间、检索记忆或知识库、读写工作空间文件、执行命令、"
                    "记录日历事项、创建或调整定时任务、保存重要信息、整理资料等工作，"
                    "主线也可以直接用工具完成；需要异步执行、长时间运行或把完整任务交给分支时再调用它。"
                    "分叉是异步的：调用后立即返回受理结果，不要等待，也不要为同一件事重复调用；"
                    "先简短告诉用户已经在处理，分叉完成后分支输出会作为 delegate_task 的工具结果回到主线。"
                    "普通闲聊不要调用。",
                    {
                        "task": {
                            "type": "string",
                            "description": "交给分叉执行的完整任务描述，包含完成任务所需的信息",
                        },
                    },
                    ["task"],
                ),
                _tool(
                    ASK_TOOL_NAME,
                    "当需要用户补充关键信息或做选择时，向用户提出一个问题，并给出一些选项。"
                    "用户点选后，问题和答案会进入主线，你可以据此继续回复。",
                    {
                        "question": {
                            "type": "string",
                            "description": "要问用户的问题",
                        },
                        "options": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 2,
                            "maxItems": 6,
                            "description": "供用户点选的选项，至少 2 个",
                        },
                    },
                    ["question", "options"],
                ),
            ],
            mainline_only=True,
        )

    # ------------------------- 分组：MCP 扩展 -------------------------
    def _mcp_tools(self) -> ToolGroup:
        """外部 MCP 服务器提供的工具；主线和分叉都可以调用。"""
        definitions: List[Dict[str, Any]] = []
        handlers: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {}
        if self.mcp is not None:
            bindings = self.mcp.tool_bindings()
            for exposed_name, binding in bindings.items():
                definition = binding.get("definition")
                if isinstance(definition, dict):
                    definitions.append(definition)
                handlers[exposed_name] = self._mcp_handler(exposed_name)
        return ToolGroup(name="mcp", definitions=definitions, handlers=handlers)

    def _mcp_handler(
        self, exposed_name: str
    ) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
        def handler(arguments: Dict[str, Any]) -> Dict[str, Any]:
            if self.mcp is None:
                return {"ok": False, "error": "MCP 未启用"}
            return self.mcp.call_tool(exposed_name, arguments)

        return handler

    # ------------------------- 工具实现：时间 / 记忆 -------------------------
    def _read_blackboard(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.blackboard is None:
            raise RuntimeError("小黑板未启用")
        board = self.blackboard.read()
        result: Dict[str, Any] = {
            "ok": True,
            "content": board.get("content", ""),
            "updated_at": board.get("updated_at", ""),
            "updated_by": board.get("updated_by", ""),
            "max_chars": board.get("max_chars", 0),
        }
        if not result["content"]:
            result["note"] = "小黑板目前是空的。"
        return result

    def _write_blackboard(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.blackboard is None:
            raise RuntimeError("小黑板未启用")
        mode = str(arguments.get("mode") or "append").strip().lower()
        if mode in ("set", "overwrite", "覆盖"):
            mode = "replace"
        if mode in ("add", "追加"):
            mode = "append"
        if mode not in ("append", "replace", "clear"):
            raise ValueError("mode 只能是 append、replace 或 clear")
        if mode == "clear":
            board = self.blackboard.clear(updated_by="model")
        else:
            content = arguments.get("content")
            if mode == "append":
                board = self.blackboard.append(content, updated_by="model")
            else:
                board = self.blackboard.save(content, updated_by="model")
        return {
            "ok": True,
            "mode": mode,
            "content": board.get("content", ""),
            "updated_at": board.get("updated_at", ""),
            "updated_by": board.get("updated_by", ""),
        }

    def _get_current_time(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        now = datetime.now().astimezone()
        return {
            "ok": True,
            "datetime": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M:%S"),
            "weekday": now.strftime("%A"),
            "timezone": now.tzname() or "",
        }

    def _wait(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        raw = arguments.get("milliseconds", arguments.get("ms"))
        if raw is None:
            raise ValueError("milliseconds 不能为空")
        try:
            milliseconds = int(float(str(raw).strip()))
        except (TypeError, ValueError) as e:
            raise ValueError("milliseconds 必须是整数") from e
        if milliseconds < 0:
            raise ValueError("等待时间不能为负数")
        if milliseconds > MAX_WAIT_MS:
            raise ValueError(
                f"单次最多等待 {MAX_WAIT_MS} 毫秒（{MAX_WAIT_MS // 1000} 秒）"
            )
        if milliseconds:
            time.sleep(milliseconds / 1000.0)
        return {
            "ok": True,
            "waited_ms": milliseconds,
            "waited_seconds": round(milliseconds / 1000.0, 3),
        }

    def _search_memory(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        query = str(arguments.get("query") or "").strip()
        terms = split_search_terms(query)
        if not query or not terms:
            raise ValueError("query 不能为空")
        try:
            limit = int(arguments.get("limit", 5))
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(limit, 20))

        results: List[Dict[str, Any]] = []

        def matches(content: Any) -> bool:
            haystack = str(content or "").lower()
            return all(term in haystack for term in terms)

        for record in self.memory.get_memory_records():
            content = str(record.get("content") or "")
            if matches(content):
                snippet, truncated = truncate_search_content(content)
                results.append({
                    "source": "memory",
                    "content": snippet,
                    "date": record.get("date", ""),
                    "id": record.get("id", ""),
                    "truncated": truncated,
                })
                if len(results) > limit:
                    break

        if len(results) <= limit:
            history = self.memory.get_recent_history(limit=500)
            for entry in reversed(history):
                content = str(entry.get("content", ""))
                if matches(content):
                    snippet, truncated = truncate_search_content(content)
                    results.append({
                        "source": f"chat:{entry.get('role', 'unknown')}",
                        "content": snippet,
                        "timestamp": entry.get("timestamp", ""),
                        "truncated": truncated,
                    })
                    if len(results) > limit:
                        break

        has_more = len(results) > limit
        return {
            "ok": True,
            "query": query,
            "terms": terms,
            "results": results[:limit],
            "has_more": has_more,
        }

    def _save_memory(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        content = str(arguments.get("content") or "").strip()
        if not content:
            raise ValueError("content 不能为空")
        if len(content) > 2000:
            content = content[:2000]
        raw_date = arguments.get("date")
        status = self.memory.add_memory(content, date=raw_date)
        records = self.memory.get_memory_records()
        saved_record = next(
            (item for item in records if item.get("content") == content),
            None,
        )
        result: Dict[str, Any] = {
            "ok": True,
            "saved": content,
            "status": status,
            "date": saved_record.get("date") if saved_record else (
                str(raw_date or "") or ""
            ),
        }
        if status == "duplicate":
            result["note"] = "这条记忆已经存在（内容相同），没有重复写入"
        return result

    def _delete_memory(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        memory_id = str(
            arguments.get("id")
            or arguments.get("memory_id")
            or ""
        ).strip()
        if not memory_id:
            raise ValueError("id 不能为空")
        result = self.memory.delete_memory(memory_id)
        result["note"] = "已从日历中永久删除这条记忆。"
        return result

    # ------------------------- 工具实现：知识库 -------------------------
    def _search_knowledge_base(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.rag is None:
            raise RuntimeError("知识库未启用")
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("query 不能为空")
        try:
            top_k = int(arguments.get("top_k", 3))
        except (TypeError, ValueError):
            top_k = 3
        top_k = max(1, min(top_k, 10))

        results = self.rag.search(query, top_k=top_k)
        return {"ok": True, "query": query, "results": results}

    # ------------------------- 工具实现：历史会话 -------------------------
    @staticmethod
    def _int_argument(
        arguments: Dict[str, Any],
        name: str,
        default: int,
        minimum: int = 0,
    ) -> int:
        raw = arguments.get(name, default)
        if raw is None or raw == "":
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError) as e:
            raise ValueError(f"{name} 必须是整数") from e
        if value < minimum:
            raise ValueError(f"{name} 不能小于 {minimum}")
        return value

    def _list_history_sessions(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        limit = max(
            1,
            min(self._int_argument(arguments, "limit", 20, minimum=1), 100),
        )
        sessions = self.archive_store.list_sessions()
        selected = sessions[:limit]
        result: Dict[str, Any] = {
            "ok": True,
            "total": len(sessions),
            "returned": len(selected),
            "sessions": selected,
        }
        if selected:
            result["note"] = (
                "以上是已归档的历史会话摘要。需要阅读某次会话原文时，"
                "把它的 id 传给 read_history_session。"
            )
        else:
            result["note"] = "还没有历史会话记录；开启新会话后，旧会话会自动归档到这里。"
        return result

    def _read_history_session(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        session_id = ""
        for key in ("id", "session", "session_id", "name"):
            value = arguments.get(key)
            if value not in (None, ""):
                session_id = str(value).strip()
                break
        if not session_id:
            raise ValueError(
                "id 不能为空；请先调用 list_history_sessions 查看可用的历史会话 id"
            )
        offset = self._int_argument(arguments, "offset", 0, minimum=0)
        limit = max(
            1,
            min(
                self._int_argument(
                    arguments,
                    "limit",
                    TRANSCRIPT_DEFAULT_LIMIT,
                    minimum=1,
                ),
                TRANSCRIPT_MAX_LIMIT,
            ),
        )
        return self.archive_store.read_transcript(
            session_id,
            offset=offset,
            limit=limit,
        )

    # ------------------------- 工具实现：对话提炼 -------------------------
    def _distill(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.memory is None:
            raise RuntimeError("对话历史不可用")
        raw_latest = arguments.get("keep_latest", DISTILL_DEFAULT_KEEP_LATEST)
        if raw_latest is None:
            raw_latest = DISTILL_DEFAULT_KEEP_LATEST
        try:
            keep_latest = int(raw_latest)
        except (TypeError, ValueError) as e:
            raise ValueError(
                "keep_latest 必须是非负整数"
            ) from e
        instruction = str(arguments.get("instruction") or "").strip()
        if not instruction:
            raise ValueError("instruction（提炼结果）不能为空")

        raw_count = arguments.get("content_count")
        if raw_count is None:
            for alias in ("source_count", "message_count", "count"):
                if arguments.get(alias) is not None:
                    raw_count = arguments.get(alias)
                    break
        content_count: Optional[int] = None
        if raw_count is not None:
            try:
                content_count = int(raw_count)
            except (TypeError, ValueError) as e:
                raise ValueError("content_count 必须是整数") from e
            if content_count < 0:
                raise ValueError("content_count 不能为负数")

        # 保存原消息和提炼结果、保留 keep_latest 条、换新会话，三者放在同一把锁里。
        with self.memory._lock:
            history = list(self.memory.get_recent_history(0))
            target = self.memory.resolve_distill_range(keep_latest)
            source_count = len(target["entries"])
            if content_count is None:
                content_count = source_count
            saved = self.distill_store.save(
                instruction,
                target["entries"],
            )
            tail = history[target["end"] + 1:]
            new_session = self.memory.start_new_session(tail)
        logger.info(
            "提炼完成 -> time=%s new_session=%s sources=%d content=%d chars=%d",
            saved["time"],
            new_session.get("id", "")[:8],
            source_count,
            content_count,
            len(instruction),
        )
        return {
            "ok": True,
            "content": instruction,
            "time": saved["time"],
            "file": saved["file"],
            "source_count": source_count,
            "content_count": content_count,
            "remaining_messages": len(tail),
            "session": new_session,
            "note": (
                "提炼结果和原消息已按时间存盘，并已开启新会话。"
                "请立即调用 read_distill（不传 time）读取最近一次提炼结果，"
                "再继续回复用户。"
            ),
        }

    def _read_distill(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """读取最近一次 / 指定时间的提炼结果，或读取原聊天记录。"""
        when = ""
        for key in ("time", "timestamp", "when", "id", "name", "file"):
            value = arguments.get(key)
            if value not in (None, ""):
                when = str(value).strip()
                break

        mode = str(arguments.get("mode") or "").strip().lower()
        raw = mode in ("raw", "original", "raw_data", "原数据", "原内容") or any(
            self._as_bool(arguments.get(key), False)
            for key in ("raw", "include_raw", "with_raw", "original")
        )
        if mode == "latest":
            when = ""
        if mode == "specific" and not when:
            raise ValueError("mode=specific 时必须提供 time")

        record = self.distill_store.read(when or None)
        original = record.get("原内容", [])
        message_count = len(original) if isinstance(original, list) else 0
        result: Dict[str, Any] = {
            "ok": True,
            "time": record["time"],
            "is_latest": bool(record.get("is_latest")),
            "content": record["提炼"],
            "message_count": message_count,
        }
        if raw:
            result["raw"] = original
            result["message_count"] = message_count
            result["note"] = "以上是这次提炼的原消息（原聊天记录）。"
        else:
            result["note"] = "需要原聊天记录时再调用一次 read_distill，传 raw=true。"
        return result

    # ------------------------- 工具实现：日历 -------------------------
    def _add_calendar_event(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.calendar is None:
            raise RuntimeError("日历未启用")
        event = self.calendar.add_event(
            title=arguments.get("title"),
            date=arguments.get("date"),
            time=arguments.get("time", ""),
            notes=arguments.get("notes", ""),
            remind_minutes=arguments.get("remind_minutes", 15),
            event_type=arguments.get("type"),
        )
        return {"ok": True, "event": event}

    def _list_calendar_events(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.calendar is None:
            raise RuntimeError("日历未启用")
        try:
            limit = int(arguments.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        events = self.calendar.list_events(
            start=arguments.get("start") or None,
            end=arguments.get("end") or None,
            query=arguments.get("query") or None,
            limit=max(1, min(limit, 500)),
            event_type=arguments.get("type") or None,
        )
        return {"ok": True, "events": events, "count": len(events)}

    def _update_calendar_event(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.calendar is None:
            raise RuntimeError("日历未启用")
        event_id = str(arguments.get("id") or "").strip()
        if not event_id:
            raise ValueError("id 不能为空")
        existing = self.calendar.get_event(event_id)
        if existing is not None and existing.get("type") == "memory":
            raise ValueError("记忆保存在日历里，请用 save_memory 或 delete_memory 工具维护")
        fields = {
            key: arguments[key]
            for key in ("title", "date", "time", "notes", "remind_minutes")
            if key in arguments
        }
        if "type" in arguments:
            fields["event_type"] = arguments["type"]
        if not fields:
            raise ValueError("没有需要修改的字段")
        event = self.calendar.update_event(event_id, **fields)
        return {"ok": True, "event": event}

    def _delete_calendar_event(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.calendar is None:
            raise RuntimeError("日历未启用")
        event_id = str(arguments.get("id") or "").strip()
        if not event_id:
            raise ValueError("id 不能为空")
        existing = self.calendar.get_event(event_id)
        if existing is not None and existing.get("type") == "memory":
            raise ValueError("删除记忆请使用 delete_memory 工具（按记忆 ID 删除）")
        return self.calendar.delete_event(event_id)

    # ------------------------- 工具实现：定时任务 -------------------------
    def _add_scheduled_task(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.tasks is None:
            raise RuntimeError("定时任务未启用")
        task = self.tasks.add_task(
            name=arguments.get("name"),
            prompt=arguments.get("prompt"),
            schedule=arguments.get("schedule"),
            time=arguments.get("time", ""),
            weekdays=arguments.get("weekdays") or [],
            date=arguments.get("date", ""),
            interval_minutes=arguments.get("interval_minutes", 0),
            notify_chat=self._as_bool(arguments.get("notify_chat"), True),
            enabled=self._as_bool(arguments.get("enabled"), True),
        )
        return {"ok": True, "task": task}

    def _list_scheduled_tasks(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.tasks is None:
            raise RuntimeError("定时任务未启用")
        tasks = self.tasks.list_tasks(include_runs=False)
        for task in tasks:
            task["last_result"] = str(task.get("last_result") or "")[:500]
            task["last_error"] = str(task.get("last_error") or "")[:500]
        return {
            "ok": True,
            "tasks": tasks,
            "count": len(tasks),
            "status": self.tasks.status(),
        }

    def _update_scheduled_task(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.tasks is None:
            raise RuntimeError("定时任务未启用")
        task_id = str(arguments.get("id") or "").strip()
        if not task_id:
            raise ValueError("id 不能为空")
        fields = {
            key: arguments[key]
            for key in (
                "name", "prompt", "schedule", "time", "weekdays",
                "date", "interval_minutes", "notify_chat", "enabled",
            )
            if key in arguments
        }
        if not fields:
            raise ValueError("没有需要修改的字段")
        for key in ("notify_chat", "enabled"):
            if key in fields:
                fields[key] = self._as_bool(fields[key])
        task = self.tasks.update_task(task_id, **fields)
        return {"ok": True, "task": task}

    def _delete_scheduled_task(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.tasks is None:
            raise RuntimeError("定时任务未启用")
        task_id = str(arguments.get("id") or "").strip()
        if not task_id:
            raise ValueError("id 不能为空")
        return self.tasks.delete_task(task_id)

    # ------------------------- 工具实现：工作空间 -------------------------
    @staticmethod
    def _as_bool(value: Any, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        if value is None:
            return default
        return bool(value)

    def _workspace(self) -> Any:
        if self.workspace is None:
            raise RuntimeError("工作空间未启用")
        return self.workspace

    def _list_files(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._workspace().list_files(
            path=str(arguments.get("path") or "."),
            recursive=self._as_bool(arguments.get("recursive"), False),
            max_results=arguments.get("max_results", 100),
        )

    def _read_file(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._workspace().read_file(
            path=str(arguments.get("path") or ""),
            max_chars=arguments.get("max_chars", 20000),
            start_line=arguments.get("start_line", 1),
            start_char=arguments.get("start_char", 0),
        )

    def _view_image(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """读取工作空间图片并保存为附件，供 AIFriend 注入下一轮模型请求。"""
        workspace = self._workspace()
        if self.attachments is None:
            return {"ok": False, "error": "附件存储未启用，无法查看图片"}
        path = str(arguments.get("path") or "").strip()
        if not path:
            return {"ok": False, "error": "缺少图片路径"}
        target = workspace.resolve(path)
        if not target.exists() or not target.is_file():
            return {"ok": False, "error": f"图片不存在：{path}"}
        try:
            data = target.read_bytes()
        except OSError as e:
            return {"ok": False, "error": f"读取图片失败：{e}"}
        if len(data) > MAX_ATTACHMENT_BYTES:
            return {
                "ok": False,
                "error": (
                    f"图片过大（最多 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB）"
                ),
            }
        mime = guess_attachment_mime(target.name)
        if attachment_kind(target.name, mime) != "image":
            return {"ok": False, "error": f"不是图片文件：{path}"}
        meta = self.attachments.save(target.name, mime, data)
        public = self.attachments.public(meta)
        return {
            "ok": True,
            "path": workspace.relative(target),
            "attachment": public,
            "note": "直接识别图片内容，根据情况自主区分是否需要详细描述。",
        }

    def _write_file(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._workspace().write_file(
            path=str(arguments.get("path") or ""),
            content=str(arguments.get("content") or ""),
            overwrite=self._as_bool(arguments.get("overwrite"), False),
        )

    def _edit_file(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._workspace().edit_file(
            path=str(arguments.get("path") or ""),
            old_string=str(arguments.get("old_string") or ""),
            new_string=str(arguments.get("new_string") or ""),
            replace_all=self._as_bool(arguments.get("replace_all"), False),
        )

    def _run_command(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._workspace().run_command(
            command=str(arguments.get("command") or ""),
            cwd=str(arguments.get("cwd") or "."),
            timeout_seconds=arguments.get("timeout_seconds", 30),
        )
