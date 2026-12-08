"""子智能体接续（resume）：状态存储、恢复、回滚与命名空间。"""
import copy
import json

import pytest

from factory.agent_runtime import sub_agent as sub
from memory import sub_agent_store as store


@pytest.fixture
def isolated_history(tmp_path, monkeypatch):
    from memory import chat_memory
    monkeypatch.setattr(chat_memory, "HISTORY_ROOT", tmp_path / "history")
    return tmp_path


def _ctx(**kwargs):
    async def emit(payload):
        pass
    base = dict(agent_id="agent_abc12345", parent_agent_id="main", parent_tool_call_id="call_p1",
                parent_tool_index=0, agent_index=0, session_id="resume_ut", task="增量目标",
                initial_todo=None, tools=[], tool_servers={}, max_rounds=5, timeout_seconds=0,
                reply_max_chars=1000, emit_event=emit, stop_checker=lambda: False,
                parent_round_number=3)
    base.update(kwargs)
    return sub.SubAgentContext(**base)


def _saved_state(**kwargs):
    state = {
        "agent_id": "agent_abc12345", "session_id": "resume_ut", "status": "max_rounds",
        "created_at": "t0", "updated_at": "t1", "created_parent_round": 2, "saved_parent_round": 3,
        "invocation_count": 1,
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task1"},
            {"role": "assistant", "content": "working",
             "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "file content"},
        ],
        "todo": [{"id": "1", "content": "步骤", "status": "in_progress"}],
        "todo_touched": True,
        "rounds_total": 4, "active_seconds_total": 12.5,
        "usage_total": {"total_tokens": 100},
        "api_type": "chat-completions", "source_key": "key1",
        "responses_seen_ids": [], "active_provider_state": None,
        "task_media_references": ["media://old.png"],
        "read_media_injected_refs": ["media://old.png"],
        "file_reads": {"C:\\work\\a.py": "hash1"},
        "snapshots_by_round": {"2": {"saved_parent_round": 2, "messages": [{"role": "system", "content": "sys"}]}},
    }
    state.update(kwargs)
    return state


# ---------------------------------------------------------------------------
# 存储层
# ---------------------------------------------------------------------------

def test_save_load_roundtrip_and_missing(isolated_history):
    assert store.load_state("resume_ut", "agent_abc12345") is None
    path = store.save_state("resume_ut", "agent_abc12345", _saved_state())
    assert path.is_file()
    loaded = store.load_state("resume_ut", "agent_abc12345")
    assert loaded["invocation_count"] == 1
    assert loaded["todo"][0]["status"] == "in_progress"
    assert loaded["version"] == store.STATE_VERSION


def test_load_corrupt_and_bad_id(isolated_history):
    path = store.state_path("resume_ut", "agent_abc12345")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="损坏"):
        store.load_state("resume_ut", "agent_abc12345")
    with pytest.raises(ValueError, match="格式无效"):
        store.state_path("resume_ut", "../evil")
    assert store.normalize_agent_id("agent_abc12345")[0] == "agent_abc12345"
    assert store.normalize_agent_id("nope")[1] is not None
    assert store.normalize_agent_id("")[1] is not None


def test_strip_media_for_persist():
    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "header"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            {"type": "input_audio", "input_audio": {"data": "BBB"}},
        ], "_internal": True, "_media_injected_keys": ["media://a.png", None]},
        {"role": "assistant", "content": "ok"},
    ]
    cleaned, refs = store.strip_media_for_persist(messages)
    parts = cleaned[0]["content"]
    assert parts[0]["type"] == "text" and parts[0]["text"] == "header"
    assert parts[1] == {"type": "text", "text": "[媒体占位] 上次运行中读取的媒体内容已释放（media://a.png），需要查看时可用 read_media 重新读取该引用"}
    assert parts[2]["type"] == "text" and "已释放" in parts[2]["text"]
    assert cleaned[0]["_media_injected_keys"] == [None, None]
    assert refs == {"media://a.png"}
    assert cleaned[1] == {"role": "assistant", "content": "ok"}
    # 原消息不被污染
    assert messages[0]["content"][1]["type"] == "image_url"


