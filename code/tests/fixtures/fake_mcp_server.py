"""测试用的最小 MCP stdio 服务器（换行分隔 JSON-RPC 2.0）。"""

import json
import os
import sys

PROTOCOL_VERSION = "2025-06-18"

TOOLS = [
    {
        "name": "echo",
        "title": "Echo",
        "description": "回显传入的文本",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "add",
        "description": "把两个数字相加",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number"},
                "b": {"type": "number"},
            },
            "required": ["a", "b"],
        },
    },
    {
        "name": "is_error",
        "description": "返回一个 isError=true 的 MCP 结果",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "env_info",
        "description": "返回环境变量、工作目录和命令行参数",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "weird.tool/name",
        "description": "名字里带有需要清理的字符",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def send(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def text_result(text, *, structured=None, is_error=False):
    result = {"content": [{"type": "text", "text": text}]}
    if structured is not None:
        result["structuredContent"] = structured
    if is_error:
        result["isError"] = True
    return result


def read_reply(request_id):
    """读取客户端对服务器请求的回复，忽略通知。"""
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if isinstance(message, dict) and message.get("id") == request_id:
            return message
    return {}


def handle_call(message):
    params = message.get("params") or {}
    name = str(params.get("name") or "")
    arguments = params.get("arguments") or {}
    request_id = message.get("id")
    if name == "echo":
        if arguments.get("ping_client"):
            send({"jsonrpc": "2.0", "id": "server-ping-1", "method": "ping"})
            reply = read_reply("server-ping-1")
            if reply.get("result") != {}:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": text_result(
                            "client did not answer ping", is_error=True
                        ),
                    }
                )
                return
        send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": text_result(
                    str(arguments.get("text") or ""),
                    structured={"echo": arguments.get("text")},
                ),
            }
        )
        return
    if name == "add":
        total = arguments.get("a", 0) + arguments.get("b", 0)
        send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": text_result(str(total)),
            }
        )
        return
    if name == "is_error":
        send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": text_result("故意返回的错误", is_error=True),
            }
        )
        return
    if name == "env_info":
        info = {
            "secret": os.environ.get("FAKE_MCP_SECRET"),
            "cwd": os.getcwd(),
            "argv": sys.argv[1:],
        }
        send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": text_result(json.dumps(info, ensure_ascii=False)),
            }
        )
        return
    if name == "weird.tool/name":
        send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": text_result("weird ok"),
            }
        )
        return
    send(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": f"未知工具：{name}"},
        }
    )


def main():
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "fake-mcp", "version": "1.2.3"},
                        "instructions": "fake server for tests",
                    },
                }
            )
        elif method == "notifications/initialized":
            # 服务端通知应被客户端忽略
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/message",
                    "params": {"level": "info", "data": "ready"},
                }
            )
        elif method == "tools/list":
            params = message.get("params") or {}
            start = int(params.get("cursor") or 0)
            chunk = TOOLS[start : start + 2]
            result = {"tools": chunk}
            if start + 2 < len(TOOLS):
                result["nextCursor"] = str(start + 2)
            send({"jsonrpc": "2.0", "id": request_id, "result": result})
        elif method == "tools/call":
            handle_call(message)
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        elif request_id is not None:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


if __name__ == "__main__":
    main()
