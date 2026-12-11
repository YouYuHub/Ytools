# coding: utf-8
"""V2 文件历史版本链测试（docs/file_diff.md §9）：record_change / diff 视图 / 撤回 / 回退 / 保留 / 保存。"""
# 标准库
import hashlib
import json
import os
from pathlib import Path

# 第三方库
import pytest

# 自定义模块
from memory import file_history as store


@pytest.fixture()
def workdir(tmp_path, monkeypatch):
    """把版本链根目录指到临时目录 + 提供一个被跟踪的目标文件。

    注意：HISTORY_DIFF_ROOT 语义=session_files 根，真实落盘经
    files_path(.parent) 派生（无登录身份时为 <tmp>/session_files/<sid>/
    file_diffs）。断言落盘结构时用 store._root_dir(SESSION) 取根，
    不要硬编码拼接路径。
    """
    fake_root = tmp_path / "history_upload"
    monkeypatch.setattr(store, "HISTORY_DIFF_ROOT", fake_root)
    target = tmp_path / "proj" / "main.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8", newline="")
    return {"root": fake_root, "target": target}


SESSION = "pytest-history"


def _record(target: Path, old: str, new: str, tool="edit_file", rnd=1):
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_text(new,encoding='utf-8',newline='')
    return store.record_change(
        SESSION,
        path=str(target),
        display_path=str(target),
        old_text=old,
        new_text=new,
        tool=tool,
        round_number=rnd,
    )


def test_record_creates_baseline_and_tool_versions(workdir):
    target = workdir["target"]
    result = _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    assert result["recorded"] is True
    files = store.list_files(SESSION)
    assert len(files) == 1
    entry = files[0]
    assert entry["path"] == str(target)
    assert entry["added"] == 1 and entry["removed"] == 1
    # 目录结构：meta.json + g0/v000_base.txt + g0/v001.txt
    key_dir = store._root_dir(SESSION) / entry["key"]
    assert (key_dir / "meta.json").exists()
    assert (key_dir / "g0" / "v000_base.txt").read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"
    assert (key_dir / "g0" / "v001.txt").read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 3\n"


def test_total_diff_is_baseline_vs_current(workdir):
    """多次修改后 Total Diff = diff(基线, 当前)，而不是增量拼接（GPT 建议核心）。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n", rnd=1)
    _record(target, "a = 10\nb = 2\nc = 3\n", "a = 10\nb = 20\nc = 3\n", rnd=1)
    result = _record(target, "a = 10\nb = 20\nc = 3\n", "a = 10\nb = 20\nc = 30\n", rnd=1)
    assert result["recorded"] is True
    total = store.total_diff(SESSION, result["key"])
    assert total["lines_added"] == 3
    assert total["lines_removed"] == 3
    assert "+a = 10" in total["diff"] and "-a = 1" in total["diff"]
    assert "+b = 20" in total["diff"] and "-b = 2" in total["diff"]
    assert "+c = 30" in total["diff"] and "-c = 3" in total["diff"]


def test_change_diff_is_single_step(workdir):
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n", rnd=1)
    result = _record(target, "a = 10\nb = 2\nc = 3\n", "a = 10\nb = 20\nc = 3\n", rnd=1)
    single = store.single_diff(SESSION, result["key"], 2)
    assert single["prev_v"] == 1
    assert single["lines_added"] == 1 and single["lines_removed"] == 1
    assert "+b = 20" in single["diff"] and "-b = 2" in single["diff"]


def test_record_idempotent_on_same_content(workdir):
    target = workdir["target"]
    text = "a = 1\nb = 2\nc = 3\n"
    _record(target, text, "a = 10\nb = 2\nc = 3\n")
    result = _record(target, "a = 10\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    assert result["recorded"] is False and result.get("skipped") == "unchanged"
    assert len(store.list_files(SESSION)) == 1


def test_external_change_detected(workdir):
    """用户在两次编辑之间手改文件 → 时间线为 [base, tool, external, tool]。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    # 外部手改（不经 record_change）
    target.write_text("a = 10\nb = 2\nc = 3\n# user note\n", encoding="utf-8", newline="")
    result = _record(
        target,
        "a = 10\nb = 2\nc = 3\n# user note\n",
        "a = 10\nb = 2\nc = 99\n",
    )
    assert result["external_snapshot"] == 2
    versions = store.versions_of(SESSION, result["key"])
    assert [item["role"] for item in versions] == ["baseline", "tool", "external", "tool"]
    # external 版本的 diff 展示"用户改了什么"（+ 用户注释行）
    single = store.single_diff(SESSION, result["key"], 2)
    assert "+# user note" in single["diff"]