def test_rollback_truncate(isolated_history):
    state = _saved_state(snapshots_by_round={
        "2": {"saved_parent_round": 2, "messages": [{"role": "system", "content": "s2"}]},
        "4": {"saved_parent_round": 4, "messages": [{"role": "system", "content": "s4"}]},
    }, saved_parent_round=4)
    store.save_state("resume_ut", "agent_abc12345", state)
    result = store.rollback_on_delete_rounds("resume_ut", 3, "truncate")
    assert result["restored"] == ["agent_abc12345"] and result["dropped_snapshots"] == 1
    restored = store.load_state("resume_ut", "agent_abc12345")
    assert restored["saved_parent_round"] == 2
    assert restored["messages"] == [{"role": "system", "content": "s2"}]
    assert list(restored["snapshots_by_round"]) == ["2"]


def test_rollback_truncate_deletes_agent_created_in_range(isolated_history):
    store.save_state("resume_ut", "agent_abc12345",
                     _saved_state(created_parent_round=5, saved_parent_round=5,
                                  snapshots_by_round={"5": {"saved_parent_round": 5}}))
    result = store.rollback_on_delete_rounds("resume_ut", 3, "truncate")
    assert result["deleted"] == ["agent_abc12345"]
    assert store.load_state("resume_ut", "agent_abc12345") is None


def test_rollback_single_shifts_and_restores(isolated_history):
    state = _saved_state(snapshots_by_round={
        "2": {"saved_parent_round": 2, "messages": "m2"},
        "3": {"saved_parent_round": 3, "messages": "m3"},
        "5": {"saved_parent_round": 5, "messages": "m5"},
    }, saved_parent_round=5)
    store.save_state("resume_ut", "agent_abc12345", state)
    result = store.rollback_on_delete_rounds("resume_ut", 3, "single")
    assert result["dropped_snapshots"] == 1 and result["restored"] == [] and result["deleted"] == []
    kept = store.load_state("resume_ut", "agent_abc12345")
    # 3 被丢弃，5 下移为 4；当前状态产生于 5（未命中），保持不动
    assert sorted(kept["snapshots_by_round"]) == ["2", "4"]
    assert kept["snapshots_by_round"]["4"]["messages"] == "m5"
    assert kept["saved_parent_round"] == 4


def test_rollback_single_current_from_deleted_round(isolated_history):
    state = _saved_state(snapshots_by_round={
        "2": {"saved_parent_round": 2, "messages": "m2"},
        "3": {"saved_parent_round": 3, "messages": "m3"},
    }, saved_parent_round=3)
    store.save_state("resume_ut", "agent_abc12345", state)
    result = store.rollback_on_delete_rounds("resume_ut", 3, "single")
    assert result["restored"] == ["agent_abc12345"]
    kept = store.load_state("resume_ut", "agent_abc12345")
    assert kept["messages"] == "m2" and kept["saved_parent_round"] == 2


# ---------------------------------------------------------------------------
# 恢复 / 落盘
# ---------------------------------------------------------------------------

def test_runner_restore_appends_task_and_keeps_todo():
    runner = sub.SubAgentRunner(_ctx(is_resume=True, resume_state=_saved_state()))
    assert runner.messages[0]["role"] == "system"
    assert runner.messages[-1] == {"role": "user", "content": "增量目标"}
    assert len(runner.messages) == 5  # 恢复 4 条 + 新 task（无新 todo，不注提示）
    assert runner.todo == [{"id": "1", "content": "步骤", "status": "in_progress"}]
    assert runner._todo_touched is True
    assert runner.rounds == 0 and runner._rounds_total_base == 4
    assert runner._resumed_invocation == 2 and runner._resumed_status == "max_rounds"
    assert "media://old.png" in runner.task_media_references
    assert runner.read_media_injected_refs == {"media://old.png"}


def test_runner_restore_rejects_state_without_system():
    bad = _saved_state(messages=[{"role": "user", "content": "x"}])
    with pytest.raises(ValueError, match="缺少系统提示"):
        sub.SubAgentRunner(_ctx(is_resume=True, resume_state=bad))


