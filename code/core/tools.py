"""
内置工具注册表

这些工具供 LLM 通过 function calling 调用：
    - get_current_time       当前时间
    - wait                   等待指定毫秒数
    - search_memory          搜索记忆和对话历史
    - save_memory            保存用户重要信息
    - get_user_profile       用户资料与当前上下文
    - search_knowledge_base  本地知识库语义检索（RAG）
    - search_deep_memory     在深度记忆归档中按层级检索
    - list_files             查看工作空间文件列表
    - read_file              读取工作空间文件
    - write_file             写入工作空间文件
    - edit_file              编辑工作空间文件
    - run_command            在工作空间中执行命令
"""

import json
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from .logging_utils import elapsed_ms, get_logger, preview
from .memory import MemoryManager

logger = get_logger("tools")

MAX_WAIT_MS = 120000


class ToolRegistry:
    """把本地能力暴露成 LLM 可调用的工具"""

    def __init__(
        self,
        memory: MemoryManager,
        rag: Optional[Any] = None,
        deep_memory: Optional[Any] = None,
        workspace: Optional[Any] = None,
        calendar: Optional[Any] = None,
        tasks: Optional[Any] = None,
    ) -> None:
        self.memory = memory
        self.rag = rag
        self.deep_memory = deep_memory
        self.workspace = workspace
        self.calendar = calendar
        self.tasks = tasks

    def definitions(self) -> List[Dict[str, Any]]:
        """OpenAI 风格的 tools 定义"""
        tools: List[Dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": "get_current_time",
                    "description": "获取当前本地日期、时间和时区。当用户询问现在几点、今天日期等时使用。",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "wait",
                    "description": (
                        "等待指定毫秒数后再继续，用于需要等待外部任务或控制执行节奏的长时间任务。"
                        "单次最多等待 120000 毫秒（2 分钟）；需要更久时可以分多次调用。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "milliseconds": {
                                "type": "integer",
                                "description": "要等待的毫秒数，例如 5000 表示等待 5 秒",
                            },
                        },
                        "required": ["milliseconds"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_memory",
                    "description": "搜索已保存的用户记忆和过去的对话记录。当需要回忆用户偏好、过去聊过的内容时使用。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "搜索关键词或短语",
                            },
                            "limit": {
                                "type": "integer",
                                "description": "最多返回多少条结果，默认 5",
                            },
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "save_memory",
                    "description": "保存一条关于用户的重要事实或偏好，供以后对话使用。当用户明确让你记住某事时使用。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "content": {
                                "type": "string",
                                "description": "要记住的内容，尽量简洁",
                            },
                        },
                        "required": ["content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_user_profile",
                    "description": "获取用户 ID、偏好、当前情绪和对话主题等资料。",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                    },
                },
            },
        ]

        if self.rag is not None:
            tools.append({
                "type": "function",
                "function": {
                    "name": "search_knowledge_base",
                    "description": "在本地知识库中进行语义检索。当用户询问知识库、文档或资料中的内容时使用。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "检索问题或关键词",
                            },
                            "top_k": {
                                "type": "integer",
                                "description": "返回结果数量，默认 3",
                            },
                        },
                        "required": ["query"],
                    },
                },
            })

        if self.deep_memory is not None:
            tools.append({
                "type": "function",
                "function": {
                    "name": "search_deep_memory",
                    "description": (
                        "在深度记忆归档中检索较早的主线信息。先用 brief 或 overview 了解概况，"
                        "信息不足时再逐级取 detail 或 raw；最后按 "
                        "简要 → 概况 → 详细 → 原生数据 的层次统一汇总。"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "要找的内容或关键词",
                            },
                            "level": {
                                "type": "string",
                                "enum": ["brief", "overview", "detail", "raw"],
                                "description": "取哪一层：简要 / 概况 / 详细 / 原生数据，默认 overview",
                            },
                            "top_k": {
                                "type": "integer",
                                "description": "最多返回多少条归档，默认 3",
                            },
                        },
                        "required": ["query"],
                    },
                },
            })

        if self.workspace is not None:
            tools.extend([
                {
                    "type": "function",
                    "function": {
                        "name": "list_files",
                        "description": "列出工作空间中的文件和目录。路径相对于工作空间根目录。",
                        "parameters": {
                            "type": "object",
                            "properties": {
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
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "description": "读取工作空间中的文本文件。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {
                                    "type": "string",
                                    "description": "文件路径，相对于工作空间根目录",
                                },
                                "max_chars": {
                                    "type": "integer",
                                    "description": "最多返回多少个字符，默认 20000",
                                },
                            },
                            "required": ["path"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "description": "把内容写入工作空间文件；默认不覆盖已存在的文件。",
                        "parameters": {
                            "type": "object",
                            "properties": {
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
                            "required": ["path", "content"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "edit_file",
                        "description": "把工作空间文件中的一段文本替换成新文本。",
                        "parameters": {
                            "type": "object",
                            "properties": {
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
                            "required": ["path", "old_string", "new_string"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "run_command",
                        "description": (
                            "在工作空间中执行 shell 命令并返回输出。"
                            "命令仍可访问容器内其他路径，只应在可信环境使用。"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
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
                            "required": ["command"],
                        },
                    },
                },
            ])

        if self.calendar is not None:
            tools.extend([
                {
                    "type": "function",
                    "function": {
                        "name": "add_calendar_event",
                        "description": (
                            "在日历里记录一个日期事项，例如约会、生日、截止日期。"
                            "remind_minutes 控制提前多少分钟推送到主线，0 表示不提醒。"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "title": {
                                    "type": "string",
                                    "description": "事项标题",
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
                                    "description": "可选备注",
                                },
                                "remind_minutes": {
                                    "type": "integer",
                                    "description": (
                                        "可选，提前多少分钟提醒，默认 15；"
                                        "0 表示不提醒，不设上限"
                                    ),
                                },
                            },
                            "required": ["title", "date"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "list_calendar_events",
                        "description": "查看日历事项，可按日期范围或关键词筛选。",
                        "parameters": {
                            "type": "object",
                            "properties": {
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
                                "limit": {
                                    "type": "integer",
                                    "description": "最多返回多少条，默认 50",
                                },
                            },
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "update_calendar_event",
                        "description": "修改日历里已有的事项；只传需要修改的字段。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "事项 ID",
                                },
                                "title": {"type": "string", "description": "新标题"},
                                "date": {
                                    "type": "string",
                                    "description": "新日期 YYYY-MM-DD",
                                },
                                "time": {
                                    "type": "string",
                                    "description": "新时间 HH:MM；传空字符串表示改为全天",
                                },
                                "notes": {"type": "string", "description": "新备注"},
                                "remind_minutes": {
                                    "type": "integer",
                                    "description": "新提醒提前量（分钟），0 表示不提醒",
                                },
                            },
                            "required": ["id"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "delete_calendar_event",
                        "description": "删除日历里的一个事项。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "事项 ID",
                                },
                            },
                            "required": ["id"],
                        },
                    },
                },
            ])

        if self.tasks is not None:
            tools.extend([
                {
                    "type": "function",
                    "function": {
                        "name": "add_scheduled_task",
                        "description": (
                            "创建一个定时任务，到点后让 AI 在独立上下文里执行任务内容。"
                            "例如每天早上的天气提醒。"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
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
                                    "description": (
                                        "重复方式：daily 每天、weekly 每周、"
                                        "once 一次性、interval 每隔 N 分钟"
                                    ),
                                },
                                "time": {
                                    "type": "string",
                                    "description": "daily/weekly/once 的执行时间 HH:MM",
                                },
                                "weekdays": {
                                    "type": "array",
                                    "items": {"type": "integer"},
                                    "description": (
                                        "weekly 使用，1=周一 … 7=周日，例如 [1,3,5]"
                                    ),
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
                            "required": ["name", "prompt", "schedule"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "list_scheduled_tasks",
                        "description": "查看已创建的定时任务、下次执行时间和最近一次结果。",
                        "parameters": {
                            "type": "object",
                            "properties": {},
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "update_scheduled_task",
                        "description": "修改定时任务；只传需要修改的字段。",
                        "parameters": {
                            "type": "object",
                            "properties": {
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
                            "required": ["id"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "delete_scheduled_task",
                        "description": "删除一个定时任务。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "任务 ID"},
                            },
                            "required": ["id"],
                        },
                    },
                },
            ])

        return tools

    def execute(self, name: str, arguments: Dict[str, Any]) -> str:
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
            handlers = {
                "get_current_time": self._get_current_time,
                "wait": self._wait,
                "search_memory": self._search_memory,
                "save_memory": self._save_memory,
                "get_user_profile": self._get_user_profile,
                "search_knowledge_base": self._search_knowledge_base,
                "search_deep_memory": self._search_deep_memory,
                "list_files": self._list_files,
                "read_file": self._read_file,
                "write_file": self._write_file,
                "edit_file": self._edit_file,
                "run_command": self._run_command,
            }
            if self.calendar is not None:
                handlers.update({
                    "add_calendar_event": self._add_calendar_event,
                    "list_calendar_events": self._list_calendar_events,
                    "update_calendar_event": self._update_calendar_event,
                    "delete_calendar_event": self._delete_calendar_event,
                })
            if self.tasks is not None:
                handlers.update({
                    "add_scheduled_task": self._add_scheduled_task,
                    "list_scheduled_tasks": self._list_scheduled_tasks,
                    "update_scheduled_task": self._update_scheduled_task,
                    "delete_scheduled_task": self._delete_scheduled_task,
                })
            handler = handlers.get(name)
            if handler is None:
                result = {"ok": False, "error": f"未知工具：{name}"}
                logger.warning("工具不存在：%s", name)
            else:
                result = handler(arguments)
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

    # ------------------------- 工具实现 -------------------------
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
        if not query:
            raise ValueError("query 不能为空")
        try:
            limit = int(arguments.get("limit", 5))
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(limit, 20))

        needle = query.lower()
        results: List[Dict[str, Any]] = []

        for memory in self.memory.get_memories():
            if needle in str(memory).lower():
                results.append({"source": "memory", "content": str(memory)[:1000]})
                if len(results) >= limit:
                    return {"ok": True, "query": query, "results": results}

        history = self.memory.get_recent_history(limit=500)
        for entry in reversed(history):
            content = str(entry.get("content", ""))
            if needle in content.lower():
                results.append({
                    "source": f"chat:{entry.get('role', 'unknown')}",
                    "content": content[:1000],
                    "timestamp": entry.get("timestamp", ""),
                })
                if len(results) >= limit:
                    break

        return {"ok": True, "query": query, "results": results}

    def _save_memory(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        content = str(arguments.get("content") or "").strip()
        if not content:
            raise ValueError("content 不能为空")
        if len(content) > 2000:
            content = content[:2000]
        self.memory.add_memory(content)
        return {"ok": True, "saved": content}

    def _get_user_profile(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        data = self.memory.memory_data
        context = data.get("current_context", {})
        return {
            "ok": True,
            "user_id": data.get("user_id", ""),
            "mood": context.get("mood", "unknown"),
            "preferences": data.get("user_preferences", {}),
            "memories_count": len(data.get("memories", [])),
        }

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

    def _search_deep_memory(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.deep_memory is None:
            raise RuntimeError("深度记忆归档未启用")
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("query 不能为空")
        level = str(arguments.get("level") or "overview").strip().lower()
        if level not in ("brief", "overview", "detail", "raw"):
            level = "overview"
        try:
            top_k = int(arguments.get("top_k", 3))
        except (TypeError, ValueError):
            top_k = 3
        top_k = max(1, min(top_k, 10))

        results = self.deep_memory.search(query, level=level, top_k=top_k)
        return {
            "ok": True,
            "query": query,
            "level": level,
            "level_label": {
                "brief": "简要",
                "overview": "概况",
                "detail": "详细",
                "raw": "原生数据",
            }[level],
            "results": results,
            "hint": (
                "结果不够时再调用一次，把 level 升级到 detail 或 raw；"
                "汇总回主线时默认只给概况，任务明确需要时才附详细或原生数据。"
            ),
        }

    # ------------------------- 日历工具 -------------------------
    def _add_calendar_event(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.calendar is None:
            raise RuntimeError("日历未启用")
        event = self.calendar.add_event(
            title=arguments.get("title"),
            date=arguments.get("date"),
            time=arguments.get("time", ""),
            notes=arguments.get("notes", ""),
            remind_minutes=arguments.get("remind_minutes", 15),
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
        )
        return {"ok": True, "events": events, "count": len(events)}

    def _update_calendar_event(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.calendar is None:
            raise RuntimeError("日历未启用")
        event_id = str(arguments.get("id") or "").strip()
        if not event_id:
            raise ValueError("id 不能为空")
        fields = {
            key: arguments[key]
            for key in ("title", "date", "time", "notes", "remind_minutes")
            if key in arguments
        }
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
        return self.calendar.delete_event(event_id)

    # ------------------------- 定时任务工具 -------------------------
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

    # ------------------------- 工作空间工具 -------------------------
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
            max_results=arguments.get("max_results", 200),
        )

    def _read_file(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._workspace().read_file(
            path=str(arguments.get("path") or ""),
            max_chars=arguments.get("max_chars", 20000),
        )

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