def test_rollback_to_round(workdir):
    """回退到第 N 轮发起时状态 = round < N 的最新快照。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n", rnd=1)
    # 真实流程中工具已写盘，这里同步写盘模拟
    target.write_text("a = 10\nb = 2\nc = 3\n", encoding="utf-8", newline="")
    _record(target, "a = 10\nb = 2\nc = 3\n", "a = 10\nb = 20\nc = 3\n", rnd=2)
    target.write_text("a = 10\nb = 20\nc = 3\n", encoding="utf-8", newline="")
    assert target.read_text(encoding="utf-8") == "a = 10\nb = 20\nc = 3\n"
    # 回退到第 2 轮发起时（round<2 的最新 = v1）
    result = store.rollback(SESSION, store.file_key(str(target)), to_round=2)
    assert result["restored_to"]["v"] == 1
    assert target.read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 3\n"
    versions = store.versions_of(SESSION, store.file_key(str(target)))
    assert versions[-1]["role"] == "rollback"
    assert versions[-1]["v"] == 3


def test_rollback_to_baseline_restores_disk(workdir):
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 20\nc = 30\n")
    store.rollback(SESSION, store.file_key(str(target)), target="baseline")
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"


def test_hunk_undo_restores_only_one_block(workdir):
    """间隔开的修改形成独立 hunk，各 hunk 可单独撤回。"""
    target = workdir["target"]
    # 20 行文件，修改第 1/7/13 行（未变区间 5 行 > 2n=4 → 3 个独立 hunk）
    old = "".join(f"line {i}\n" for i in range(1, 21))
    new = "".join(
        f"line {i} v2\n" if i in (1, 7, 13) else f"line {i}\n"
        for i in range(1, 21)
    )
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    key = store.file_key(str(target))
    result = store.hunk_undo(SESSION, key, 1)  # 撤回第二个 hunk（line 7）
    assert result["ok"] is True
    content = store.read_content(SESSION, key)
    assert "line 1 v2" in content["content"]
    assert "line 7\n" in content["content"]      # 已还原
    assert "line 13 v2" in content["content"]    # 未撤回的保留
    total = store.total_diff(SESSION, key)
    assert total["lines_added"] == 2 and total["lines_removed"] == 2


def test_hunk_undo_noop_errors(workdir):
    target = workdir["target"]
    _record(target, "a = 1\n", "a = 10\n")
    key = store.file_key(str(target))
    with pytest.raises(ValueError):
        store.hunk_undo(SESSION, key, 5)  # 越界
    # 全部还原后再撤 → 无变更可撤
    store.rollback(SESSION, key, target="baseline")
    with pytest.raises(ValueError):
        store.hunk_undo(SESSION, key, 0)


def test_user_save_with_optimistic_lock(workdir):
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\n", "a = 10\nb = 2\n")
    key = store.file_key(str(target))
    latest_hash = store.read_content(SESSION, key)["hash"]
    # 错误 hash → 冲突
    with pytest.raises(PermissionError):
        store.user_save(SESSION, key, "a = 111\nb = 2\n", "deadbeef")
    # 正确保存
    result = store.user_save(SESSION, key, "a = 111\nb = 2\n", latest_hash)
    assert result["ok"] is True
    assert target.read_text(encoding="utf-8") == "a = 111\nb = 2\n"
    versions = store.versions_of(SESSION, key)
    assert versions[-1]["role"] == "user_edit"


def test_keep_locks_history_and_opens_new_generation(workdir):
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\n", "a = 10\nb = 2\n")
    key = store.file_key(str(target))
    result = store.keep(SESSION, key)
    assert result["ok"] is True and result["new_gen"] == 1
    # 保留后：当前代（g1）基线 = 保留内容，Total 归零
    total = store.total_diff(SESSION, key)
    assert total["diff_skipped"] == "unchanged"
    # 保留后继续编辑仍可入链（新代）
    _record(target, "a = 10\nb = 2\n", "a = 10\nb = 22\n")
    total = store.total_diff(SESSION, key)
    assert total["lines_added"] == 1 and total["lines_removed"] == 1
    # 历史代锁定：回退到旧代版本被拒绝
    with pytest.raises(PermissionError):
        store.rollback(SESSION, key, to_version=1)


def test_oversized_file_not_recorded(workdir, monkeypatch):
    target = workdir["target"]
    monkeypatch.setattr(store.file_snapshots,'MAX_BYTES',128)
    big = "x" * 129
    result = _record(target, "a = 1\n", big)
    assert result["recorded"] is False
    assert result.get("skipped") == "file_too_large"
    assert store.list_files(SESSION) == []


def test_file_key_stable_case_insensitive(workdir):
    """Follow platform path semantics; POSIX case-distinct files stay distinct."""
    if os.name == 'nt':
        assert store.file_key("C:/A/B.py") == store.file_key("c:\\a\\b.py")
    else:
        assert store.file_key('/A/B.py') != store.file_key('/a/b.py')
        assert store.file_key('/a/./b.py') == store.file_key('/a/b.py')


def test_hunk_parsing(workdir):
    hunks = store.parse_hunks(
        "--- a/f\n+++ b/f\n@@ -1,3 +1,3 @@\n-a = 1\n+a = 10\n@@ -10 +10 @@\n-z\n+z"
    )
    assert len(hunks) == 2
    assert hunks[0] == {"old_start": 1, "old_count": 3, "new_start": 1, "new_count": 3}
    assert hunks[1] == {"old_start": 10, "old_count": 1, "new_start": 10, "new_count": 1}


def test_hunk_keep_accepts_only_target(workdir):
    """保留此处：只接受目标差异块，其余还原为基线，写回磁盘并开新代。"""
    target = workdir["target"]
    # 20 行文件，改动第 1/7/13 行 → 3 个独立 hunk
    old = "".join(f"line {i}\n" for i in range(1, 21))
    new = "".join(
        f"line {i} v2\n" if i in (1, 7, 13) else f"line {i}\n"
        for i in range(1, 21)
    )
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    key = store.file_key(str(target))
    result = store.hunk_keep(SESSION, key, 1)  # 只保留 line 7 的修改
    assert result["ok"] is True and result["new_gen"] == 1
    content = store.read_content(SESSION, key)
    assert "line 1\n" in content["content"]      # 未保留的 hunk 已还原
    assert "line 7 v2" in content["content"]     # 目标 hunk 保留
    assert "line 13\n" in content["content"]     # 未保留的 hunk 已还原
    assert target.read_text(encoding="utf-8") == content["content"]  # 磁盘同步
    total = store.total_diff(SESSION, key)
    assert total["diff_skipped"] == "unchanged"  # 新代 Total 归零
    # 历史版本仍可查看（hunk_keep 版本含"其余还原"前后状态）
    versions = store.versions_of(SESSION, key)
    assert versions[-2]["role"] == "hunk_keep"
    assert versions[-1]["role"] == "baseline"


def test_hunk_keep_delete_only_block(workdir):
    """保留"纯删除"差异块：目标区段被删除，其余保留。"""
    target = workdir["target"]
    old = "l1\nl2\nl3\nl4\nl5\nl6\nl7\nl8\nl9\nl10\nl11\nl12\nl13\nl14\nl15\n"
    # 删除 l7（20 行中间），加尾部注释 → 2 个 hunk
    new = "l1\nl2\nl3\nl4\nl5\nl6\nl8\nl9\nl10\nl11\nl12\nl13\nl14\nl15\n# tail\n"
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    key = store.file_key(str(target))
    result = store.hunk_keep(SESSION, key, 0)  # 只接受"删除 l7"这一块
    assert result["ok"] is True
    content = store.read_content(SESSION, key)["content"]
    assert "l7" not in content          # 目标删除生效
    assert "# tail" not in content      # 其余 hunk 还原为基线
    assert content.count("l1\n") == 1 and "l15\n" in content


def test_sync_from_disk_merges_external_edit(workdir):
    """从磁盘刷新：外部修改并入版本链，Total Diff 随之重算。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\n", "a = 10\nb = 2\n")
    key = store.file_key(str(target))
    # 外部（如 VS Code）改文件
    target.write_text("a = 10\nb = 999\n", encoding="utf-8", newline="")
    result = store.sync_from_disk(SESSION, key)
    assert result["synced"] is True
    versions = store.versions_of(SESSION, key)
    assert versions[-1]["role"] == "external"
    total = store.total_diff(SESSION, key)
    assert "+b = 999" in total["diff"] and "-b = 2" in total["diff"]
    # 再同步一次 → 一致，no-op
    result2 = store.sync_from_disk(SESSION, key)
    assert result2["synced"] is False


def test_list_files_hide_clean(workdir):
    """hide_clean=True 隐藏已全部撤回（无行数变化）的文件；留档仍可删除。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\n", "a = 10\nb = 2\n")
    key = store.file_key(str(target))
    assert len(store.list_files(SESSION, hide_clean=True)) == 1
    # 全部还原 → Total 归零 → hide_clean 过滤掉；显式列出仍可见
    store.rollback(SESSION, key, target="baseline")
    assert store.list_files(SESSION, hide_clean=True) == []
    assert len(store.list_files(SESSION, hide_clean=False)) == 1
    # 留档清理接口
    assert store.delete_file_history(SESSION, key) is True
    assert store.list_files(SESSION, hide_clean=False) == []


# ---------------- V2.2：全文视图 / 区间撤留 / 磁盘同步 / 批量清理 ----------------

def test_full_view_rows_and_hunks(workdir):
    """full_view：ctx/del/add 行序列 + hunk 坐标（含 index），供前端全文渲染。"""
    target = workdir["target"]
    old = "".join(f"line {i}\n" for i in range(1, 21))
    new = "".join(
        f"line {i} v2\n" if i in (1, 7, 13) else f"line {i}\n"
        for i in range(1, 21)
    )
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    view = store.full_view(SESSION, store.file_key(str(target)))
    kinds = [row["t"] for row in view["rows"]]
    assert kinds.count("del") == 3 and kinds.count("add") == 3
    assert len(view["hunks"]) == 3
    assert [h["index"] for h in view["hunks"]] == [0, 1, 2]
    # ctx 行带双行号，del 行无 n、add 行无 o（hunk0 占行 1 → 首个 ctx 为行 2）
    first_ctx = next(r for r in view["rows"] if r["t"] == "ctx")
    assert first_ctx["o"] == 2 and first_ctx["n"] == 2
    del_row = next(r for r in view["rows"] if r["t"] == "del")
    assert "n" not in del_row and del_row["o"] == 1
    add_row = next(r for r in view["rows"] if r["t"] == "add")
    assert "o" not in add_row and add_row["s"].endswith("v2")
    assert view["truncated"] is False


def test_full_view_truncation(workdir):
    """full_view 超过 max_rows 截断（前端回退 compact 模式）。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 30\n")
    view = store.full_view(SESSION, store.file_key(str(target)), max_rows=2)
    assert view["truncated"] is True
    assert len(view["rows"]) <= 2


