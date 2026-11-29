"""内置文件工具 diff 功能测试：_build_file_diff / _file_diff 顶级键 / content_hash。

覆盖：
- unified diff 生成正确性（行数统计、文件头格式、CRLF 归一化）
- 边界降级（超大文件跳过、unchanged、新建文件）
- edit_file / write_file 结果携带 _file_diff（前端展示通道）与 content_hash
- 报错路径不携带 _file_diff
- _format_tool_result / _format_result_text 剥离 _file_diff（不进模型上下文）
- read_file 返回 content_hash
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from factory.agent_runtime.builtin_tools import (
    _build_file_diff,
    _content_hash,
    execute_read_file,
    execute_write_file,
    try_execute_builtin_file_tool,
)
from factory.agent_runtime.sub_agent import _format_result_text
from factory.chat_factory import _format_tool_result


def test_build_file_diff_basic_stats():
    old = "def test():\n    value = 1\n    print(value)\n    return value\n"
    new = "def test():\n    value = 2\n    print(value + 1)\n    return value\n"
    diff = _build_file_diff(old, new, "demo.py")
    assert diff["lines_added"] == 2
    assert diff["lines_removed"] == 2
    assert diff["diff_truncated"] is False
    assert diff["diff_skipped"] == ""
    assert diff["diff"].startswith("--- a/demo.py")
    assert "+++ b/demo.py" in diff["diff"]
    assert "+    value = 2" in diff["diff"]
    assert "-    value = 1" in diff["diff"]
    assert "@@ -1,4 +1,4 @@" in diff["diff"]
    assert diff["changed_ranges"] == [
        {"old_start_line": 2, "old_end_line": 3, "new_start_line": 2, "new_end_line": 3},
    ]


def test_hunk_source_starting_with_plus_or_minus_is_not_a_file_header():
    diff=_build_file_diff('-- old\n','++ new\n','prefix.txt')
    assert diff['lines_added'] == 1 and diff['lines_removed'] == 1
    assert diff['changed_ranges'] == [{'old_start_line':1,'old_end_line':1,'new_start_line':1,'new_end_line':1}]


def test_build_file_diff_crlf_normalized():
    old = "a = 1\r\nb = 2\r\n"
    new = "a = 1\nb = 3\n"
    diff = _build_file_diff(old, new, "x.txt")
    assert "-b = 2" in diff["diff"]
    assert "+b = 3" in diff["diff"]
    assert "\r" not in diff["diff"]


def test_build_file_diff_new_file_all_added():
    diff = _build_file_diff("", "line1\nline2\n", "new.txt")
    assert diff["lines_added"] == 2
    assert diff["lines_removed"] == 0
    assert diff["diff_skipped"] == ""
    assert diff["changed_ranges"] == [
        {"old_start_line": None, "old_end_line": None, "new_start_line": 1, "new_end_line": 2},
    ]


def test_build_file_diff_too_large_skipped():
    big = "x" * (256 * 1024 + 1)
    diff = _build_file_diff(big, big, "big.bin")
    assert diff["diff"] == ""
    assert diff["diff_skipped"] == "unchanged"
    assert diff["lines_added"] == 0 and diff["lines_removed"] == 0


def test_build_file_diff_large_changed_file_stats_are_unavailable():
    big = "a" * (256 * 1024 + 1)
    diff = _build_file_diff(big, big + "b", "big.txt")
    assert diff["diff_skipped"] == "file_too_large"
    assert diff["lines_added"] is None and diff["lines_removed"] is None
    assert diff["changed_ranges"] is None


def test_build_file_diff_truncation_keeps_complete_stats(monkeypatch):
    import factory.agent_runtime.builtin_tools as bt
    nl = chr(10)
    old = nl.join(f"line {i}" for i in range(12)) + nl
    new = old.replace("line 1" + nl, "changed 1" + nl).replace("line 10" + nl, "changed 10" + nl)
    monkeypatch.setattr(bt, "_FILE_DIFF_MAX_DIFF_CHARS", 55)
    diff = _build_file_diff(old, new, "truncated.txt")
    assert diff["diff_truncated"] is True
    assert diff["lines_added"] == 2
    assert diff["lines_removed"] == 2
    assert len(diff["changed_ranges"]) == 2


def test_build_file_diff_unchanged():
    text = "same\ncontent\n"
    diff = _build_file_diff(text, text, "same.py")
    assert diff["diff_skipped"] == "unchanged"
    assert diff["diff"] == ""


def test_write_file_new_file_with_diff(tmp_path):
    target = tmp_path / "w1.txt"
    result = execute_write_file({"path": str(target), "content": "abc", "mode": "create"})
    assert result["created"] is True
    assert result["_file_diff"]["lines_added"] == 1
    assert result["_file_diff"]["lines_removed"] == 0
    assert result["content_hash"] == _content_hash("abc")
    assert "内容指纹" in result["message"]
    assert target.read_text(encoding="utf-8") == "abc"


def test_write_file_overwrite_diff(tmp_path):
    target = tmp_path / "w2.txt"
    target.write_text("old line\n", encoding="utf-8")
    result = execute_write_file({"path": str(target), "content": "new line\n", "mode": "overwrite"})
    assert result["created"] is False
    assert result["_file_diff"]["lines_added"] == 1
    assert result["_file_diff"]["lines_removed"] == 1
    assert "-old line" in result["_file_diff"]["diff"]
    assert "+new line" in result["_file_diff"]["diff"]


def test_write_file_append_diff(tmp_path):
    target = tmp_path / "w3.txt"
    target.write_text("first\n", encoding="utf-8")
    result = execute_write_file({"path": str(target), "content": "second\n", "append": True})
    assert result["action"] == "append"
    assert result["_file_diff"]["lines_added"] == 1
    assert result["_file_diff"]["lines_removed"] == 0


def test_edit_file_result_contains_diff(tmp_path):
    target = tmp_path / "e1.py"
    target.write_text("value = 1\n", encoding="utf-8")
    result = try_execute_builtin_file_tool("edit_file", {
        "path": str(target),
        "old_string": "value = 1",
        "new_string": "value = 2",
    })
    assert "error" not in result
    assert result["_file_diff"]["lines_added"] == 1
    assert result["_file_diff"]["lines_removed"] == 1
    assert "-value = 1" in result["_file_diff"]["diff"]
    assert "+value = 2" in result["_file_diff"]["diff"]
    assert result["content_hash"] == _content_hash(target.read_bytes().decode("utf-8"))
    assert "diff +1 -1 行" in result["message"]
    summary = result["_model_result"]
    assert summary["success"] is True
    assert summary["replacements"] == 1
    assert summary["changed_range"] == {
        "old_start_line": 1, "old_end_line": 1,
        "new_start_line": 1, "new_end_line": 1,
    }
    assert summary["diff_omitted_reason"] == "duplicates_edit_request"
    assert "编辑成功" in summary["message"] and "已省略" in summary["message"]
    assert "_file_diff" in result and "diff" not in summary


def test_edit_file_error_no_diff(tmp_path):
    target = tmp_path / "e2.py"
    target.write_text("value = 1\n", encoding="utf-8")
    result = try_execute_builtin_file_tool("edit_file", {
        "path": str(target),
        "old_string": "不存在的原文",
        "new_string": "x",
    })
    assert "error" in result
    assert "_file_diff" not in result
    assert result["success"] is False


def test_format_result_text_strips_file_diff():
    payload = {"message": "ok", "path": "a.txt", "_file_diff": {"diff": "-a\n+b"}}
    text = _format_result_text(payload)
    assert "_file_diff" not in text
    assert json.loads(text)["message"] == "ok"


def test_format_tool_result_strips_file_diff():
    payload = {"message": "ok", "path": "a.txt", "_file_diff": {"diff": "-a\n+b"}}
    text = _format_tool_result(payload)
    assert "_file_diff" not in text
    assert json.loads(text)["message"] == "ok"


def test_formatters_use_private_model_summary_and_keep_ui_diff_separate():
    payload = {
        "message": "legacy fields",
        "path": "a.txt",
        "_model_result": {"success": True, "path": "a.txt", "replacements": 1},
        "_file_diff": {"diff": "-old" + chr(10) + "+new"},
    }
    for formatted in (_format_tool_result(payload), _format_result_text(payload)):
        model_payload = json.loads(formatted)
        assert model_payload == {"success": True, "path": "a.txt", "replacements": 1}
        assert "_file_diff" not in formatted


def test_formatters_strip_resync_signal():
    """终端补记信号 _file_history_resync 不进模型上下文（只走 SSE 顶级标记）。"""
    payload = {"message": "ok", "_file_history_resync": {"recorded": 2}}
    for formatted in (_format_tool_result(payload), _format_result_text(payload)):
        assert "_file_history_resync" not in formatted
        assert json.loads(formatted) == {"message": "ok"}


def test_edit_file_returns_compact_novel_diff(tmp_path):
    target = tmp_path / "inline.py"
    target.write_text("prefix OLD suffix" + chr(10), encoding="utf-8")
    result = try_execute_builtin_file_tool("edit_file", {
        "path": str(target), "old_string": "OLD", "new_string": "NEW",
    })
    summary = result["_model_result"]
    assert summary["success"] is True
    assert summary["diff_truncated"] is False
    assert "-prefix OLD suffix" in summary["diff"]
    assert "+prefix NEW suffix" in summary["diff"]


def test_read_file_content_hash(tmp_path):
    target = tmp_path / "r1.txt"
    # write_bytes 避开 Windows 下 text 模式的 \n→\r\n 转换，保证字节级一致
    target.write_bytes(b"hello\n")
    result = execute_read_file({"path": str(target)})
    assert result["content_hash"] == _content_hash("hello\n")
