# coding: utf-8
"""全局文件历史库（docs/file_diff.md 全局库节）：双写镜像、删除迁移、导入保留字。"""
import json

import pytest

from memory import file_history as store


@pytest.fixture()
def workdir(tmp_path, monkeypatch):
    fake_history = tmp_path / "history"
    monkeypatch.setattr(store, "HISTORY_DIFF_ROOT", fake_history / "session_files")
    target = tmp_path / "proj" / "main.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8", newline="")
    return {"history": fake_history, "target": target}


SESSION = "pytest-global-a"
GLOBAL = store.GLOBAL_HISTORY_ID


def _record(sid, target, old, new, tool="edit_file", rnd=1):
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(new, encoding="utf-8", newline="")
    return store.record_change(
        sid, path=str(target), display_path=str(target),
        old_text=old, new_text=new, tool=tool, round_number=rnd)


def test_dual_write_mirrors_to_global_with_source(workdir):
    target = workdir["target"]
    _record(SESSION, target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n", rnd=3)
    key = store.file_key(str(target))
    sess_versions = store.versions_of(SESSION, key)
    glob_versions = store.versions_of(GLOBAL, key)
    assert [v["v"] for v in sess_versions] == [0, 1]
    assert [v["v"] for v in glob_versions] == [0, 1]
    # 全局版本 round 归零，真实来源记 source_*（编辑页轮次下拉自动隐藏）
    assert all(v["round"] == 0 for v in glob_versions)
    assert all(v["source_session"] == SESSION for v in glob_versions)
    assert [v["source_round"] for v in glob_versions] == [3, 3]
    assert all(v.get("source_session") is None for v in sess_versions)
    # 全局列表可见
    assert [f["key"] for f in store.list_files(GLOBAL)] == [key]


def test_unchanged_skip_mirrors_nothing(workdir):
    target = workdir["target"]
    _record(SESSION, target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    result = _record(SESSION, target, "a = 10\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n")
    assert result.get("skipped") == "unchanged"
    key = store.file_key(str(target))
    assert len(store.versions_of(GLOBAL, key)) == 2


def test_global_ops_read_and_write(workdir):
    target = workdir["target"]
    _record(SESSION, target, "a = 1\nb = 2\nc = 3\n", "a = 10\nb = 2\nc = 3\n", rnd=1)
    _record(SESSION, target, "a = 10\nb = 2\nc = 3\n", "a = 10\nb = 20\nc = 3\n", rnd=2)
    key = store.file_key(str(target))
    # 读：total_diff / full_view / content / change_diff 全走全局链
    total = store.total_diff(GLOBAL, key)
    assert total["current_v"] == 2 and total["lines_added"] == 2
    content = store.read_content(GLOBAL, key)
    assert "b = 20" in content["content"]
    assert content["source_session"] == SESSION
    # 写：回退到基线（磁盘同步改写）+ 保留封版
    store.rollback(GLOBAL, key, target="baseline")
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"
    assert store.versions_of(GLOBAL, key)[-1]["role"] == "rollback"
    store.keep(GLOBAL, key)
    assert store.list_files(GLOBAL)[0]["kept"] is True
    # 会话链不受全局写影响（下次会话写入走 external 自愈，不在此断言）
    assert len(store.versions_of(SESSION, key)) == 3


def test_global_skips_version_cap(workdir, monkeypatch):
    target = workdir["target"]
    monkeypatch.setattr(store, "_FILE_HISTORY_MAX_VERSIONS", 1)
    result = _record(SESSION, target, "a = 1\n", "a = 2\n")
    assert result.get("skipped") == "history_version_limit"
    # 全局直写不受 512（此处 mock 为 2）上限约束
    direct = store._record_change_to_scope(
        GLOBAL, path=str(target), display_path=str(target),
        old_text="a = 1\n", new_text="a = 2\n", tool="edit_file", round_number=0)
    assert direct.get("recorded") is True


def test_migrate_pre_launch_chain(workdir):
    """上线前老链（无镜像）：删除迁移按 hash 补齐，保留时间戳与来源。"""
    target = workdir["target"]
    # 绕过双写，直接写会话链模拟老数据
    store._record_change_to_scope(
        SESSION, path=str(target), display_path=str(target),
        old_text="a = 1\n", new_text="a = 2\n", tool="write_file", round_number=2)
    store._record_change_to_scope(
        SESSION, path=str(target), display_path=str(target),
        old_text="a = 2\n", new_text="a = 3\n", tool="edit_file", round_number=4)
    key = store.file_key(str(target))
    assert store.list_files(GLOBAL) == []
    summary = store.migrate_session_to_global(SESSION)
    assert summary["migrated_files"] == 1
    assert summary["migrated_versions"] == 3
    assert summary["errors"] == []
    versions = store.versions_of(GLOBAL, key)
    assert [(v["role"], v["source_session"], v["source_round"]) for v in versions] == [
        ("baseline", SESSION, 2), ("tool", SESSION, 2), ("tool", SESSION, 4)]
    # 幂等：再迁一次全按 hash 跳过
    again = store.migrate_session_to_global(SESSION)
    assert again["migrated_versions"] == 0
    assert again["skipped_dup"] == 3
    assert len(store.versions_of(GLOBAL, key)) == 3


def test_migrate_skips_dual_written(workdir):
    target = workdir["target"]
    _record(SESSION, target, "a = 1\n", "a = 2\n", rnd=1)
    summary = store.migrate_session_to_global(SESSION)
    assert summary["migrated_versions"] == 0
    assert summary["skipped_dup"] == 2


def test_delete_session_migrates_then_removes(workdir, monkeypatch):
    from memory import chat_memory as cm
    monkeypatch.setattr(cm, "HISTORY_ROOT", workdir["history"])
    sid = "pytest-global-del"
    target = workdir["target"]
    # 老链写法（绕过双写）：删除时迁移才有东西可搬
    store._record_change_to_scope(
        sid, path=str(target), display_path=str(target),
        old_text="a = 1\n", new_text="a = 2\n", tool="edit_file", round_number=1)
    # 造会话 jsonl（离线布局），使删除流程完整可跑
    chat_file = workdir["history"] / (sid + "_chat.jsonl")
    chat_file.write_text(json.dumps({"_meta": {"title": "t"}}) + "\n", encoding="utf-8")
    key = store.file_key(str(target))
    assert store._load_meta(sid, key) is not None
    result = cm.ChatMemoryManager._delete_session_data(sid)
    assert result["state"] == "succeed"
    assert not chat_file.exists()
    # 会话链随目录删除，全局链保留
    assert store._load_meta(sid, key) is None
    assert len(store.versions_of(GLOBAL, key)) == 2
    assert "全局库" in result.get("describe", "")
    assert result["file_migration"]["migrated_files"] == 1


def test_import_reserved_id_forced_rename(workdir, monkeypatch):
    from memory import chat_memory as cm
    monkeypatch.setattr(cm, "HISTORY_ROOT", workdir["history"])
    actual, _path, collision = cm._resolve_import_target(GLOBAL, overwrite=False)
    assert actual != GLOBAL
    assert collision is True
    actual2, _path2, collision2 = cm._resolve_import_target(GLOBAL, overwrite=True)
    assert actual2 != GLOBAL
    assert collision2 is True


def test_global_root_offline_layout(workdir):
    root = store._global_root_dir()
    assert root == workdir["history"] / "file_history"
    assert store._root_dir(GLOBAL) == root
    assert store._is_global_scope_id(GLOBAL)
    assert not store._is_global_scope_id("pytest-global-a")