def test_hunk_undo_until_hunk_restores_tail(workdir):
    """撤回此处及之后：hunk0..末尾全部还原，内容等于基线。"""
    target = workdir["target"]
    old = "".join(f"line {i}\n" for i in range(1, 21))
    new = "".join(
        f"line {i} v2\n" if i in (1, 7, 13) else f"line {i}\n"
        for i in range(1, 21)
    )
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    key = store.file_key(str(target))
    result = store.hunk_undo(SESSION, key, 0, until_hunk=True)
    assert result["ok"] is True and result["undone_count"] == 3
    content = store.read_content(SESSION, key)["content"]
    assert "line 1 v2" not in content and "line 13 v2" not in content
    assert content == old                     # 全部还原 = 基线
    assert target.read_text(encoding="utf-8") == old   # 磁盘同步写回


def test_hunk_keep_until_hunk_accepts_tail(workdir):
    """保留此处及之后：接受目标及之后所有差异块，之前的还原为基线。"""
    target = workdir["target"]
    old = "".join(f"line {i}\n" for i in range(1, 21))
    new = "".join(
        f"line {i} v2\n" if i in (1, 7, 13) else f"line {i}\n"
        for i in range(1, 21)
    )
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    key = store.file_key(str(target))
    result = store.hunk_keep(SESSION, key, 1, until_hunk=True)
    assert result["ok"] is True and result["kept_count"] == 2
    content = store.read_content(SESSION, key)["content"]
    assert "line 1\n" in content and "line 1 v2" not in content   # hunk0 还原
    assert "line 7 v2" in content and "line 13 v2" in content     # 尾部保留
    total = store.total_diff(SESSION, key)
    assert total["diff_skipped"] == "unchanged"   # 新代 Total 归零


def test_hunk_undo_single_writes_disk(workdir):
    """单块撤回后磁盘同步更新（编辑器与磁盘一致）。"""
    target = workdir["target"]
    old = "".join(f"line {i}\n" for i in range(1, 21))
    new = "".join(
        f"line {i} v2\n" if i in (1, 7, 13) else f"line {i}\n"
        for i in range(1, 21)
    )
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    key = store.file_key(str(target))
    store.hunk_undo(SESSION, key, 1)
    disk = target.read_text(encoding="utf-8")
    assert "line 7\n" in disk and "line 7 v2" not in disk
    assert "line 1 v2" in disk and "line 13 v2" in disk


