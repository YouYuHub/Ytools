"""sub_agent（子智能体）V1 测试。

覆盖：工具定义/注入、参数校验、round_store 事件校验与落盘、
chat_memory.add_sub_agent_event（JSONL + 检查点）、历史重建/压缩文本排除、
Runner 端到端（假 LLM 流）、父上下文隔离、停止传播、超时兜底、批量并发。
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from factory.agent_runtime import builtin_tools
from memory.chat_round_store import ChatRoundStore, _is_valid_event, _is_valid_sub_agent_event
from memory.chat_memory import ChatMemoryManager
from memory import chat_history_format


TEST_SESSION = "sub_agent_ut_session"


def _cleanup_files():
    from pathlib import Path
    import shutil
    root = Path(__file__).resolve().parents[1] / "history_files"
    for suffix in ("", ".pending"):
        try:
            (root / f"{TEST_SESSION}_chat.jsonl{suffix}").unlink()
        except OSError:
            pass
        # 侧车统一在 sidecars/ 子目录（与旧版同目录位置都清，防历史残留）
        try:
            (root / "sidecars" / f"{TEST_SESSION}_chat.jsonl{suffix}").unlink()
        except OSError:
            pass
    # 子智能体接续状态侧车（Runner 收尾落盘，离线口径按会话哈希分目录）
    try:
        from memory.sub_agent_store import state_dir
        shutil.rmtree(state_dir(TEST_SESSION), ignore_errors=True)
    except Exception:
        pass


def _make_sub_agent_event(phase: str = "start", **fields) -> dict:
    base = {
        "event": "sub_agent",
        "agent_id": "agent_abc12345",
        "parent_tool_call_id": "call_p1",
        "phase": phase,
    }
    base.update(fields)
    return base


# ---------------------------------------------------------------------------
# 工具定义 / 注入 / 参数校验
# ---------------------------------------------------------------------------

class SubAgentToolDefinitionTests(unittest.TestCase):
    def test_is_builtin_tool_covers_sub_agent(self):
        self.assertTrue(builtin_tools.is_builtin_tool("sub_agent"))
        self.assertIn("sub_agent", builtin_tools.SELECTABLE_BUILTIN_TOOL_NAMES)

    def test_inject_sub_agent(self):
        tools, servers = builtin_tools.inject_builtin_tools([], {}, include_sub_agent=True)
        names = {t["function"]["name"] for t in tools}
        self.assertIn("sub_agent", names)
        self.assertEqual(servers["sub_agent"], "__builtin__")

    def test_definition_has_task_required(self):
        params = builtin_tools.SUB_AGENT_TOOL_DEFINITION["function"]["parameters"]
        self.assertEqual(params["required"], ["task"])
        self.assertIn("task", params["properties"])
        self.assertIn("todo", params["properties"])

    def test_normalize_task_valid(self):
        task, err = builtin_tools.normalize_sub_agent_task("  分析目录  ")
        self.assertEqual(task, "分析目录")
        self.assertIsNone(err)

    def test_normalize_task_rejects_object(self):
        task, err = builtin_tools.normalize_sub_agent_task({"task": "调研 X"})
        self.assertIsNone(task)
        self.assertIn("字符串", err)

    def test_normalize_task_empty_rejected(self):
        task, err = builtin_tools.normalize_sub_agent_task("   ")
        self.assertIsNone(task)
        self.assertIn("task", err)

    def test_normalize_task_too_long_rejected(self):
        task, err = builtin_tools.normalize_sub_agent_task("x" * 20001)
        self.assertIsNone(task)
        self.assertIn("超长", err)


# ---------------------------------------------------------------------------
# chat_round_store：事件校验 + 记录
# ---------------------------------------------------------------------------

class RoundStoreSubAgentEventTests(unittest.TestCase):
    def _fresh_store(self) -> ChatRoundStore:
        store = ChatRoundStore("ut")
        store.record_message({"role": "user", "content": "hi"})
        return store

    def test_valid_events_recorded(self):
        store = self._fresh_store()
        self.assertTrue(store.record_sub_agent_event(_make_sub_agent_event("start", task="do")))
        self.assertTrue(store.record_sub_agent_event(_make_sub_agent_event(
            "model_call", seq=1, reasoning_content="r", content="c", tool_calls=[])))
        self.assertTrue(store.record_sub_agent_event(_make_sub_agent_event(
            "tool_result", tool_call_id="c1", tool_name="read_file", result="r")))
        self.assertTrue(store.record_sub_agent_event(_make_sub_agent_event(
            "todo", todos=[{"id": "1", "content": "a", "status": "pending"}])))
        self.assertTrue(store.record_sub_agent_event(_make_sub_agent_event(
            "notice", message="todo 计划仍有 1 项未完成，已提醒继续", retry_kind="todo_remind")))
        self.assertTrue(store.record_sub_agent_event(_make_sub_agent_event(
            "done", status="done", final_reply="ok")))
        phases = [e["phase"] for e in store.pending_round["events"] if e.get("event") == "sub_agent"]
        self.assertEqual(
            phases,
            ["start", "model_call", "tool_result", "todo", "notice", "done"],
        )

    def test_invalid_events_rejected(self):
        store = self._fresh_store()
        # agent_id 非法
        bad = _make_sub_agent_event("start", task="x")
        bad["agent_id"] = "call_123"
        self.assertFalse(store.record_sub_agent_event(bad))
        # delta 仅推流不落盘
        self.assertFalse(store.record_sub_agent_event(_make_sub_agent_event("delta", content_delta="x")))
        # 缺 task
        self.assertFalse(store.record_sub_agent_event(_make_sub_agent_event("start")))
        # done 缺 final_reply
        self.assertFalse(store.record_sub_agent_event(_make_sub_agent_event("done", status="done")))
        # 非法 status
        self.assertFalse(store.record_sub_agent_event(_make_sub_agent_event(
            "done", status="bogus", final_reply="x")))
        # heartbeat 仅推流不落盘
        self.assertFalse(store.record_sub_agent_event(_make_sub_agent_event("heartbeat")))
        # notice 缺 message / 空文案被拒
        self.assertFalse(store.record_sub_agent_event(_make_sub_agent_event("notice")))
        self.assertFalse(store.record_sub_agent_event(_make_sub_agent_event("notice", message="   ")))

    def test_no_pending_round_rejected(self):
        store = ChatRoundStore("ut")
        self.assertFalse(store.record_sub_agent_event(_make_sub_agent_event("start", task="x")))

    def test_generic_validator_routes_sub_agent(self):
        self.assertTrue(_is_valid_event(_make_sub_agent_event("start", task="x")))
        self.assertFalse(_is_valid_event({"event": "sub_agent", "phase": "start"}))


# ---------------------------------------------------------------------------
# chat_memory：JSONL 落盘 + 检查点快照
# ---------------------------------------------------------------------------

class ChatMemorySubAgentEventTests(unittest.TestCase):
    """add_sub_agent_event 落盘断言：JSONL 内 chat_round.events 聚合。"""

    def setUp(self):
        _cleanup_files()

    def tearDown(self):
        _cleanup_files()

    def test_events_persisted(self):
        asyncio.run(asyncio.wait_for(_test_memory_flow(), timeout=30))

        from pathlib import Path
        path = Path(__file__).resolve().parents[1] / "history_files" / f"{TEST_SESSION}_chat.jsonl"
        self.assertTrue(path.exists())
        rounds = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    rounds.append(json.loads(line))
        round_entries = [r for r in rounds if r.get("event") == "chat_round"]
        self.assertEqual(len(round_entries), 1)
        sub_events = [
            e for e in round_entries[0]["events"] if e.get("event") == "sub_agent"
        ]
        self.assertEqual(len(sub_events), 2)
        self.assertEqual(sub_events[0]["phase"], "start")
        self.assertIn("timestamp", sub_events[0])
        self.assertEqual(sub_events[1]["phase"], "done")
        self.assertEqual(sub_events[1]["final_reply"], "结论")


async def _test_memory_flow():
    manager = ChatMemoryManager(TEST_SESSION)
    # user 消息自动开启 chat_round；done 标记自动收尾
    await manager.add_chat_history({"role": "user", "content": "帮我调研"})
    ok = await manager.add_sub_agent_event(_make_sub_agent_event("start", task="t1"))
    assert ok == "记录成功", ok
    ok2 = await manager.add_sub_agent_event(_make_sub_agent_event(
        "done", status="done", final_reply="结论"))
    assert ok2 == "记录成功", ok2
    ok3 = await manager.add_sub_agent_event({"event": "sub_agent", "phase": "start"})
    assert ok3 != "记录成功", ok3
    await manager.add_chat_history({"role": "assistant", "content": "完成"})
    await manager.add_chat_history({"role": "assistant", "content": "", "done": "[DONE]"})


# ---------------------------------------------------------------------------
# 历史重建 / 压缩文本排除
# ---------------------------------------------------------------------------

class HistoryExclusionTests(unittest.TestCase):
    def _round_entry(self) -> dict:
        return {
            "event": "chat_round",
            "question": "调研任务",
            "events": [
                {"role": "assistant", "content": "我先派子任务", "tool_calls": [
                    {"id": "call_p1", "type": "function",
                     "function": {"name": "sub_agent", "arguments": "{\"task\": \"t1\"}"}},
                ]},
                _make_sub_agent_event("start", task="t1"),
                _make_sub_agent_event("model_call", seq=1, content="子任务思考正文"),
                _make_sub_agent_event("tool_start", tool_call_id="c9", tool_name="read_file", arguments="{}"),
                _make_sub_agent_event("tool_result", tool_call_id="c9", tool_name="read_file", result="子任务工具结果"),
                _make_sub_agent_event("done", status="done", final_reply="子任务最终回复"),
                {"role": "tool", "tool_call_id": "call_p1", "tool_name": "sub_agent",
                 "arguments": "{\"task\": \"t1\"}", "result": "子任务最终回复"},
                {"role": "assistant", "content": "子任务完成，结论如下"},
            ],
        }

    def test_context_messages_exclude_sub_agent_events(self):
        messages = chat_history_format.round_entry_to_context_messages(self._round_entry(), -1)
        rendered = json.dumps(messages, ensure_ascii=False)
        # 父级 assistant + tool 结果必须保留
        self.assertIn("我先派子任务", rendered)
        self.assertIn("sub_agent", rendered)
        self.assertIn("子任务最终回复", rendered)
        # 子任务轨迹绝不能出现
        self.assertNotIn("子任务思考正文", rendered)
        self.assertNotIn("agent_abc12345", rendered)

    def test_compaction_text_excludes_sub_agent_events(self):
        text = chat_history_format.round_entry_to_compaction_text(self._round_entry())
        self.assertIn("【用户问题】调研任务", text)
        self.assertIn("我先派子任务", text)
        self.assertIn("【工具结果：sub_agent】", text)
        # 子任务轨迹绝不能出现
        self.assertNotIn("子任务思考正文", text)
        self.assertNotIn("agent_abc12345", text)


# ---------------------------------------------------------------------------
# Runner 端到端（假 LLM 流）
# ---------------------------------------------------------------------------

def _fake_llm_script(script: list[list[str]]):
    """按调用次数返回脚本化 SSE 片段列表。"""
    state = {"n": 0, "requests": []}

    def fake_chat_completions(request=None, stream=None, stop_checker=None, model_config=None):
        state["n"] += 1
        state["requests"].append(request)
        chunks = script[min(state["n"], len(script)) - 1]

        async def gen():
            for chunk in chunks:
                yield chunk
        return gen()
    return fake_chat_completions, state


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


TOOL_CALL_CHUNKS = [
    _sse({"reasoning_content": "子任务思考"}),
    _sse({"tool_calls": [
        {"index": 0, "id": "call_c1", "type": "function",
         "function": {"name": "write_file", "arguments": "{\"path\""}},
    ]}),
    _sse({"tool_calls": [
        {"index": 0, "function": {"arguments": ": \"tmp/sub_ut.txt\", \"content\": \"hi\", \"mode\": \"overwrite\"}"}},
    ]}),
    _sse({"finish_reason": "tool_calls"}),
    "data: [DONE]\n\n",
]
FINAL_CHUNKS = [
    _sse({"reasoning_content": "收尾思考"}),
    _sse({"content": "子任务结论：已完成。"}),
    _sse({"finish_reason": "stop"}),
    "data: [DONE]\n\n",
]


def _make_context(**overrides) -> "object":
    from factory.agent_runtime.sub_agent import SubAgentContext, new_agent_id

    emitted: list[tuple[str, dict]] = []

    async def emit(payload):
        emitted.append((payload.get("phase"), payload))

    stop = {"flag": False}

    def stop_checker():
        return stop["flag"]

    ctx = SubAgentContext(
        agent_id=new_agent_id(),
        parent_agent_id="main",
        parent_tool_call_id="call_p1",
        parent_tool_index=0,
        agent_index=0,
        session_id=TEST_SESSION,
        task="写测试文件",
        initial_todo=[{"id": "1", "content": "写文件", "status": "pending"}],
        tools=[{"type": "function", "function": {"name": "write_file", "parameters": {}}}],
        tool_servers={"write_file": "__builtin__"},
        max_rounds=5,
        timeout_seconds=0,
        reply_max_chars=1000,
        emit_event=emit,
        stop_checker=stop_checker,
    )
    return ctx, emitted, stop


class SubAgentTodoLoopTests(unittest.TestCase):
    def _run(self, script, **limits):
        from factory.agent_runtime.sub_agent import SubAgentRunner
        from chat.chat_llm import ChatLLM
        from copy import deepcopy

        fake, state = _fake_llm_script(script)
        captured = []

        def wrapped(*args, **kwargs):
            captured.append(deepcopy(kwargs.get("request") or args[0]))
            assert len(captured) <= len(script), "子任务仍在空转"
            return fake(*args, **kwargs)

        ctx, emitted = _make_retry_context(initial_todo=[])
        ctx.max_rounds = 0  # 保护不能依赖用户配置的任务轮次上限
        with mock.patch.object(ChatLLM, "chat_completions", wrapped), _retry_limits_patch(**limits):
            runner = SubAgentRunner(ctx)
            result = asyncio.run(runner.run())
        return runner, result, captured, emitted

    @staticmethod
    def _todo(seq, content="实际工作", status="pending"):
        return [_sse({"tool_calls": [{"index": 0, "id": f"t{seq}", "type": "function",
                 "function": {"name": "todo_write", "arguments": json.dumps({"todos": [
                     {"id": str(seq), "content": content, "status": status}
                 ]}, ensure_ascii=False)}}]}),
                _sse({"finish_reason": "tool_calls"}), "data: [DONE]\n\n"]

    def test_repeated_plan_is_hidden_and_final_report_not_reminded(self):
        runner, result, requests, events = self._run([
            self._todo(1), self._todo(2), self._todo(3), FINAL_CHUNKS,
        ])
        self.assertEqual(result.status, "done")
        self.assertEqual(len(requests), 4)
        self.assertNotIn("todo_write", [t["function"]["name"] for t in requests[-1].tools or []])
        self.assertEqual(runner.todo[0]["id"], "1")
        self.assertEqual(len([e for phase, e in events if phase == "todo"]), 1)
        self.assertEqual(runner._todo_remind_used, 0)

    def test_stubborn_rewritten_plans_stop_with_progress_report(self):
        runner, result, requests, events = self._run([
            self._todo(i, content=f"任务{i}") for i in range(1, 7)
        ])
        self.assertEqual(len(requests), 5)
        self.assertEqual(result.status, "error")
        self.assertIn("已终止本次空转", result.final_reply)
        self.assertEqual(runner.todo[0]["content"], "任务3")
        results = [e for phase, e in events if phase == "tool_result"]
        self.assertEqual(len(results), 5)
        self.assertIn("TODO_LOOP_GUARD", results[-1]["result"])

    def test_plan_updates_do_not_refresh_reminder_quota(self):
        runner, result, requests, events = self._run([
            self._todo(1), FINAL_CHUNKS, self._todo(2), FINAL_CHUNKS,
        ], todo_remind_max=1)
        self.assertEqual(result.status, "done")
        self.assertEqual(len(requests), 4)
        self.assertEqual(runner._todo_remind_used, 1)


class SubAgentRunnerTests(unittest.TestCase):
    def setUp(self):
        _cleanup_files()
        self._original_chat_completions = None
        from chat.chat_llm import ChatLLM
        self._original_chat_completions = ChatLLM.chat_completions
        # 既有用例的假流脚本不带交付保障语义（todo 恒 pending 会触发提醒循环），
        # 关闭 todo 提醒保持旧行为断言；新机制的专项测试见 SubAgentDeliveryRetryTests
        from factory.agent_runtime import sub_agent as sub_agent_module
        self._retry_limits_patch = mock.patch.object(
            sub_agent_module,
            "load_sub_agent_retry_limits",
            return_value={
                "final_reply_max_attempts": 3,
                "stream_error_max_attempts": 3,
                "todo_remind_max": 0,
            },
        )
        self._retry_limits_patch.start()
        self.addCleanup(self._retry_limits_patch.stop)

    def tearDown(self):
        from chat.chat_llm import ChatLLM
        ChatLLM.chat_completions = self._original_chat_completions
        # 清理测试期写入的文件
        from pathlib import Path
        target = Path(__file__).resolve().parents[1] / "tmp" / "sub_ut.txt"
        try:
            target.unlink()
        except OSError:
            pass

    def test_runner_completes_task(self):
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, fake_state = _fake_llm_script([TOOL_CALL_CHUNKS, FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        ctx, emitted, _stop = _make_context()
        result = asyncio.run(SubAgentRunner(ctx).run())
        phases = [p for p, _ in emitted]
        self.assertEqual(result.status, "done")
        self.assertIn("子任务结论", result.final_reply)
        self.assertEqual(result.rounds, 2)
        self.assertEqual(phases.count("start"), 1)
        self.assertEqual(phases.count("done"), 1)
        self.assertIn("model_call", phases)
        self.assertIn("tool_start", phases)
        self.assertIn("tool_result", phases)
        self.assertIn("delta", phases)
        start_payload = next(p for ph, p in emitted if ph == "start")
        self.assertEqual(start_payload["task"], "写测试文件")
        self.assertEqual(
            start_payload["todo"],
            [{"id": "1", "content": "写文件", "status": "pending"}],
        )
        # tool_result 带 tool_call_id（并发区分）
        tool_result_payload = next(p for ph, p in emitted if ph == "tool_result")
        self.assertEqual(tool_result_payload["tool_call_id"], "call_c1")
        # 首轮请求先注入专属系统提示，再把父级任务作为 user 消息提供。
        first_request = fake_state["requests"][0]
        self.assertEqual(first_request.messages[0].role, "system")
        self.assertIn("你是一个子智能体", first_request.messages[0].content)
        self.assertEqual(first_request.messages[1].role, "user")
        self.assertEqual(first_request.messages[1].content, "写测试文件")

    def test_parent_context_isolation(self):
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([TOOL_CALL_CHUNKS, FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        ctx, _emitted, _stop = _make_context()
        runner = SubAgentRunner(ctx)
        asyncio.run(runner.run())
        roles = [m.get("role") for m in runner.messages]
        # system 提示提供角色与工具边界；首条 user 消息仍是父级任务文本。
        self.assertEqual(roles[0], "system")
        self.assertIn("只能调用当前请求 tools 字段中列出的工具", runner.messages[0]["content"])
        self.assertEqual(roles[1], "user")
        self.assertNotIn("_internal", runner.messages[1])
        self.assertEqual(runner.messages[1].get("content"), "写测试文件")
        # 其余 user 消息只能是内部提示（超时重试/截断续写等）
        for message in runner.messages[2:]:
            if message.get("role") == "user":
                self.assertTrue(message.get("_internal"), message)
        self.assertEqual(roles.count("assistant"), 2)
        self.assertEqual(roles.count("tool"), 1)

    def test_stop_checker_stops_child(self):
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        ctx, emitted, stop = _make_context()
        stop["flag"] = True  # 派发前父级已停止
        result = asyncio.run(SubAgentRunner(ctx).run())
        self.assertEqual(result.status, "stopped")
        self.assertIn("子任务未完成", result.final_reply)
        done_payload = next(p for ph, p in emitted if ph == "done")
        self.assertEqual(done_payload["status"], "stopped")

    def test_timeout_fallback(self):
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime import sub_agent as sub_agent_module

        slow_chunks = [
            _sse({"content": "慢慢思考"}),
            _sse({"finish_reason": "stop"}),
            "data: [DONE]\n\n",
        ]

        def slow_fake(request=None, stream=None, stop_checker=None, model_config=None):
            async def gen():
                await asyncio.sleep(5)
                for chunk in slow_chunks:
                    yield chunk
            return gen()

        ChatLLM.chat_completions = slow_fake
        ctx, emitted, _stop = _make_context()
        ctx.timeout_seconds = 0.5
        with mock.patch.object(
            sub_agent_module, "load_sub_agent_limits",
            return_value={
                "max_rounds": 5, "max_concurrent": 3,
                "timeout_seconds": 0.5, "reply_max_chars": 1000,
            },
        ):
            batch = asyncio.run(sub_agent_module.run_sub_agent_batch([ctx]))
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch[0]["_sub_agent"]["status"], "timeout")
        self.assertIn("超时", batch[0]["result"])
        done_payloads = [p for ph, p in emitted if ph == "done"]
        self.assertEqual(len(done_payloads), 1)
        self.assertEqual(done_payloads[0]["status"], "timeout")

    def test_batch_concurrent_two_agents(self):
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime import sub_agent as sub_agent_module
        from factory.agent_runtime.sub_agent import SubAgentContext, new_agent_id

        fake, _state = _fake_llm_script([FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        emitted: list[tuple[str, dict]] = []

        async def emit(payload):
            emitted.append((payload.get("phase"), payload))

        def stop_checker():
            return False

        contexts = []
        for i in range(2):
            contexts.append(SubAgentContext(
                agent_id=new_agent_id(),
                parent_agent_id="main",
                parent_tool_call_id=f"call_p{i}",
                parent_tool_index=i,
                agent_index=i,
                session_id=TEST_SESSION,
                task=f"任务{i}",
                initial_todo=None,
                tools=[],
                tool_servers={},
                max_rounds=3,
                timeout_seconds=10,
                reply_max_chars=500,
                emit_event=emit,
                stop_checker=stop_checker,
            ))
        batch = asyncio.run(sub_agent_module.run_sub_agent_batch(contexts))
        self.assertEqual(len(batch), 2)
        for i, item in enumerate(batch):
            self.assertEqual(item["tool_name"], "sub_agent")
            self.assertEqual(item["index"], i)
            self.assertIn("子任务结论", item["result"])
            self.assertEqual(item["_sub_agent"]["status"], "done")
        agent_ids = {payload["agent_id"] for _, payload in emitted}
        self.assertEqual(len(agent_ids), 2)

    def test_stop_one_agent_keeps_sibling_and_partial_report(self):
        from dataclasses import replace
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime import sub_agent as module

        async def scenario():
            partial_received = asyncio.Event()
            stopped, events, _ = _make_context()
            sibling = replace(stopped, agent_id=module.new_agent_id(), parent_tool_index=1,
                              parent_tool_call_id="call_p2", task="正常完成", initial_todo=None, cancel_token=asyncio.Event())

            def fake(request=None, **kwargs):
                async def gen():
                    if any(message.content == "正常完成" for message in request.messages):
                        await partial_received.wait()
                        yield _sse({"content": "兄弟任务完成"})
                        yield _sse({"finish_reason": "stop"})
                    else:
                        yield _sse({"content": "已完成第一步"})
                        partial_received.set()
                        await asyncio.Event().wait()
                return gen()

            with mock.patch.object(ChatLLM, "chat_completions", side_effect=fake):
                batch_task = asyncio.create_task(module.run_sub_agent_batch([stopped, sibling]))
                await asyncio.wait_for(partial_received.wait(), timeout=2)
                self.assertFalse(module.request_sub_agent_stop("other_session", stopped.agent_id))
                self.assertTrue(module.request_sub_agent_stop(stopped.session_id, stopped.agent_id))
                result = await asyncio.wait_for(batch_task, timeout=2)
            self.assertEqual(result[0]["_sub_agent"]["status"], "stopped")
            self.assertIn("已完成第一步", result[0]["result"])
            self.assertIn("用户已单独停止", result[0]["result"])
            self.assertEqual(result[1]["_sub_agent"]["status"], "done")
            self.assertEqual(len([p for phase, p in events if phase == "done" and p["agent_id"] == stopped.agent_id]), 1)
            self.assertFalse(module.request_sub_agent_stop(stopped.session_id, stopped.agent_id))
        asyncio.run(scenario())

    def test_queued_agent_can_be_stopped_before_model_call(self):
        from dataclasses import replace
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime import sub_agent as module

        async def scenario():
            queued_started = asyncio.Event()
            queued_stopped = asyncio.Event()
            release_running = asyncio.Event()
            running, events, _ = _make_context()
            queued = replace(running, agent_id=module.new_agent_id(), parent_tool_index=1,
                             parent_tool_call_id="queued_call", task="排队任务",
                             cancel_token=asyncio.Event())
            original_emit = queued.emit_event
            async def emit(event):
                await original_emit(event)
                if event["phase"] == "start" and event.get("queued"):
                    queued_started.set()
                if event["phase"] == "done":
                    queued_stopped.set()
            queued.emit_event = emit

            def fake(request=None, **kwargs):
                self.assertFalse(any(message.content == "排队任务" for message in request.messages))
                async def gen():
                    await release_running.wait()
                    yield _sse({"content": "运行任务完成"})
                    yield _sse({"finish_reason": "stop"})
                return gen()
            with mock.patch.object(ChatLLM, "chat_completions", side_effect=fake), \
                 mock.patch.object(module, "load_sub_agent_limits", return_value={"max_concurrent": 1}):
                batch = asyncio.create_task(module.run_sub_agent_batch([running, queued]))
                await asyncio.wait_for(queued_started.wait(), 2)
                self.assertTrue(module.request_sub_agent_stop(queued.session_id, queued.agent_id))
                await asyncio.wait_for(queued_stopped.wait(), 2)
                release_running.set()
                results = await asyncio.wait_for(batch, 2)
            self.assertEqual(results[0]["_sub_agent"]["status"], "done")
            self.assertEqual(results[1]["_sub_agent"]["status"], "stopped")
            self.assertEqual(results[1]["_sub_agent"]["rounds"], 0)
        asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 共享函数提取等价性（chat_factory re-export 不漂移）
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 交付保障重试（空收尾重试 / todo 提醒 / 流错误断点续跑）
# ---------------------------------------------------------------------------

EMPTY_FINAL_CHUNKS = [
    _sse({"reasoning_content": "只有思考没有正文"}),
    _sse({"finish_reason": "stop"}),
    "data: [DONE]\\n\\n",
]

STREAM_ERROR_CHUNKS = [
    _sse({"error": "上游连接失败", "error_type": "connect"}),
    "data: [DONE]\\n\\n",
]


def _make_retry_context(initial_todo=None, max_rounds=8):
    from factory.agent_runtime.sub_agent import SubAgentContext, new_agent_id

    emitted: list[tuple[str, dict]] = []

    async def emit(payload):
        emitted.append((payload.get("phase"), payload))

    ctx = SubAgentContext(
        agent_id=new_agent_id(),
        parent_agent_id="main",
        parent_tool_call_id="call_p1",
        parent_tool_index=0,
        agent_index=0,
        session_id=TEST_SESSION,
        task="交付保障测试任务",
        initial_todo=initial_todo,
        tools=[
            {"type": "function", "function": {"name": "todo_write", "parameters": {}}},
        ],
        tool_servers={"todo_write": "__builtin__"},
        max_rounds=max_rounds,
        timeout_seconds=0,
        reply_max_chars=1000,
        emit_event=emit,
        stop_checker=lambda: False,
    )
    return ctx, emitted


def _retry_limits_patch(**overrides):
    from factory.agent_runtime import sub_agent as sub_agent_module

    limits = {
        "final_reply_max_attempts": 3,
        "stream_error_max_attempts": 3,
        "todo_remind_max": 3,
    }
    limits.update(overrides)
    return mock.patch.object(
        sub_agent_module, "load_sub_agent_retry_limits", return_value=limits
    )


class SubAgentDeliveryRetryTests(unittest.TestCase):
    def setUp(self):
        _cleanup_files()
        from chat.chat_llm import ChatLLM
        self._original_chat_completions = ChatLLM.chat_completions

    def tearDown(self):
        from chat.chat_llm import ChatLLM
        ChatLLM.chat_completions = self._original_chat_completions
        _cleanup_files()

    def test_empty_final_reply_retries_then_delivers(self):
        """空收尾重试：第一轮只有思考没有正文 → 内部消息重试 → 正常交付 done。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([EMPTY_FINAL_CHUNKS, FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        runner = SubAgentRunner(ctx)
        with _retry_limits_patch(todo_remind_max=0):
            result = asyncio.run(runner.run())
        self.assertEqual(result.status, "done")
        self.assertIn("子任务结论", result.final_reply)
        # 两次模型调用：空收尾 + 重试成功
        self.assertEqual(result.rounds, 2)
        notices = [p for ph, p in emitted if ph == "notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].get("retry_kind"), "final_reply")
        self.assertIn("重新交付", notices[0].get("message"))
        # 内部消息要求重新交付（Runner.messages 为原始 dict 列表）
        internal = [
            m for m in runner.messages
            if m.get("_internal") and "没有输出任何最终回复" in str(m.get("content"))
        ]
        self.assertEqual(len(internal), 1)

    def test_empty_final_reply_exhausted_errors_not_done(self):
        """空收尾重试耗尽：按 error 收尾，绝不伪装成 done+占位文本。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([EMPTY_FINAL_CHUNKS] * 5)
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        with _retry_limits_patch(todo_remind_max=0):
            result = asyncio.run(SubAgentRunner(ctx).run())
        self.assertEqual(result.status, "error")
        self.assertIn("空收尾重试", result.final_reply)
        # 绝不伪装成 done + 占位文本
        self.assertNotIn("子智能体未输出有效内容", result.final_reply)
        self.assertNotIn("无正文输出，思考摘要", result.final_reply)
        done_payloads = [p for ph, p in emitted if ph == "done"]
        self.assertEqual(len(done_payloads), 1)
        self.assertEqual(done_payloads[0]["status"], "error")

    def test_todo_remind_not_reset_by_plan_update(self):
        """未完成收尾被提醒，完成计划后可交付，但改计划不能刷新提醒额度。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        todo_pending_chunks = [
            _sse({"tool_calls": [{
                "index": 0, "id": "call_t0", "type": "function",
                "function": {
                    "name": "todo_write",
                    "arguments": json.dumps(
                        {"todos": [{"id": "1", "content": "写文件", "status": "pending"}]},
                        ensure_ascii=False,
                    ),
                },
            }]}),
            _sse({"finish_reason": "tool_calls"}),
            "data: [DONE]\n\n",
        ]
        todo_done_chunks = [
            _sse({"tool_calls": [{
                "index": 0, "id": "call_t1", "type": "function",
                "function": {
                    "name": "todo_write",
                    "arguments": json.dumps(
                        {"todos": [{"id": "1", "content": "写文件", "status": "done"}]},
                        ensure_ascii=False,
                    ),
                },
            }]}),
            _sse({"finish_reason": "tool_calls"}),
            "data: [DONE]\\n\\n",
        ]
        final_say_chunks = [
            _sse({"content": "计划已完成，结论如下。"}),
            _sse({"finish_reason": "stop"}),
            "data: [DONE]\\n\\n",
        ]
        fake, _state = _fake_llm_script([
            todo_pending_chunks, FINAL_CHUNKS, todo_done_chunks, final_say_chunks,
        ])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(
            initial_todo=[{"id": "1", "content": "写文件", "status": "pending"}]
        )
        runner = SubAgentRunner(ctx)
        with _retry_limits_patch(final_reply_max_attempts=0):
            result = asyncio.run(runner.run())
        self.assertEqual(result.status, "done")
        self.assertIn("计划已完成", result.final_reply)
        # 第 1 轮模型触碰计划（todo_write pending）→ 第 2 轮未完成收尾被提醒
        #（额度 1 次用掉）→ 第 3 轮计划标记完成 → 第 4 轮收尾交付
        self.assertTrue(runner._todo_touched)
        notices = [p for ph, p in emitted if ph == "notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].get("retry_kind"), "todo_remind")
        self.assertIn("1 项未完成", notices[0].get("message"))
        # 提醒的内部消息进入第二次请求上下文（Runner.messages 为 dict 列表）
        self.assertTrue(any(
            m.get("_internal") and "未完成" in str(m.get("content"))
            for m in runner.messages
        ))
        # 单纯改计划不会刷新额度；计划完成后自然不再触发提醒。
        self.assertEqual(runner._todo_remind_used, 1)

    def test_todo_remind_respects_zero_limit(self):
        """todo 提醒额度 0：关闭提醒，直接收尾（done），不注入提醒消息。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(
            initial_todo=[{"id": "1", "content": "写文件", "status": "pending"}]
        )
        with _retry_limits_patch(todo_remind_max=0):
            result = asyncio.run(SubAgentRunner(ctx).run())
        self.assertEqual(result.status, "done")
        notices = [p for ph, p in emitted if ph == "notice"]
        self.assertEqual(len(notices), 0)

    def test_preset_todo_untouched_accepts_delivery(self):
        """A2 回归：父级预置但从未被模型触碰的计划，不拦截有效交付。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(
            initial_todo=[{"id": "1", "content": "写文件", "status": "pending"}]
        )
        runner = SubAgentRunner(ctx)
        with _retry_limits_patch(todo_remind_max=3):
            result = asyncio.run(runner.run())
        # 一轮有效交付直接收尾：不因未触碰的预置计划被提醒重跑
        self.assertEqual(result.status, "done")
        self.assertEqual(result.rounds, 1)
        self.assertIn("子任务结论", result.final_reply)
        self.assertFalse(runner._todo_touched)
        notices = [p for ph, p in emitted if ph == "notice"]
        self.assertEqual(len(notices), 0)
        self.assertFalse(any(
            m.get("_internal") and "未完成" in str(m.get("content"))
            for m in runner.messages
        ))

    def test_preset_todo_hint_injected_into_context(self):
        """预置计划注入可见性：进入子模型上下文（第二条 user 消息），请求侧剥离 _internal。"""
        from factory.agent_runtime.sub_agent import SubAgentRunner

        ctx, _emitted = _make_retry_context(
            initial_todo=[{"id": "1", "content": "写文件", "status": "pending"}]
        )
        runner = SubAgentRunner(ctx)
        hint = runner.messages[2]
        self.assertEqual(hint.get("role"), "user")
        self.assertTrue(hint.get("_internal"))
        self.assertIn("【预置计划】", str(hint.get("content")))
        self.assertIn("写文件", str(hint.get("content")))
        self.assertIn("[待办]", str(hint.get("content")))
        # 请求构造剥离下划线内部键（_internal 不进上游 payload）
        request = runner._build_request({})
        self.assertEqual(request.messages[2].content, hint.get("content"))
        self.assertFalse(hasattr(request.messages[2], "_internal"))

    def test_preset_todo_hint_absent_without_initial_todo(self):
        """无预置计划时仅有 system 提示与单条任务消息。"""
        from factory.agent_runtime.sub_agent import SubAgentRunner

        ctx, _emitted = _make_retry_context(initial_todo=None)
        runner = SubAgentRunner(ctx)
        self.assertEqual(len(runner.messages), 2)
        self.assertEqual(runner.messages[0].get("role"), "system")
        self.assertEqual(runner.messages[1].get("content"), "交付保障测试任务")

    @staticmethod
    def _todo_chunks(call_id, status):
        return [
            _sse({"tool_calls": [{
                "index": 0, "id": call_id, "type": "function",
                "function": {
                    "name": "todo_write",
                    "arguments": json.dumps(
                        {"todos": [{"id": "1", "content": "写文件", "status": status}]},
                        ensure_ascii=False,
                    ),
                },
            }]}),
            _sse({"finish_reason": "tool_calls"}),
            "data: [DONE]\n\n",
        ]

    def test_todo_auto_complete_after_reminder_exhausted(self):
        """C：提醒额度耗尽仍直出交付 → 自动标 done 收官，不再打回。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([
            self._todo_chunks("call_t0", "pending"),
            FINAL_CHUNKS,
            FINAL_CHUNKS,
        ])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        with _retry_limits_patch(todo_remind_max=1):
            runner = SubAgentRunner(ctx)
            result = asyncio.run(runner.run())
        self.assertEqual(result.status, "done")
        self.assertEqual(result.rounds, 3)
        self.assertEqual(runner._todo_remind_used, 1)
        # 计划被自动收官：剩余项全 done
        self.assertTrue(runner.todo)
        self.assertTrue(all(item.get("status") == "done" for item in runner.todo))
        # 轨迹留痕：todo 事件带 auto_completed + 自动收官 notice
        auto_todos = [p for ph, p in emitted if ph == "todo" and p.get("auto_completed")]
        self.assertEqual(len(auto_todos), 1)
        auto_notices = [
            p for ph, p in emitted
            if ph == "notice" and p.get("retry_kind") == "todo_auto_done"
        ]
        self.assertEqual(len(auto_notices), 1)
        self.assertIn("自动标 done", auto_notices[0].get("message"))
        # 只提醒过一次（第二次收口直接自动收官，不再提醒）
        remind_notices = [
            p for ph, p in emitted
            if ph == "notice" and p.get("retry_kind") == "todo_remind"
        ]
        self.assertEqual(len(remind_notices), 1)

    def test_remind_stash_reused_on_blank_close(self):
        """D：提醒后仅做 todo 台账、收口输出为空 → 复用提醒前交付，不空转重试。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([
            self._todo_chunks("call_t0", "pending"),
            FINAL_CHUNKS,
            self._todo_chunks("call_t1", "done"),
            EMPTY_FINAL_CHUNKS,
        ])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        with _retry_limits_patch(todo_remind_max=1):
            result = asyncio.run(SubAgentRunner(ctx).run())
        self.assertEqual(result.status, "done")
        self.assertEqual(result.rounds, 4)
        # 复用提醒前交付（FINAL_CHUNKS 正文），而非空收尾重试/报错
        self.assertIn("子任务结论", result.final_reply)
        notices = [p for ph, p in emitted if ph == "notice"]
        self.assertEqual(
            [p.get("retry_kind") for p in notices], ["todo_remind"]
        )

    def test_remind_stash_invalidated_by_real_work(self):
        """D：提醒后执行过实质工具 → 暂存失效，空收口走正常空收尾重试。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        final_b_chunks = [
            _sse({"content": "结论乙：新工作后的交付。"}),
            _sse({"finish_reason": "stop"}),
            "data: [DONE]\n\n",
        ]
        todo_and_file_chunks = [
            _sse({"tool_calls": [
                {
                    "index": 0, "id": "call_t1", "type": "function",
                    "function": {
                        "name": "todo_write",
                        "arguments": json.dumps(
                            {"todos": [{"id": "1", "content": "写文件", "status": "done"}]},
                            ensure_ascii=False,
                        ),
                    },
                },
                {
                    "index": 1, "id": "call_f1", "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps(
                            {"path": "tmp/sub_ut.txt", "content": "hi", "mode": "overwrite"},
                            ensure_ascii=False,
                        ),
                    },
                },
            ]}),
            _sse({"finish_reason": "tool_calls"}),
            "data: [DONE]\n\n",
        ]
        fake, _state = _fake_llm_script([
            self._todo_chunks("call_t0", "pending"),
            FINAL_CHUNKS,
            todo_and_file_chunks,
            EMPTY_FINAL_CHUNKS,
            final_b_chunks,
        ])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        ctx.tools.append({"type": "function", "function": {"name": "write_file"}})
        ctx.tool_servers["write_file"] = "__builtin__"
        try:
            with _retry_limits_patch(todo_remind_max=1):
                result = asyncio.run(SubAgentRunner(ctx).run())
        finally:
            from pathlib import Path
            try:
                (Path(__file__).resolve().parents[1] / "tmp" / "sub_ut.txt").unlink()
            except OSError:
                pass
        self.assertEqual(result.status, "done")
        # 暂存已失效：空收口触发正常空收尾重试，最终用新交付收尾
        kinds = [p.get("retry_kind") for ph, p in emitted if ph == "notice"]
        self.assertIn("final_reply", kinds)
        self.assertIn("结论乙", result.final_reply)
        self.assertNotIn("子任务结论", result.final_reply)

    def test_zero_limit_no_auto_complete(self):
        """C 边界：额度 0=关闭提醒，直接放行且不自动收官（计划保持原状）。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([
            self._todo_chunks("call_t0", "pending"),
            FINAL_CHUNKS,
        ])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        with _retry_limits_patch(todo_remind_max=0):
            runner = SubAgentRunner(ctx)
            result = asyncio.run(runner.run())
        self.assertEqual(result.status, "done")
        self.assertTrue(runner._todo_touched)
        self.assertEqual(runner.todo[0].get("status"), "pending")
        self.assertEqual([p for ph, p in emitted if ph == "notice"], [])
        self.assertEqual(
            [p for ph, p in emitted if ph == "todo" and p.get("auto_completed")], []
        )

    def test_system_prompt_states_todo_closeout_rule(self):
        """B：子智能体系统提示前置 todo 收官规则（交付前先全标 done）。"""
        from factory.system_prompt import build_sub_agent_system_text

        text = build_sub_agent_system_text()
        self.assertIn("第 10 条", text)
        self.assertIn("置为 done", text)
        self.assertIn("打回", text)

    def test_todo_result_hints_closeout_first(self):
        """B：todo 创建/更新结果文案带交付前置 done 提示。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([
            self._todo_chunks("call_t0", "pending"),
            FINAL_CHUNKS,
        ])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        with _retry_limits_patch(todo_remind_max=0):
            result = asyncio.run(SubAgentRunner(ctx).run())
        self.assertEqual(result.status, "done")
        tool_results = [p for ph, p in emitted if ph == "tool_result"]
        self.assertEqual(len(tool_results), 1)
        self.assertIn("标 done", json.dumps(tool_results[0].get("result"), ensure_ascii=False))

    def test_stream_error_resumes_and_completes(self):
        """流错误断点续跑：出错轮注入内部消息继续，下一轮正常完成。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([STREAM_ERROR_CHUNKS, FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        runner = SubAgentRunner(ctx)
        with _retry_limits_patch(todo_remind_max=0):
            result = asyncio.run(runner.run())
        self.assertEqual(result.status, "done")
        self.assertIn("子任务结论", result.final_reply)
        notices = [p for ph, p in emitted if ph == "notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].get("retry_kind"), "stream_error")
        # 第二次请求带断点续跑内部消息（Runner.messages 为 dict 列表）
        self.assertTrue(any(
            m.get("_internal") and "模型调用失败" in str(m.get("content"))
            for m in runner.messages
        ))

    def test_stream_error_exhausted_errors(self):
        """流错误续跑耗尽：按 error 收尾并说明重试次数。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([STREAM_ERROR_CHUNKS] * 5)
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(initial_todo=None)
        with _retry_limits_patch(todo_remind_max=0):
            result = asyncio.run(SubAgentRunner(ctx).run())
        self.assertEqual(result.status, "error")
        self.assertIn("断点续跑重试", result.final_reply)
        done_payloads = [p for ph, p in emitted if ph == "done"]
        self.assertEqual(done_payloads[0]["status"], "error")

    def test_progress_reply_includes_todo_status(self):
        """非正常收尾的进展说明带 todo 状态（父级据此了解进度）。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([EMPTY_FINAL_CHUNKS] * 5)
        ChatLLM.chat_completions = fake
        ctx, _emitted = _make_retry_context(
            initial_todo=[{"id": "1", "content": "写文件", "status": "pending"}],
            max_rounds=2,
        )
        with _retry_limits_patch():
            result = asyncio.run(SubAgentRunner(ctx).run())
        self.assertEqual(result.status, "max_rounds")
        self.assertIn("1 项未完成", result.final_reply)
        self.assertIn("写文件", result.final_reply)

    def test_zero_round_limit_allows_completion_after_many_calls(self):
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner
        fake, _state = _fake_llm_script([EMPTY_FINAL_CHUNKS] * 6 + [FINAL_CHUNKS])
        ChatLLM.chat_completions = fake
        ctx, emitted = _make_retry_context(max_rounds=0)
        with _retry_limits_patch(final_reply_max_attempts=0, todo_remind_max=0):
            result = asyncio.run(SubAgentRunner(ctx).run())
        self.assertEqual(result.status, "done")
        self.assertEqual(result.rounds, 7)
        self.assertTrue(result.final_reply)


class SharedFunctionExtractionTests(unittest.TestCase):
    def test_chat_factory_reexports_runtime_functions(self):
        """共享纯函数迁入 chat_runtime；请求副本包装与配置 loader 保留在父循环。"""
        from factory import chat_factory
        from factory.agent_runtime import chat_runtime

        self.assertIs(chat_factory._parse_sse_event, chat_runtime.parse_sse_event)
        self.assertIs(
            chat_factory._merge_tool_call_delta, chat_runtime.merge_tool_call_delta)
        self.assertIs(
            chat_factory._filter_tool_calls_fields, chat_runtime.filter_tool_calls_fields)
        # loader 与回传包装：父循环命名空间本地实现（可打桩）
        self.assertTrue(callable(chat_factory._load_reasoning_return_max_length))
        self.assertTrue(callable(chat_factory._load_tool_call_stream_timeout))
        # 共享请求整形仍在 chat_runtime（子任务 Runner 直接使用）
        self.assertTrue(callable(chat_runtime.copy_for_request))

    def test_copy_for_request_placeholder_for_missing_reasoning(self):
        from factory.agent_runtime.chat_runtime import copy_for_request

        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "完成"},  # 旧非工具轮：无思考字段
            {"role": "assistant", "tool_calls": [     # 最新工具轮：缺思考 → 占位符
                {"id": "c1", "type": "function",
                 "function": {"name": "f", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "r"},
        ]
        copied = copy_for_request(messages)
        # 最新工具轮带 reasoning_content 字段（占位符）
        self.assertEqual(copied[2].get("reasoning_content"), "...")
        # 历史 assistant 非工具轮：请求副本中剥离思考字段（本就没有）
        self.assertNotIn("reasoning_content", copied[1])


# ---------------------------------------------------------------------------
# 子智能体模型配置（model_selection.sub_agent_model）
# ---------------------------------------------------------------------------

class SubAgentModelConfigTests(unittest.TestCase):
    def test_model_selection_roles_include_sub_agent(self):
        from env_manager import MODEL_SELECTION_ROLES
        self.assertIn("sub_agent_model", MODEL_SELECTION_ROLES)

    def test_router_model_roles_include_sub_agent(self):
        from routers import chat_config_router

        self.assertIn("sub_agent_model", chat_config_router._MODEL_ROLES)

    def test_resolve_request_model_config_unconfigured_falls_back(self):
        from factory.agent_runtime.sub_agent import SubAgentRunner

        ctx, _emitted, _stop = _make_context()
        runner = SubAgentRunner(ctx)
        with mock.patch(
            "factory.agent_runtime.sub_agent.get_role_selection",
            return_value={"ownership_name": None, "model_name": None},
        ), mock.patch(
            "factory.agent_runtime.sub_agent.get_role_parameter",
            return_value={"temperature": 0.7},
        ) as fallback_param:
            config, parameter = runner._resolve_request_model_config()
        self.assertIsNone(config)
        self.assertEqual(parameter.get("temperature"), 0.7)
        # 未配置时参数继承自父级聊天模型角色
        fallback_param.assert_any_call("chat_model")

    def test_resolve_request_model_config_uses_sub_agent_role(self):
        from factory.agent_runtime.sub_agent import SubAgentRunner

        role_entry = {"ownership_name": "p1", "model_name": "m1"}
        model_cfg = {"apiType": "chat-completions", "url": "https://x/v1"}
        ctx, _emitted, _stop = _make_context()
        runner = SubAgentRunner(ctx)
        with (
            mock.patch(
                "factory.agent_runtime.sub_agent.get_role_selection",
                return_value=role_entry,
            ),
            mock.patch(
                "factory.agent_runtime.sub_agent.get_model_config",
                return_value=model_cfg,
            ),
            mock.patch(
                "factory.agent_runtime.sub_agent.get_role_parameter",
                return_value={"temperature": 0.2, "enable_thinking": True},
            ) as param_mock,
            # 隔离真实全局配置中可能存在的模型自定义头（inject 仍执行：空头返回浅拷贝）
            mock.patch(
                "factory.agent_runtime.sub_agent.get_role_headers",
                return_value=[],
            ),
        ):
            config, parameter = runner._resolve_request_model_config()
            # 空 headers 时返回配置浅拷贝（防止污染内存态），等值即可
            self.assertEqual(config, model_cfg)
            self.assertEqual(parameter.get("temperature"), 0.2)
            param_mock.assert_any_call("sub_agent_model")

        # 协议不符 → 回退父级
        model_cfg_bad = {"apiType": "unsupported", "url": "https://x/v1"}
        with (
            mock.patch(
                "factory.agent_runtime.sub_agent.get_role_selection",
                return_value=role_entry,
            ),
            mock.patch(
                "factory.agent_runtime.sub_agent.get_model_config",
                return_value=model_cfg_bad,
            ),
        ):
            config, _parameter = runner._resolve_request_model_config()
        self.assertIsNone(config)

    def test_build_request_applies_sub_agent_parameter(self):
        from factory.agent_runtime.sub_agent import SubAgentRunner

        ctx, _emitted, _stop = _make_context()
        runner = SubAgentRunner(ctx)
        request = runner._build_request({
            "temperature": 0.1,
            "max_tokens": 1234,
            "reasoning_effort": "low",
            "top_p": 0.5,
            "extra_body": {"enable_thinking": False},
        })
        self.assertEqual(request.temperature, 0.1)
        self.assertEqual(request.max_tokens, 1234)
        self.assertEqual(request.reasoning_effort, "low")
        self.assertEqual(request.top_p, 0.5)
        self.assertEqual(request.extra_body.get("enable_thinking"), False)
        self.assertEqual(request.session_id, TEST_SESSION)

    def test_precheck_uses_sub_agent_model_window(self):
        """超窗预检查应使用子模型配置的窗口（而非父级聊天模型窗口）。"""
        from chat.chat_llm import ChatLLM
        from factory.agent_runtime.sub_agent import SubAgentRunner

        fake, _state = _fake_llm_script([FINAL_CHUNKS])
        original = ChatLLM.chat_completions
        ChatLLM.chat_completions = fake
        cfg = {"apiType": "chat-completions", "url": "https://x/v1", "maxInputTokens": 1}
        ctx, _emitted, _stop = _make_context()
        runner = SubAgentRunner(ctx)
        try:
            with (
                mock.patch(
                    "factory.agent_runtime.sub_agent.get_role_selection",
                    return_value={"ownership_name": "p1", "model_name": "m1"},
                ),
                mock.patch(
                    "factory.agent_runtime.sub_agent.get_model_config",
                    return_value=cfg,
                ),
                mock.patch(
                    "factory.agent_runtime.sub_agent.get_role_parameter",
                    return_value={},
                ),
            ):
                result = asyncio.run(runner.run())
        finally:
            # 恢复真实 chat_completions：否则污染同进程后续测试
            ChatLLM.chat_completions = original
        self.assertEqual(result.status, "error")
        self.assertIn("超过模型窗口", result.final_reply)


class SubAgentModelLabelTests(unittest.TestCase):
    """start/model_call 事件携带执行模型展示名（子任务头 hover 显示用）。"""

    def test_describe_returns_provider_slash_model_when_configured(self):
        from factory.agent_runtime import sub_agent as sub_agent_module

        with (
            mock.patch.object(sub_agent_module, "get_role_selection",
                              return_value={"ownership_name": "p1", "model_name": "m1"}),
            mock.patch.object(sub_agent_module, "get_model_config",
                              return_value={"model": "m1"}),
            mock.patch.object(sub_agent_module, "supports_model", return_value=True),
        ):
            self.assertEqual(sub_agent_module.describe_sub_agent_model(), "p1/m1")

    def test_describe_returns_none_when_inherited_or_invalid(self):
        from factory.agent_runtime import sub_agent as sub_agent_module

        cases = [
            ({}, {"model": "m1"}, True),    # 未配置 → 与父级相同
            ({"ownership_name": "p1"}, {"model": "m1"}, True),  # 缺 model_name
            ({"ownership_name": "p1", "model_name": "m1"}, None, True),  # 配置已删除
            ({"ownership_name": "p1", "model_name": "m1"}, {"model": "m1"}, False),  # 协议不支持
        ]
        for selection, cfg, supported in cases:
            with (
                mock.patch.object(sub_agent_module, "get_role_selection", return_value=selection),
                mock.patch.object(sub_agent_module, "get_model_config", return_value=cfg),
                mock.patch.object(sub_agent_module, "supports_model", return_value=supported),
            ):
                self.assertIsNone(sub_agent_module.describe_sub_agent_model())

    def test_describe_conservative_none_on_exception(self):
        from factory.agent_runtime import sub_agent as sub_agent_module

        with mock.patch.object(sub_agent_module, "get_role_selection", side_effect=RuntimeError("boom")):
            self.assertIsNone(sub_agent_module.describe_sub_agent_model())

    def test_start_event_carries_model_label(self):
        from factory.agent_runtime import sub_agent as sub_agent_module
        from factory.agent_runtime.sub_agent import SubAgentRunner

        ctx, emitted, _stop = _make_context()
        runner = SubAgentRunner(ctx)
        with mock.patch.object(sub_agent_module, "describe_sub_agent_model", return_value="p1/m1"):
            asyncio.run(runner._emit_start())
        self.assertEqual(len(emitted), 1)
        phase, payload = emitted[0]
        self.assertEqual(phase, "start")
        self.assertEqual(payload["model"], "p1/m1")


if __name__ == "__main__":
    unittest.main()
