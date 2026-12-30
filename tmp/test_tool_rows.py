"""验证工具调用拆行存储的往返一致性 + 旧格式兼容。"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from core.conversation_store import ConversationStore

tmp = Path(tempfile.mkdtemp())
store = ConversationStore(db_path=str(tmp / "test.db"))
store.ensure_live_session("t1")

entries = [
    {"id": "u1", "role": "user", "content": "帮我查天气", "timestamp": "2026-01-01T10:00:00"},
    {
        "id": "a1", "role": "ai", "content": "好的", "timestamp": "2026-01-01T10:00:05",
        "steps": [
            {"type": "thinking", "text": "想一想"},
            {"type": "tool_call", "id": "c1", "name": "search_memory", "arguments": {"query": "天气"}},
            {"type": "tool_result", "id": "c1", "name": "search_memory", "result": "结果1"},
            {"type": "tool_call", "id": "c2", "name": "get_current_time", "arguments": {}},
            {"type": "tool_result", "id": "c2", "name": "get_current_time", "result": "结果2"},
            {"type": "message", "text": "今天晴天"},
        ],
    },
    {"id": "u2", "role": "user", "content": "谢谢", "timestamp": "2026-01-01T10:01:00"},
]

store.replace_messages("t1", entries)

# 1) 数据库里工具调用确实独立成行
import sqlite3
conn = sqlite3.connect(str(tmp / "test.db"))
conn.row_factory = sqlite3.Row
rows = conn.execute("SELECT id, seq, role, kind, content, hidden FROM messages WHERE session_id='t1' ORDER BY seq").fetchall()
print("行数:", len(rows))
for r in rows:
    print(" ", r["seq"], r["role"], r["kind"], r["hidden"], (r["content"] or "")[:40])
tool_rows = [r for r in rows if r["role"] == "tool"]
assert len(tool_rows) == 4, f"应有 4 条工具行，实际 {len(tool_rows)}"
assert len(rows) == 3 + 4

# 消息行 data 里不应再有 tool_call/tool_result，但有 step_count
ai_row = [r for r in rows if r["id"] == "a1"][0]
ai_data = json.loads(conn.execute("SELECT data FROM messages WHERE id='a1'").fetchone()["data"])
types = [s.get("type") for s in ai_data.get("steps", [])]
assert "tool_call" not in types and "tool_result" not in types, types
assert ai_data.get("step_count") == 6, ai_data.get("step_count")
print("消息行 steps 类型:", types, "step_count:", ai_data["step_count"])

# 2) 读取还原：与原始 entries 完全一致（含工具步骤穿插顺序）
loaded = store.load_messages("t1")
assert len(loaded) == 3, len(loaded)
assert loaded[1]["steps"] == entries[1]["steps"], json.dumps(loaded[1]["steps"], ensure_ascii=False)[:500]
assert "step_count" not in loaded[1], "step_count 不应泄漏到读取结果"
assert loaded[0] == entries[0] and loaded[2] == entries[2]
print("往返还原一致 ✓")

# 3) include_hidden=False 也正常（工具行被拼回，不参与过滤）
vis = store.load_messages("t1", include_hidden=False)
assert len(vis) == 3
assert loaded[1]["steps"] == vis[1]["steps"]
print("include_hidden=False 一致 ✓")

# 4) 计数/预览/搜索不含工具行
summary = store.summarize_session("t1")
assert summary["message_count"] == 3, summary
assert summary["total_messages"] == 3, summary
print("计数:", summary["message_count"], summary["total_messages"], "✓")
res = store.search_messages(["天气"])
assert res["total"] == 1, res["total"]  # 只命中 user 消息，工具行不命中
res2 = store.search_messages(["search_memory"])
assert res2["total"] == 0, res2["total"]  # 工具名不出现在搜索里（与拆分前一致）
print("搜索排除工具行 ✓")

# 5) 旧格式兼容：手工插入一条带完整 steps 的旧格式行
store.replace_messages("t2", [])
store.ensure_live_session("t2")
old_entry = dict(entries[1])
conn.execute("DELETE FROM messages WHERE session_id='t2'")
conn.execute(
    "INSERT INTO messages(session_id,id,seq,role,content,timestamp,hidden,kind,data) VALUES(?,?,?,?,?,?,?,?,?)",
    ("t2", "old1", 0, "ai", "旧消息", "2026-01-01T09:00:00", 0, "", json.dumps(old_entry, ensure_ascii=False)),
)
conn.commit()
old_loaded = store.load_messages("t2")
assert len(old_loaded) == 1
assert old_loaded[0]["steps"] == old_entry["steps"], "旧格式应原样读出"
print("旧格式兼容 ✓")

# 6) /new 归档：消息复制后仍完整
store.ensure_live_session("main")
store.replace_messages("main", entries)
arch = store.start_new_main_conversation()
aid = arch["archived_session_id"]
archived = store.load_messages(aid)
assert len(archived) == 3, len(archived)
assert archived[1]["steps"] == entries[1]["steps"], "归档后工具步骤应完整"
print("/new 归档完整 ✓")

print("\n全部通过")