def test_cleanup_file_histories_removes_only_clean(workdir):
    """批量清理：只清无行数变化的留档；仍有变更的文件不受影响。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\n", "a = 10\nb = 2\n")
    dirty_key = store.file_key(str(target))
    # 第二个文件：全部撤回 → clean
    other = workdir["target"].parent / "other.txt"
    other.write_text("x = 2\n", encoding="utf-8", newline="")
    store.record_change(
        SESSION, path=str(other), display_path=str(other),
        old_text="x = 1\n", new_text="x = 2\n", tool="write_file", round_number=1,
    )
    clean_key = store.file_key(str(other))
    store.rollback(SESSION, clean_key, target="baseline")
    result = store.cleanup_file_histories(SESSION, clean_only=True)
    assert result["removed_count"] == 1
    assert result["removed"][0]["key"] == clean_key
    assert store.list_files(SESSION, hide_clean=False) == [
        item for item in store.list_files(SESSION, hide_clean=False) if item["key"] == dirty_key
    ]
    assert len(store.list_files(SESSION, hide_clean=True)) == 1


def test_full_view_hunks_match_hunk_undo(workdir):
    """full_view.hunks 与 hunk_undo/keep 的 hunk_index 同一坐标体系。"""
    target = workdir["target"]
    old = "".join(f"line {i}\n" for i in range(1, 21))
    new = "".join(
        f"line {i} v2\n" if i in (1, 7, 13) else f"line {i}\n"
        for i in range(1, 21)
    )
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    key = store.file_key(str(target))
    view = store.full_view(SESSION, key)
    total = store.total_diff(SESSION, key)
    assert len(view["hunks"]) == len(store.parse_hunks(total["diff"])) == 3
    # 按 full_view 坐标撤回 hunk1，结果与 parse_hunks 坐标一致
    store.hunk_undo(SESSION, key, view["hunks"][1]["index"])
    content = store.read_content(SESSION, key)["content"]
    assert "line 7 v2" not in content and "line 1 v2" in content


def test_hunk_index_consistent_with_full_view(workdir):
    """V2.3 回归：相邻变更在 unified n=2 下合并、SequenceMatcher 下独立——
    编辑器按 full_view 序号撤回必须精确命中同一块（此前两套坐标错位导致越界）。"""
    target = workdir["target"]
    # 相隔 3 行的两处修改：unified(n=2) 合并为 1 个 hunk；SequenceMatcher 是 2 块
    old = "".join(f"line {i}\n" for i in range(1, 12))
    new = "\n".join(
        "line 2 CHANGED" if i == 2 else ("line 6 CHANGED" if i == 6 else f"line {i}")
        for i in range(1, 12)
    ) + "\n"
    target.write_text(old, encoding="utf-8", newline="")
    _record(target, old, new)
    key = store.file_key(str(target))
    view = store.full_view(SESSION, key)
    assert len(view["hunks"]) == 2
    # 撤回第二块（前端显示的差异块 #2）→ 只还原 line 6，line 2 保留
    result = store.hunk_undo(SESSION, key, 1)
    assert result["ok"] is True
    content = store.read_content(SESSION, key)["content"]
    assert "line 2 CHANGED" in content
    assert "line 6\n" in content and "line 6 CHANGED" not in content
    # 保留第二块 → 新代只含第二处修改
    target.write_text(new, encoding="utf-8", newline="")
    _record(target, old, new, rnd=2)
    result2 = store.hunk_keep(SESSION, key, 1)
    assert result2["ok"] is True
    content2 = store.read_content(SESSION, key)["content"]
    assert "line 6 CHANGED" in content2 and "line 2 CHANGED" not in content2


def test_keep_all_batches(workdir, tmp_path):
    """批量保留：多文件未决变更一次性封版——Total Diff 归零、当前代锁定。"""
    target = workdir["target"]
    target2 = tmp_path / "proj" / "util.py"
    target2.write_text("x = 1\n", encoding="utf-8", newline="")
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    _record(target2, "x = 1\n", "x = 2\ny = 3\n")
    # record 只入链不落盘：模拟真实流程中工具已把新内容写到磁盘
    target.write_text("a = 10\nb = 2\nc = 3\n", encoding="utf-8", newline="")
    target2.write_text("x = 2\ny = 3\n", encoding="utf-8", newline="")
    result = store.keep_all(SESSION)
    assert result["kept_count"] == 2 and len(result["skipped"]) == 0
    for item in result["kept"]:
        total = store.total_diff(SESSION, item["key"])
        assert total["lines_added"] == 0 and total["lines_removed"] == 0
    # 磁盘内容保持不变（保留 = 接受当前内容，不改文件）
    assert target.read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 3\n"
    assert target2.read_text(encoding="utf-8") == "x = 2\ny = 3\n"
    # 已无未决变更 → hide_clean 列表为空；重复批量保留返回空
    assert store.list_files(SESSION, hide_clean=True) == []
    assert store.keep_all(SESSION)["kept_count"] == 0
    # 锁定语义与单文件 keep 一致：已封版旧代的版本拒绝作为回退目标
    key = store.file_key(str(target))
    with pytest.raises(PermissionError):
        store.rollback(SESSION, key, to_version=1)


def test_revert_all_batches(workdir, tmp_path):
    """批量撤回：多文件未决变更一次性回退到各自本轮基线（磁盘同步写回）。"""
    target = workdir["target"]
    target2 = tmp_path / "proj" / "util.py"
    target2.write_text("x = 1\n", encoding="utf-8", newline="")
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    _record(target2, "x = 1\n", "x = 2\ny = 3\n")
    # record 只入链不落盘：模拟真实流程中磁盘已是新内容
    target.write_text("a = 10\nb = 2\nc = 3\n", encoding="utf-8", newline="")
    target2.write_text("x = 2\ny = 3\n", encoding="utf-8", newline="")
    result = store.revert_all(SESSION)
    assert result["reverted_count"] == 2 and len(result["skipped"]) == 0
    for item in result["reverted"]:
        assert item["restored_to"]["hash"]
        assert item["disk_removed"] is False  # 基线非空 = 已存在文件的回退
    # 磁盘内容恢复为基线
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"
    assert target2.read_text(encoding="utf-8") == "x = 1\n"
    # Total Diff 归零 + hide_clean 列表为空 + 重复撤回为 no-op
    assert store.list_files(SESSION, hide_clean=True) == []
    assert store.revert_all(SESSION)["reverted_count"] == 0


def test_rollback_empty_baseline_removes_file(workdir):
    """新建文件回退到基线（空文本）：磁盘文件应被删除而非留 0 字节空文件。"""
    target = workdir["target"]
    new_path = target.parent / "brand_new.py"
    new_path.write_text("created = True\n", encoding="utf-8", newline="")
    store.record_change(
        SESSION, path=str(new_path), display_path=str(new_path),
        old_text="", new_text="created = True\n",
        tool="write_file", round_number=1,
    )
    key = store.file_key(str(new_path))
    result = store.rollback(SESSION, key, target="baseline")
    assert result["ok"] is True
    assert result["disk_removed"] is True
    assert not new_path.exists()  # 空文件不留磁盘
    # 版本链留档还在（编辑器仍可回看/找回内容）
    assert (store._root_dir(SESSION) / key / "meta.json").exists()


def test_revert_all_removes_new_files_and_keeps_modified(workdir, tmp_path):
    """revert_all 混合场景：新建文件删除磁盘文件，已有文件恢复基线内容。"""
    target = workdir["target"]
    new_file = tmp_path / "proj" / "created_by_tool.py"
    new_file.write_text("flag = 1\n", encoding="utf-8", newline="")
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    store.record_change(
        SESSION, path=str(new_file), display_path=str(new_file),
        old_text="", new_text="flag = 1\n",
        tool="write_file", round_number=1,
    )
    target.write_text("a = 10\nb = 2\nc = 3\n", encoding="utf-8", newline="")
    result = store.revert_all(SESSION)
    by_path = {item["path"]: item for item in result["reverted"]}
    assert result["reverted_count"] == 2
    assert by_path[str(new_file)]["disk_removed"] is True
    assert by_path[str(target)]["disk_removed"] is False
    assert not new_file.exists()
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"


def test_keep_all_with_cleanup_removes_histories(workdir):
    """keep_all(cleanup=True)：封版后版本链留档一并清理（默认行为）。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    key = store.file_key(str(target))
    key_dir = store._root_dir(SESSION) / key
    assert key_dir.exists()
    result = store.keep_all(SESSION, cleanup=True)
    assert result["kept_count"] == 1
    assert result["cleaned_count"] == 1
    assert not key_dir.exists()  # 封版后代已锁定，留档随之清理
    # cleanup=False 时不清理（供"想保留回看能力"的调用方使用）
    _record(target, "a = 10\nb = 2\nc = 3\n", "a = 11\n", rnd=2)
    result2 = store.keep_all(SESSION, cleanup=False)
    assert result2["kept_count"] == 1
    assert "cleaned_count" not in result2
    key_dir2 = store._root_dir(SESSION) / key
    assert key_dir2.exists()


def test_keep_all_skips_broken_entry_isolates_errors(workdir, tmp_path):
    """错误隔离：单个文件操作失败（孤儿条目）不影响其余文件（逐条记入 skipped）。"""
    target = workdir["target"]
    target2 = tmp_path / "proj" / "util.py"
    target2.write_text("x = 1\n", encoding="utf-8", newline="")
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    _record(target2, "x = 1\n", "x = 2\ny = 3\n")
    key2 = store.file_key(str(target2))
    # 模拟索引孤儿：删掉 target2 的版本链目录但 index.json 残留（磁盘异常场景）
    import shutil as _shutil
    _shutil.rmtree(store._root_dir(SESSION) / key2, ignore_errors=True)
    result = store.keep_all(SESSION)
    assert result["kept_count"] == 1
    assert len(result["skipped"]) == 1
    skipped = result["skipped"][0]
    assert skipped["key"] == key2
    assert skipped.get("reason")  # 带原因说明
    # 正常的 target 仍被批量保留成功
    assert store.total_diff(SESSION, store.file_key(str(target)))["lines_added"] == 0


def test_rounds_touched_groups_by_round(workdir):
    target = workdir["target"]
    other = target.parent / "other.py"
    _record(target, "a = 1\n", "a = 2\n", rnd=1)
    _record(target, "a = 2\n", "a = 3\n", rnd=1)
    _record(other, "", "x = 1\n", rnd=2)
    result = store.rounds_touched(SESSION)
    assert result["rounds"] == [
        {"round": 1, "files": 1, "changes": 2},
        {"round": 2, "files": 1, "changes": 1},
    ]


def test_rounds_touched_ignores_zero_round(workdir):
    target = workdir["target"]
    _record(target, "a = 1\n", "a = 2\n", rnd=0)
    assert store.rounds_touched(SESSION) == {"rounds": []}