def test_runner_restore_new_todo_replaces_and_hints():
    state = _saved_state(messages=[
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "old hint", "_internal": True, "_todo_initial_hint": True},
        {"role": "user", "content": "task1"},
    ])
    new_todo = [{"id": "n", "content": "新计划", "status": "pending"}]
    runner = sub.SubAgentRunner(_ctx(is_resume=True, resume_state=state, initial_todo=new_todo))
    assert runner.todo == new_todo and runner._todo_touched is False
    hints = [m for m in runner.messages if isinstance(m, dict) and m.get("_todo_initial_hint")]
    assert len(hints) == 1 and "新计划" in str(hints[0].get("content"))
    assert runner.messages[-1] == {"role": "user", "content": "增量目标"}


def test_runner_restore_repairs_orphan_tool_calls():
    state = _saved_state(messages=[
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task1"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "orphan", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
    ])
    runner = sub.SubAgentRunner(_ctx(is_resume=True, resume_state=state))
    # 孤立 tool_calls 被配对修复（补占位结果或移除整条），且新 task 照常追加
    assert runner.messages[-1] == {"role": "user", "content": "增量目标"}
    for message in runner.messages:
        for call in (message.get("tool_calls") or []):
            paired = [m for m in runner.messages
                      if m.get("role") == "tool" and m.get("tool_call_id") == call.get("id")]
            assert paired, f"调用 {call.get('id')} 仍孤立"


def test_build_persisted_state_structure():
    runner = sub.SubAgentRunner(_ctx())
    runner.rounds = 2
    runner._status = "done"
    runner.messages.append({"role": "assistant", "content": "reply"})
    state = runner._build_persisted_state()
    assert state["agent_id"] == "agent_abc12345"
    assert state["status"] == "done" and state["invocation_count"] == 1
    assert state["rounds_total"] == 2 and state["saved_parent_round"] == 3
    assert state["snapshots_by_round"]["3"]["messages"] == state["messages"]
    assert "snapshots_by_round" not in state["snapshots_by_round"]["3"]
    assert isinstance(state["usage_total"], dict)


def test_build_persisted_state_merges_cumulative():
    runner = sub.SubAgentRunner(_ctx(is_resume=True, resume_state=_saved_state()))
    runner.rounds = 3
    runner._status = "timeout"
    state = runner._build_persisted_state()
    assert state["invocation_count"] == 2
    assert state["rounds_total"] == 7  # 基线 4 + 本次 3
    assert state["status"] == "timeout"
    assert state["created_parent_round"] == 2 and state["saved_parent_round"] == 3
    assert set(state["snapshots_by_round"]) == {"2", "3"}


def test_gate_protocol_state_same_source_keeps_chain():
    config = {"apiType": "chat-completions", "url": "u", "selected_provider_name": "p",
              "selected_model_id": "m", "apiKey": "k", "_custom_headers": None}
    from chat.protocols.responses_store import source_key
    key = source_key(config)
    runner = sub.SubAgentRunner(_ctx(
        is_resume=True,
        resume_state=_saved_state(source_key=key, api_type="chat-completions",
                                  active_provider_state={"record": "r1"},
                                  responses_seen_ids=["a", "b"])))
    runner._gate_resumed_protocol_state(config)
    assert runner._active_provider_state == {"record": "r1"}
    assert runner._responses_context is None  # chat-completions 不建 responses 上下文


def test_gate_protocol_state_changed_source_strips():
    runner = sub.SubAgentRunner(_ctx(
        is_resume=True,
        resume_state=_saved_state(
            source_key="old-key", api_type="chat-completions",
            active_provider_state={"record": "r1"},
            messages=[
                {"role": "system", "content": "sys"},
                {"role": "assistant", "content": "x", "provider_state": {"record": "r1"}},
                {"role": "user", "content": "task1"},
            ])))
    runner._gate_resumed_protocol_state({"apiType": "chat-completions", "url": "other"})
    assert runner._active_provider_state is None
    assert runner._restored_responses_seen_ids is None
    assert all("provider_state" not in m for m in runner.messages if isinstance(m, dict))


def test_restore_yields_to_permission_replay():
    runner = sub.SubAgentRunner(_ctx())
    assert len(runner.messages) == 2
    runner._permission_resume = {"messages": [{"role": "x"}], "rounds": 3, "seq": 9}
    runner._restore_persisted_state(_saved_state())
    # 同次调用重放优先：消息/计划不动（不追加 task），只补累计基线与接续计数
    assert len(runner.messages) == 2
    assert runner.messages[1] == {"role": "user", "content": "增量目标"}
    assert runner._rounds_total_base == 4
    assert runner._resumed_invocation == 2
    assert "media://old.png" in runner.task_media_references