def test_round_diff_aggregates_net_change(workdir):
    """一轮内多次修改只呈现一段净 diff（轮初→轮末），不是增量拼接。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n", rnd=1)
    _record(target, "a = 10\nb = 2\nc = 3\n", "a = 10\nb = 20\nc = 3\n", rnd=1)
    _record(target, "a = 10\nb = 20\nc = 3\n", "a = 10\nb = 20\nc = 30\n", rnd=2)
    result = store.round_diff(SESSION, 1)
    assert result["round"] == 1
    assert len(result["files"]) == 1
    entry = result["files"][0]
    assert entry["action"] == "update"
    assert entry["from_v"] == 0 and entry["to_v"] == 2
    assert entry["versions"] == [1, 2]
    assert "-a = 1" in entry["diff"] and "+a = 10" in entry["diff"]
    assert "-b = 2" in entry["diff"] and "+b = 20" in entry["diff"]
    assert "c = 30" not in entry["diff"]
    assert entry["lines_added"] == 2 and entry["lines_removed"] == 2
    assert result["stats"] == {"files": 1, "added": 2, "removed": 2}


def test_round_diff_new_file_starts_empty(workdir):
    other = workdir["target"].parent / "other.py"
    _record(other, "", "x = 1\n", rnd=2)
    result = store.round_diff(SESSION, 2)
    assert len(result["files"]) == 1
    entry = result["files"][0]
    assert entry["action"] == "add"
    assert entry["from_v"] == 0  # 空基线（v0）为起点
    assert "+x = 1" in entry["diff"]


def test_round_diff_empty_round(workdir):
    target = workdir["target"]
    _record(target, "a = 1\n", "a = 2\n", rnd=1)
    result = store.round_diff(SESSION, 5)
    assert result["round"] == 5
    assert result["files"] == []
    assert result["stats"] == {"files": 0, "added": 0, "removed": 0}


def test_round_diff_invalid_round(workdir):
    import pytest as _pytest
    for bad in (0, -1, "x", None):
        with _pytest.raises(ValueError):
            store.round_diff(SESSION, bad)


def test_round_diff_net_unchanged_kept(workdir):
    """轮内改完又改回去：条目保留（与 rounds_touched 口径一致），标 unchanged。"""
    target = workdir["target"]
    _record(target, "a = 1\n", "a = 2\n", rnd=1)
    _record(target, "a = 2\n", "a = 1\n", rnd=1)
    result = store.round_diff(SESSION, 1)
    assert len(result["files"]) == 1
    assert result["files"][0]["diff_skipped"] == "unchanged"
    assert store.rounds_touched(SESSION)["rounds"] == [
        {"round": 1, "files": 1, "changes": 2}]


def test_round_diff_multi_file_sorted_and_stats(workdir):
    b_file = workdir["target"].parent / "b.py"
    a_file = workdir["target"].parent / "a.py"
    _record(b_file, "", "b = 1\n", rnd=1)
    _record(a_file, "", "a = 1\na = 2\n", rnd=1)
    result = store.round_diff(SESSION, 1)
    assert [item["display_path"] for item in result["files"]] == sorted(
        item["display_path"] for item in result["files"])
    assert result["stats"] == {"files": 2, "added": 3, "removed": 0}


def _resync_versions(workdir, target=None):
    target = target or workdir["target"]
    meta = store._load_meta(SESSION, store.file_key(str(target)))
    return meta.get("versions") or []


def test_resync_noop_when_unchanged(workdir):
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    out = store.resync_external_changes(SESSION)
    assert out["recorded"] == []
    assert len(_resync_versions(workdir)) == 2
    out = store.resync_external_changes(SESSION)
    assert out["recorded"] == []
    assert len(_resync_versions(workdir)) == 2


def test_save_meta_refreshes_disk_stat(workdir):
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    meta = store._load_meta(SESSION, store.file_key(str(target)))
    stat = meta.get("disk_stat") or {}
    assert stat.get("size") == target.stat().st_size
    assert stat.get("mtime_ns") == target.stat().st_mtime_ns


def test_resync_records_terminal_edit(workdir):
    import time as _time

    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    _time.sleep(0.02)
    target.write_bytes(b"a = 10\nb = 20\nc = 3\n")
    out = store.resync_external_changes(SESSION)
    assert len(out["recorded"]) == 1
    versions = _resync_versions(workdir)
    assert len(versions) == 3
    assert versions[-1]["role"] == "external"
    # 无 JSONL 测试环境：回退链上最大轮次
    assert versions[-1]["round"] == 1
    content = store.read_content(SESSION, store.file_key(str(target)))
    assert content["content"] == "a = 10\nb = 20\nc = 3\n"
    # 再次扫描无重复记录
    out = store.resync_external_changes(SESSION)
    assert out["recorded"] == []
    assert len(_resync_versions(workdir)) == 3


def test_resync_heals_preexisting_divergence(workdir):
    import time as _time

    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    # 模拟旧链（无 disk_stat）+ 磁盘已分叉：绕开 _save_meta 直接写 meta
    meta = store._load_meta(SESSION, store.file_key(str(target)))
    meta.pop("disk_stat", None)
    store._atomic_write_json(
        store._meta_path(meta["session_id"], meta["key"]),
        {k: v for k, v in meta.items() if k != "session_id"})
    _time.sleep(0.02)
    target.write_text("a = 10\nb = 99\nc = 3\n", encoding="utf-8")
    out = store.resync_external_changes(SESSION)
    assert len(out["recorded"]) == 1
    assert _resync_versions(workdir)[-1]["role"] == "external"


def test_resync_records_deletion(workdir):
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    target.unlink()
    out = store.resync_external_changes(SESSION)
    assert len(out["recorded"]) == 1
    latest = _resync_versions(workdir)[-1]
    assert latest["role"] == "external"
    assert latest["exists"] is False
    # 再次扫描不重复记录删除
    out = store.resync_external_changes(SESSION)
    assert out["recorded"] == []


def test_resync_skips_undecodable(workdir):
    import time as _time

    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    _time.sleep(0.02)
    target.write_bytes(b"\xff\xfe\x00invalid-binary-\xff" * 100)
    out = store.resync_external_changes(SESSION)
    assert out["recorded"] == []
    assert len(_resync_versions(workdir)) == 2


def test_executor_hook_notes_terminal_edit(workdir, monkeypatch):
    from factory.agent_runtime import builtin_tools as bt

    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    code = (
        "import io\n"
        "p = r'" + str(target).replace("\\", "\\\\") + "'\n"
        "io.open(p, 'w', encoding='utf-8').write('a = 7\\nb = 2\\nc = 3\\n')\n"
        "print('wrote')\n"
    )
    result = bt.try_execute_builtin_command_tool("run_command", {
        "command": "python -c \"" + code.replace('"', '\\"') + "\"",
        "shell": "cmd", "work_dir": str(workdir["root"]),
        "timeout_seconds": 60, "_session_id": SESSION,
    })
    assert "wrote" in result.get("output", "")
    assert "文件跟踪" in result.get("message", "")
    assert _resync_versions(workdir)[-1]["role"] == "external"


def test_resync_attributes_round_by_mtime(workdir):
    import datetime as _dt
    import json as _json
    import time as _time

    from memory.storage_layout import files_path

    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n", rnd=1)
    # 伪造两轮 JSONL：round1 早已结束，round2 正在进行
    session_dir = Path(files_path(store.HISTORY_DIFF_ROOT.parent, SESSION)).parent
    session_dir.mkdir(parents=True, exist_ok=True)
    now = _dt.datetime.now()
    rows = [
        {"event": "chat_round",
         "started_at": (now - _dt.timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
         "ended_at": (now - _dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")},
        {"event": "chat_round",
         "started_at": (now - _dt.timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")},
    ]
    (session_dir / f"{SESSION}_chat.jsonl").write_text(
        "\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    # 当前改动 → round 2（live 轮）
    _time.sleep(0.02)
    target.write_text("a = 10\nb = 20\nc = 3\n", encoding="utf-8")
    out = store.resync_external_changes(SESSION)
    assert len(out["recorded"]) == 1
    meta = store._load_meta(SESSION, store.file_key(str(target)))
    assert meta["versions"][-1]["round"] == 2
    # 回拨 mtime 到 round1 窗口内的旧分叉 → round 1（历史治愈归位）
    _time.sleep(0.02)
    target.write_text("a = 10\nb = 30\nc = 3\n", encoding="utf-8")
    old_ts = (now - _dt.timedelta(hours=1, minutes=30)).timestamp()
    os.utime(target, (old_ts, old_ts))
    meta["disk_stat"] = {"mtime_ns": 1, "size": 1}  # 强制失配以触发内容比对
    store._atomic_write_json(
        store._meta_path(meta["session_id"], meta["key"]),
        {k: v for k, v in meta.items() if k != "session_id"})
    out = store.resync_external_changes(SESSION)
    assert len(out["recorded"]) == 1
    meta = store._load_meta(SESSION, store.file_key(str(target)))
    assert meta["versions"][-1]["round"] == 1


def _write_chat_jsonl(workdir, rounds):
    """伪造 chat.jsonl：rounds=[(started_dt|None, ended_dt|None), ...]，序位即轮次号。"""
    import datetime as _dt
    import json as _json

    from memory.storage_layout import files_path

    session_dir = Path(files_path(store.HISTORY_DIFF_ROOT.parent, SESSION)).parent
    session_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for started, ended in rounds:
        row = {"event": "chat_round"}
        if started is not None:
            row["started_at"] = started.strftime("%Y-%m-%d %H:%M:%S")
        if ended is not None:
            row["ended_at"] = ended.strftime("%Y-%m-%d %H:%M:%S")
        rows.append(row)
    (session_dir / f"{SESSION}_chat.jsonl").write_text(
        "\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_resync_live_edit_after_last_end_goes_live(workdir):
    """live 期间新改动（mtime 晚于全部已落盘轮次结束）归 live 轮，不误归上一轮。"""
    import datetime as _dt
    import time as _time

    target = workdir["target"]
    _record(target, "a = 1\n", "a = 2\n", rnd=1)
    now = _dt.datetime.now()
    _write_chat_jsonl(workdir, [
        (now - _dt.timedelta(hours=2), now - _dt.timedelta(hours=1, minutes=30)),
        (now - _dt.timedelta(hours=1), now - _dt.timedelta(minutes=30)),
    ])
    _time.sleep(0.02)
    target.write_text("a = 3\n", encoding="utf-8")
    out = store.resync_external_changes(SESSION)
    assert len(out["recorded"]) == 1
    assert _resync_versions(workdir)[-1]["round"] == 3


def test_resync_honors_injected_live_round_for_regen(workdir):
    """原地重发 live 轮 < 落盘数+1 时注入轮次优先（mtime 晚于末轮结束也归注入轮）。"""
    import datetime as _dt
    import time as _time

    target = workdir["target"]
    _record(target, "a = 1\n", "a = 2\n", rnd=1)
    now = _dt.datetime.now()
    _write_chat_jsonl(workdir, [
        (now - _dt.timedelta(hours=2), now - _dt.timedelta(hours=1, minutes=30)),
        (now - _dt.timedelta(hours=1), now - _dt.timedelta(minutes=30)),
    ])
    _time.sleep(0.02)
    target.write_text("a = 3\n", encoding="utf-8")
    out = store.resync_external_changes(SESSION, live_round=2)
    assert len(out["recorded"]) == 1
    assert _resync_versions(workdir)[-1]["round"] == 2


def test_resync_ignores_invalid_injected_round(workdir):
    """非法注入轮次（0/负数/非数字/None）回退“落盘数+1”，不抛错不误归。"""
    import datetime as _dt
    import time as _time

    target = workdir["target"]
    _record(target, "a = 1\n", "a = 2\n", rnd=1)
    now = _dt.datetime.now()
    _write_chat_jsonl(workdir, [
        (now - _dt.timedelta(hours=2), now - _dt.timedelta(hours=1, minutes=30)),
        (now - _dt.timedelta(hours=1), now - _dt.timedelta(minutes=30)),
    ])
    for bad in (0, -1, "x", None):
        _time.sleep(0.02)
        target.write_text(f"a = {bad}\n", encoding="utf-8")
        out = store.resync_external_changes(SESSION, live_round=bad)
        assert len(out["recorded"]) == 1
        assert _resync_versions(workdir)[-1]["round"] == 3


def test_resync_mtime_inside_landed_span_stays_put(workdir):
    """mtime 落在已落盘轮次 [开始,结束] 内归该轮（历史分叉归位），注入 live 也不抢。"""
    import datetime as _dt
    import time as _time

    target = workdir["target"]
    _record(target, "a = 1\n", "a = 2\n", rnd=1)
    now = _dt.datetime.now()
    _write_chat_jsonl(workdir, [
        (now - _dt.timedelta(hours=2), now - _dt.timedelta(hours=1, minutes=30)),
        (now - _dt.timedelta(hours=1), now - _dt.timedelta(minutes=30)),
    ])
    _time.sleep(0.02)
    target.write_text("a = 9\n", encoding="utf-8")
    old_ts = (now - _dt.timedelta(hours=1, minutes=45)).timestamp()
    os.utime(target, (old_ts, old_ts))
    out = store.resync_external_changes(SESSION, live_round=9)
    assert len(out["recorded"]) == 1
    assert _resync_versions(workdir)[-1]["round"] == 1


def test_executor_hook_flags_resync_and_passes_round(workdir):
    """执行器挂点：_round_number 透传给 resync，且结果带 _file_history_resync 信号。"""
    from factory.agent_runtime import builtin_tools as bt

    target = workdir["target"]
    _record(target, "a = 1\n", "a = 2\n", rnd=1)
    code = (
        "import io\n"
        "p = r'" + str(target).replace("\\", "\\\\") + "'\n"
        "io.open(p, 'w', encoding='utf-8').write('a = 7\\n')\n"
        "print('wrote')\n"
    )
    result = bt.try_execute_builtin_command_tool("run_command", {
        "command": "python -c \"" + code.replace('"', '\\"') + "\"",
        "shell": "cmd", "work_dir": str(workdir["root"]),
        "timeout_seconds": 60, "_session_id": SESSION, "_round_number": 7,
    })
    assert "wrote" in result.get("output", "")
    assert result.get("_file_history_resync") == {"recorded": 1}
    # 无 JSONL 测试环境：注入轮次即 live 轮
    assert _resync_versions(workdir)[-1]["round"] == 7


def test_rounds_index_maintained_and_matches_legacy_scan(workdir):
    """轮次索引随写入增量维护；索引路径与全量扫描同口径。"""
    proj = workdir["target"].parent
    a_file, b_file = proj / "a.py", proj / "b.py"
    _record(a_file, "", "a = 1\n", rnd=1)
    _record(b_file, "", "b = 1\n", rnd=1)
    _record(a_file, "a = 1\n", "a = 2\n", rnd=2)
    root = store._root_dir(SESSION)
    index_path = root / "rounds.json"
    assert index_path.exists(), "写入后应生成轮次索引"
    data = json.loads(index_path.read_text(encoding="utf-8"))
    assert data.get("complete") is True
    by_key = data["by_key"]
    assert len(by_key) == 2
    assert by_key[store.file_key(str(a_file))] == {"1": 1, "2": 1}
    assert by_key[store.file_key(str(b_file))] == {"1": 1}
    # 索引路径结果
    indexed = store.rounds_touched(SESSION)
    assert indexed["rounds"] == [
        {"round": 1, "files": 2, "changes": 2},
        {"round": 2, "files": 1, "changes": 1},
    ]
    # 删掉索引回退全量扫描：结果一致
    index_path.unlink()
    assert store._rounds_index(SESSION) is None
    assert store.rounds_touched(SESSION) == indexed
    # 下次写入自动重建完整索引
    _record(b_file, "b = 1\n", "b = 2\n", rnd=2)
    rebuilt = json.loads(index_path.read_text(encoding="utf-8"))
    assert rebuilt.get("complete") is True
    assert rebuilt["by_key"][store.file_key(str(a_file))] == {"1": 1, "2": 1}
    assert rebuilt["by_key"][store.file_key(str(b_file))] == {"1": 1, "2": 1}


def test_round_diff_cache_hit_and_invalidation(workdir):
    """round_diff 结果缓存：重复命中同一对象；追加/删除失配重算。"""
    proj = workdir["target"].parent
    a_file, b_file = proj / "a.py", proj / "b.py"
    _record(a_file, "", "a = 1\n", rnd=1)
    _record(b_file, "", "b = 1\n", rnd=1)
    first = store.round_diff(SESSION, 1)
    assert first["stats"]["files"] == 2
    second = store.round_diff(SESSION, 1)
    assert second is first, "无变更重复读应命中内存缓存"
    # 同轮追加改动：计数变化 → 重算且内容更新
    _record(a_file, "a = 1\n", "a = 1\na = 2\n", rnd=1)
    third = store.round_diff(SESSION, 1)
    assert third is not first
    assert third["stats"] == {"files": 2, "added": 3, "removed": 0}
    assert store.round_diff(SESSION, 1) is third
    # 删除文件链：索引同步清理，缓存失配
    assert store.delete_file_history(SESSION, store.file_key(str(b_file))) is True
    data = json.loads((store._root_dir(SESSION) / "rounds.json").read_text(encoding="utf-8"))
    assert store.file_key(str(b_file)) not in data["by_key"]
    fourth = store.round_diff(SESSION, 1)
    assert fourth is not third
    assert [f["display_path"] for f in fourth["files"]] == [str(a_file)]


def test_round_diff_legacy_fallback_without_index(workdir):
    """无索引老会话：回退全量扫描，结果与索引路径一致。"""
    proj = workdir["target"].parent
    a_file = proj / "a.py"
    _record(a_file, "", "a = 1\n", rnd=1)
    _record(a_file, "a = 1\n", "a = 2\n", rnd=1)
    indexed = store.round_diff(SESSION, 1)
    (store._root_dir(SESSION) / "rounds.json").unlink()
    legacy = store.round_diff(SESSION, 1)
    assert legacy == indexed


def test_diff_stats_truncated_counts_full_lines(workdir):
    """_diff_stats 截断只影响文本：+N/-M 统计走完全部行，不再少计。"""
    old = "".join("old-%04d data\n" % i for i in range(3000))
    new = "".join("new-%04d data\n" % i for i in range(3000))
    info = store._diff_stats(old, new, "big.py")
    assert info["diff_truncated"] is True
    assert len(info["diff"]) <= 20000 + 200, "截断文本受上限约束"
    assert info["lines_added"] == 3000 and info["lines_removed"] == 3000
    assert info["diff_skipped"] == ""


# ---------------- 净变化口径（transient 剔除 / 加载前后数字一致 / 内容基缓存） ----------------

def _delete_in_round(target: Path, old: str, rnd: int = 1):
    """模拟本轮删除已跟踪文件（模型终端删除后 resync 补记等价路径）。"""
    target.unlink(missing_ok=True)
    return store.record_change(
        SESSION, path=str(target), display_path=str(target),
        old_text=old, new_text="", tool="edit_file", round_number=rnd,
        old_exists=True, new_exists=False,
    )


def test_round_diff_transient_create_then_delete_excluded(workdir):
    """本轮新建又删除的临时文件：从 round_diff 与 rounds_touched 双双剔除，
    加载前头部文件数 == 加载后实际文件数（不再 3→1 跳变）。"""
    proj = workdir["target"].parent
    keep = proj / "keep.py"
    tmp1, tmp2 = proj / "tmp1.py", proj / "tmp2.py"
    _record(keep, "", "keep = 1\n", rnd=1)
    _record(tmp1, "", "tmp1 = 1\n", rnd=1)
    _record(tmp2, "", "tmp2 = 1\n", rnd=1)
    _delete_in_round(tmp1, "tmp1 = 1\n", rnd=1)
    _delete_in_round(tmp2, "tmp2 = 1\n", rnd=1)
    result = store.round_diff(SESSION, 1)
    assert [f["display_path"] for f in result["files"]] == [str(keep)]
    assert result["stats"]["files"] == 1
    assert result["files"][0]["action"] == "add"
    touched = store.rounds_touched(SESSION)["rounds"]
    assert [r["files"] for r in touched] == [1], "索引同样剔除 transient，与 diff 一致"


def test_round_diff_preexisting_delete_kept_as_delete(workdir):
    """本轮删除的是本轮之前就存在的文件：净删除，必须保留并标 delete（非 transient）。"""
    target = workdir["target"]  # 基线内容 a=1/b=2/c=3，本轮首触即删除
    _delete_in_round(target, "a = 1\nb = 2\nc = 3\n", rnd=1)
    result = store.round_diff(SESSION, 1)
    assert result["stats"]["files"] == 1
    assert result["files"][0]["action"] == "delete"
    assert result["files"][0]["lines_removed"] == 3
    assert store.rounds_touched(SESSION)["rounds"][0]["files"] == 1


def test_round_diff_unchanged_fast_path_no_snapshot_read(workdir):
    """改回型文件走 hash 快速通道：保留 unchanged 条目，且不读快照、不跑 difflib。"""
    target = workdir["target"]
    _record(target, "a = 1\nb = 2\nc = 3\n", "a = 99\nb = 2\nc = 3\n", rnd=1)
    _record(target, "a = 99\nb = 2\nc = 3\n", "a = 1\nb = 2\nc = 3\n", rnd=1)
    read_calls = []
    orig_read = store._read_version
    orig_diff = store._diff_stats
    store._read_version = lambda *a, **k: read_calls.append(1) or orig_read(*a, **k)
    diff_calls = []
    store._diff_stats = lambda *a, **k: diff_calls.append(1) or orig_diff(*a, **k)
    try:
        store._round_diff_cache.clear()
        result = store.round_diff(SESSION, 1)
    finally:
        store._read_version = orig_read
        store._diff_stats = orig_diff
    assert result["files"][0]["diff_skipped"] == "unchanged"
    assert result["files"][0]["lines_added"] == 0 and result["files"][0]["lines_removed"] == 0
    assert not read_calls, "unchanged 快速通道不应读任何快照"
    assert not diff_calls, "unchanged 快速通道不应跑 difflib"


def test_round_diff_cache_survives_disk_stat_touch(workdir):
    """disk_stat 触碰（终端命令后外部补记扫描，只刷 mtime 不改版本）不应误失效缓存。"""
    import os
    proj = workdir["target"].parent
    a_file = proj / "a.py"
    _record(a_file, "", "a = 1\n", rnd=1)
    first = store.round_diff(SESSION, 1)
    # 触碰 meta mtime（不改版本内容）——旧实现会因此整轮重算
    key = store.file_key(str(a_file))
    meta_path = store._root_dir(SESSION) / key / "meta.json"
    st = meta_path.stat()
    os.utime(meta_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    second = store.round_diff(SESSION, 1)
    assert second is first, "内容基指纹：仅 mtime 变化应仍命中缓存"
    # 真实追加版本 → 必失配重算
    _record(a_file, "a = 1\n", "a = 1\na = 2\n", rnd=1)
    third = store.round_diff(SESSION, 1)
    assert third is not first


def test_rounds_index_version_upgrade_rebuilds(workdir):
    """旧口径 rounds.json（无 version 字段）首次读取即失效重建，剔除 transient。"""
    proj = workdir["target"].parent
    keep, tmp = proj / "keep.py", proj / "tmp.py"
    _record(keep, "", "keep = 1\n", rnd=1)
    _record(tmp, "", "tmp = 1\n", rnd=1)
    _delete_in_round(tmp, "tmp = 1\n", rnd=1)
    # 人为回退成旧口径索引（删掉 version 字段，by_key 含 transient 文件）
    rounds_path = store._root_dir(SESSION) / "rounds.json"
    data = json.loads(rounds_path.read_text(encoding="utf-8"))
    data.pop("version", None)
    data["by_key"][store.file_key(str(tmp))] = {"1": 2}  # 旧口径会保留临时文件
    rounds_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    store._round_diff_cache.clear()
    result = store.round_diff(SESSION, 1)
    assert [f["display_path"] for f in result["files"]] == [str(keep)]
    rebuilt = json.loads(rounds_path.read_text(encoding="utf-8"))
    assert rebuilt.get("version") == store._ROUNDS_INDEX_VERSION
    assert store.file_key(str(tmp)) not in rebuilt["by_key"]


def test_round_span_single_pass_matches_legacy_semantics():
    """_round_span 单遍定位与旧双推导语义等价（含 v0 基线恒候选、baseline 角色排除）。"""
    versions = [
        {"v": 0, "round": 1, "role": "baseline", "hash": "h0"},
        {"v": 1, "round": 1, "role": "tool", "hash": "h1"},
        {"v": 2, "round": 1, "role": "tool", "hash": "h2"},
        {"v": 3, "round": 2, "role": "tool", "hash": "h3"},
        {"v": 4, "round": 3, "role": "baseline", "hash": "h4"},
        {"v": 5, "round": 3, "role": "tool", "hash": "h5"},
    ]
    start, in_round = store._round_span(versions, 1)
    assert start["v"] == 0  # v0 恒纳入起点候选
    assert [v["v"] for v in in_round] == [1, 2]
    start, in_round = store._round_span(versions, 2)
    assert start["v"] == 2
    assert [v["v"] for v in in_round] == [3]
    start, in_round = store._round_span(versions, 3)
    assert start["v"] == 3
    assert [v["v"] for v in in_round] == [5]  # baseline 角色排除
    start, in_round = store._round_span(versions, 9)
    assert start["v"] == 5 and in_round == []


def test_round_file_entry_matches_round_file_diff(workdir):
    """拆分后的定位+计算组合与旧 _round_file_diff 结果一致。"""
    target = workdir["target"]
    _record(target, "a = 1\n", "a = 10\n", rnd=1)
    _record(target, "a = 10\n", "a = 10\nb = 2\n", rnd=2)
    key = store.file_key(str(target))
    meta = store._load_meta(SESSION, key)
    for wanted in (1, 2):
        start_v, in_round = store._round_span(meta["versions"], wanted)
        assert in_round, f"round {wanted} 应有本轮版本"
        via_split = store._round_file_entry(meta, key, start_v, in_round[-1], in_round)
        via_legacy = store._round_file_diff(meta, key, wanted)
        assert via_split == via_legacy


def test_round_diff_cache_not_poisoned_by_later_write(workdir):
    """写入新版本后再次 round_diff 拿到新数据（旧缓存不污染；store 前指纹验证）。"""
    proj = workdir["target"].parent
    a_file = proj / "a.py"
    _record(a_file, "", "a = 1\n", rnd=1)
    first = store.round_diff(SESSION, 1)
    assert first["stats"]["added"] == 1
    _record(a_file, "a = 1\n", "a = 1\na = 2\n", rnd=1)
    second = store.round_diff(SESSION, 1)
    assert second["stats"]["added"] == 2
    assert second is not first
    # 无新写入时命中缓存（同一对象）
    third = store.round_diff(SESSION, 1)
    assert third is second


def test_round_diff_snapshot_missing_keeps_entry(workdir):
    """快照缺失/损坏不再静默丢条目：返回 missing 占位，保展开前后文件数一致。"""
    proj = workdir["target"].parent
    a_file = proj / "a.py"
    _record(a_file, "", "a = 1\n", rnd=1)
    key = store.file_key(str(a_file))
    # 删掉 v1 快照模拟缺失
    snap = store._root_dir(SESSION) / key / "g0" / "v001.txt"
    assert snap.exists()
    snap.unlink()
    store._round_diff_cache.clear()
    result = store.round_diff(SESSION, 1)
    assert len(result["files"]) == 1
    entry = result["files"][0]
    assert entry["diff_skipped"] == "missing"
    assert entry["to_v"] == 1
    assert result["stats"] == {"files": 1, "added": 0, "removed": 0}


def test_round_diff_stale_index_keeps_entry(workdir):
    """索引记了触碰但 meta 无本轮版本（索引脏）：占位保数量一致。"""
    proj = workdir["target"].parent
    a_file = proj / "a.py"
    _record(a_file, "", "a = 1\n", rnd=1)
    key = store.file_key(str(a_file))
    # 人为把 meta 版本改到第 2 轮，但索引仍记第 1 轮有触碰
    meta_path = store._root_dir(SESSION) / key / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for v in meta["versions"]:
        if v.get("round") == 1 and v.get("role") != "baseline":
            v["round"] = 2
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    store._round_diff_cache.clear()
    result = store.round_diff(SESSION, 1)
    assert len(result["files"]) == 1
    assert result["files"][0]["diff_skipped"] == "missing"