def test_persist_skipped_while_suspended(isolated_history, monkeypatch):
    from types import SimpleNamespace
    from memory import permission_store

    runner = sub.SubAgentRunner(_ctx())
    runner.permission_runtime = SimpleNamespace(id="task-suspend-1")
    monkeypatch.setattr(permission_store, "task", lambda task_id: {"state": "suspended"})
    runner._persist_state()
    assert store.load_state("resume_ut", "agent_abc12345") is None
    monkeypatch.setattr(permission_store, "task", lambda task_id: {"state": "running"})
    runner._persist_state()
    assert store.load_state("resume_ut", "agent_abc12345") is not None


def test_result_footer_and_checkpoint_key():
    footer = sub.sub_agent_result_footer("agent_abc12345", "max_rounds", 5, 2)
    assert "[sub_agent_id=agent_abc12345 | status=max_rounds | rounds=5 | invocation=2]" in footer
    assert 'sub_agent(agent_id="agent_abc12345"' in footer
    key = sub._checkpoint_result_key(_ctx())
    assert key == "result:agent_abc12345:call_p1"
    assert sub._checkpoint_result_key(_ctx(parent_tool_call_id="call_p2")) != key


# ---------------------------------------------------------------------------
# sub_agent_list：接续发现通道
# ---------------------------------------------------------------------------

def _seed_list_state(session_id, agent_id, **kwargs):
    state = _saved_state(agent_id=agent_id, session_id=session_id)
    state.update(kwargs)
    store.save_state(session_id, agent_id, state)
    return state


def test_list_states_sorted_empty_and_corrupt(isolated_history):
    assert store.list_states("resume_list")["agents"] == []
    _seed_list_state("resume_list", "agent_00000001", updated_at="2026-01-01 00:00:00",
                     messages=[{"role": "system", "content": "s"},
                               {"role": "user", "content": "任务甲\n第二行"}])
    _seed_list_state("resume_list", "agent_00000002", updated_at="2026-01-02 00:00:00",
                     status="error",
                     messages=[{"role": "system", "content": "s"},
                               {"role": "user", "content": "任务乙"}],
                     todo=[{"id": "1", "content": "做甲", "status": "done"},
                           {"id": "2", "content": "做乙", "status": "in_progress"}])
    bad = store.state_path("resume_list", "agent_00000003")
    bad.write_text("{broken", encoding="utf-8")
    result = store.list_states("resume_list")
    assert result["total"] == 2 and result["skipped"] == 1 and result["truncated"] is False
    # 按更新时间倒序
    assert [item["agent_id"] for item in result["agents"]] == ["agent_00000002", "agent_00000001"]
    latest = result["agents"][0]
    assert latest["status"] == "error" and latest["task"] == "任务乙"
    assert latest["todo"] == "1/2 done; 待办: 做乙"
    assert result["agents"][1]["task"] == "任务甲"


def test_list_states_truncates(isolated_history):
    for index in range(3):
        _seed_list_state("resume_list", f"agent_1000000{index}")
    result = store.list_states("resume_list", limit=2)
    assert result["total"] == 3 and len(result["agents"]) == 2 and result["truncated"] is True


def test_execute_sub_agent_list_output(isolated_history):
    from factory.agent_runtime.builtin_tools import execute_sub_agent_list
    empty = execute_sub_agent_list("resume_list")
    assert empty["count"] == 0 and "没有可接续" in empty["hint"]
    _seed_list_state("resume_list", "agent_00000001")
    full = execute_sub_agent_list("resume_list")
    assert full["count"] == 1 and len(full["agents"]) == 1
    assert 'sub_agent(agent_id="' in full["hint"]


def test_list_bundled_with_sub_agent_and_builtin():
    from factory.agent_runtime import builtin_tools as bt
    tools, servers = bt.inject_builtin_tools([], {}, include_sub_agent=True)
    names = {t["function"]["name"] for t in tools}
    assert bt.SUB_AGENT_LIST_TOOL_NAME in names
    assert servers[bt.SUB_AGENT_LIST_TOOL_NAME] == bt.BUILTIN_TOOL_SERVER_KEY
    assert bt.is_builtin_tool(bt.SUB_AGENT_LIST_TOOL_NAME)
    tools, _servers = bt.inject_builtin_tools([], {})
    assert bt.SUB_AGENT_LIST_TOOL_NAME not in {t["function"]["name"] for t in tools}
    assert bt.SUB_AGENT_LIST_TOOL_NAME not in bt.SELECTABLE_BUILTIN_TOOL_NAMES


def test_list_excluded_from_child_whitelist():
    from factory.chat_factory import _build_sub_agent_contexts
    from factory.agent_runtime.builtin_tool_catalog import (
        SUB_AGENT_TOOL_DEFINITION, SUB_AGENT_LIST_TOOL_DEFINITION)
    contexts = _build_sub_agent_contexts(
        [(0, {"id": "call_1"}, "任务", None, None, None)],
        round_tools=[SUB_AGENT_TOOL_DEFINITION, SUB_AGENT_LIST_TOOL_DEFINITION],
        round_tool_servers={"sub_agent": "__builtin__", "sub_agent_list": "__builtin__"},
        session_id="resume_list", session_chat_memory=None, stream=None,
        stop_checker=lambda: False)
    assert contexts[0].agent_id.startswith("agent_")
    assert contexts[0].tools == [] and contexts[0].tool_servers == {}


# ---------------------------------------------------------------------------
# 端到端（mock 模型跑两轮：新建派发 → 接续派发）
# ---------------------------------------------------------------------------

def test_end_to_end_fresh_then_resume(isolated_history, monkeypatch):
    import asyncio

    config = {"apiType": "chat-completions", "maxInputTokens": 100000}
    monkeypatch.setattr(sub.SubAgentRunner, "_resolve_request_model_config", lambda self: (config, {}))
    monkeypatch.setattr(sub, "resolve_sub_agent_vision_enabled", lambda *args: False)

    async def stream(request=None, **kwargs):
        yield 'data: {"content":"本轮报告正文","finish_reason":"stop"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(sub.ChatLLM, "chat_completions", stream)
    emitted = []

    async def emit(payload):
        emitted.append(payload)

    def make_ctx(**kwargs):
        base = dict(agent_id="agent_e2e00001", parent_agent_id="main", parent_tool_call_id="call_1",
                    parent_tool_index=0, agent_index=0, session_id="resume_e2e", task="任务一",
                    initial_todo=None, tools=[], tool_servers={}, max_rounds=5, timeout_seconds=0,
                    reply_max_chars=4000, emit_event=emit, stop_checker=lambda: False,
                    parent_round_number=1)
        base.update(kwargs)
        return sub.SubAgentContext(**base)

    # 第一轮：新建派发
    out1 = asyncio.run(sub.run_sub_agent_batch([make_ctx()]))[0]
    assert "[sub_agent_id=agent_e2e00001 | status=done" in out1["result"]
    assert "invocation=1" in out1["result"]
    assert out1["_sub_agent"]["invocation"] == 1
    saved1 = store.load_state("resume_e2e", "agent_e2e00001")
    assert saved1 is not None and saved1["invocation_count"] == 1
    assert saved1["rounds_total"] == 1

    # 第二轮：接续派发（新调用 ID + 新 task + 新父轮次）
    saved = store.load_state("resume_e2e", "agent_e2e00001")
    out2 = asyncio.run(sub.run_sub_agent_batch([make_ctx(
        parent_tool_call_id="call_2", task="任务二", parent_round_number=2,
        is_resume=True, resume_state=saved)]))[0]
    assert "invocation=2" in out2["result"]
    assert out2["_sub_agent"]["invocation"] == 2
    assert out2["_sub_agent"]["resumed"] is True
    saved2 = store.load_state("resume_e2e", "agent_e2e00001")
    assert saved2["invocation_count"] == 2
    assert saved2["rounds_total"] == 2
    assert set(saved2["snapshots_by_round"]) == {"1", "2"}
    user_texts = [m.get("content") for m in saved2["messages"] if m.get("role") == "user"]
    assert "任务一" in user_texts and "任务二" in user_texts
    # start 事件带接续标识（前端徽标数据源）
    starts = [p for p in emitted if p.get("phase") == "start"]
    assert len(starts) == 2
    assert starts[1]["resumed"] is True and starts[1]["invocation"] == 2
