"""停止旧 API 任务后立即编辑重发的端到端竞态回归。"""

import asyncio
import json
import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from factory import chat_factory
from factory import session_worker


class _Commands:
    def __init__(self):
        self.items = queue.Queue()

    def recv(self):
        item = self.items.get()
        if item is EOFError:
            raise EOFError
        return item

    def send(self, item):
        self.items.put(item)

    def close(self):
        self.items.put(EOFError)


class _Events:
    def __init__(self):
        self.items = queue.Queue()

    def send(self, item):
        self.items.put(item)

    def close(self):
        pass


class StopEditGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_soft_stop_dispatches_next_generation_before_old_coroutine_exits(self):
        """旧协程模拟 API 重试：取消后仍存活，新 generate 也不能被它堵住。"""
        commands, events = _Commands(), _Events()
        releases = {1: asyncio.Event(), 2: asyncio.Event()}
        seen = []

        async def fake_generate(session_id, request_data, adapter, *args):
            generation = adapter.generation
            adapter.emit_event({"content": request_data.get("text", "")})
            try:
                while not releases[generation].is_set():
                    try:
                        await asyncio.sleep(0.01)
                    except asyncio.CancelledError:
                        if generation != 1:
                            raise
                        # 模拟慢 API/工具取消清理：旧任务尚不能退出。
                        continue
            finally:
                await adapter.finish()

        async def next_event(predicate, timeout=1.5):
            deadline = asyncio.get_running_loop().time() + timeout
            while asyncio.get_running_loop().time() < deadline:
                try:
                    event = events.items.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.005)
                    continue
                seen.append(event)
                if predicate(event):
                    return event
            self.fail(f"等待 worker 事件超时：{seen!r}")

        with patch.object(session_worker, "_worker_generate", fake_generate), \
                patch.object(session_worker, "_lease_already_revoked", return_value=True), \
                patch("memory.permission_store.suspend_session"), \
                patch("util.mcp_client.close_persistent_mcp_clients"), \
                patch("chat.http_pool.close_idle_connections"):
            loop_task = asyncio.create_task(session_worker._worker_loop("stop-edit-worker", commands, events))
            try:
                commands.send({"type": "generate", "generation": 1, "request": {"text": "原文"}})
                await next_event(lambda e: e.get("type") == "task_started" and e.get("generation") == 1)
                commands.send({"type": "stop", "reason": "user"})
                commands.send({"type": "generate", "generation": 2, "request": {"text": "编辑后"}})
                # 修复前 stop 分支 await 旧任务，这里永远收不到新 task_started。
                await next_event(lambda e: e.get("type") == "task_started" and e.get("generation") == 2)
                self.assertFalse(any(
                    e.get("type") == "task_done" and e.get("generation") == 1 for e in seen
                ), "旧任务还未退出，不应提前发 task_done")

                releases[1].set()
                await next_event(lambda e: e.get("type") == "task_done" and e.get("generation") == 1)
                releases[2].set()
                await next_event(lambda e: e.get("type") == "task_done" and e.get("generation") == 2)
                self.assertTrue(any(
                    e.get("type") == "sse" and "编辑后" in e.get("chunk", "") for e in seen
                ))
                commands.send({"type": "shutdown"})
                await asyncio.wait_for(loop_task, timeout=2)
            finally:
                releases[1].set()
                releases[2].set()
                commands.close()
                if not loop_task.done():
                    loop_task.cancel()
                    try:
                        await loop_task
                    except asyncio.CancelledError:
                        pass

    async def test_prepare_does_not_stop_or_wait_an_already_soft_stopped_worker(self):
        old_stream = SimpleNamespace(
            done=False,
            task=SimpleNamespace(done=lambda: False),
            user_stop_requested=True,
        )
        new_stream = SimpleNamespace(done=False)
        proxy = MagicMock()
        proxy.is_generation_running.return_value = True
        start = AsyncMock()
        request = SimpleNamespace(
            session_id="s", target_round=1,
            messages=[SimpleNamespace(role="user", content="编辑后")],
        )
        with patch.object(chat_factory, "_generation_use_worker", return_value=True), \
                patch.object(chat_factory, "sweep_dead_worker_proxies"), \
                patch.object(chat_factory, "get_worker_proxy", return_value=proxy), \
                patch.object(chat_factory, "_get_session_stream", return_value=old_stream), \
                patch.object(chat_factory, "_set_session_stream", return_value=new_stream), \
                patch.object(chat_factory, "_start_session_generation", start), \
                patch.object(session_worker, "_lease_already_revoked", return_value=True):
            stream, creating = await chat_factory._prepare_chat_stream(request)
        self.assertIs(stream, new_stream)
        self.assertTrue(creating)
        proxy.request_stop.assert_not_called()
        start.assert_awaited_once()
        self.assertEqual(new_stream.target_round, 1)

    async def test_hard_stop_yields_instead_of_cancelling_replacement(self):
        cleanup = AsyncMock()
        with patch.object(chat_factory, "_get_session_stream", return_value=None), \
                patch.object(chat_factory, "_finalize_round_locally", AsyncMock()), \
                patch.object(chat_factory, "_wait_worker_idle", AsyncMock(return_value=False)), \
                patch.object(chat_factory, "_stop_saved_permission_tasks", cleanup):
            await chat_factory._hard_stop("s", MagicMock(), "old-epoch")
        cleanup.assert_not_awaited()

    async def test_deferred_hard_stop_never_waits_for_replacement_generation(self):
        proxy = MagicMock()
        proxy.is_generation_running.return_value = True
        proxy.generation_seq.return_value = 2  # 停止时旧代为 1，新轮已为 2
        cleanup = AsyncMock()
        with patch.object(chat_factory, "_get_session_stream", return_value=None), \
                patch.object(chat_factory, "_finalize_round_locally", AsyncMock()), \
                patch.object(chat_factory, "_stop_saved_permission_tasks", cleanup):
            await asyncio.wait_for(
                chat_factory._hard_stop("s", proxy, "old-epoch", 1), timeout=0.5)
        proxy.terminate.assert_not_called()
        cleanup.assert_not_awaited()


class GenerationOwnershipTests(unittest.TestCase):
    def test_generation_reserved_before_ipc_drops_old_done_before_task_started(self):
        proxy = session_worker.SessionWorkerProxy("reserve-generation")
        proxy._ensure_process = lambda: None
        sent = []
        proxy._send = lambda payload: sent.append(payload) or True
        seen = []
        proxy.add_handler(seen.append)
        proxy._generation_seq = 4
        proxy._latest_generation = 4
        self.assertTrue(proxy.start_generation({"session_id": "reserve-generation"}))
        self.assertEqual(sent[-1]["generation"], 5)
        self.assertTrue(proxy.is_generation_running())
        # 新 task_started 尚未到，旧 task_done 已经可以被识别并丢弃。
        proxy._dispatch({"type": "task_done", "generation": 4})
        self.assertTrue(proxy.is_generation_running())
        self.assertEqual(seen, [])
        proxy._dispatch({"type": "task_started", "generation": 5})
        proxy._dispatch({"type": "task_done", "generation": 5})
        self.assertFalse(proxy.is_generation_running())

    def test_eof_from_replaced_pipe_cannot_finish_new_worker(self):
        proxy = session_worker.SessionWorkerProxy("old-reader")
        proxy._evt_conn = object()  # 新 Pipe 已接管
        proxy._generation_running = True
        seen = []
        proxy.add_handler(seen.append)

        class Eof:
            def recv(self):
                raise EOFError

        proxy._read_events(Eof())
        self.assertTrue(proxy.is_generation_running())
        self.assertEqual(seen, [])

    def test_generation_scope_uses_authorized_resource_key_without_recovery(self):
        from memory.generation_scope import isolate_generation_memory, scoped_chat_manager

        async def scenario():
            with patch("security.authorization.session", side_effect=lambda sid: "account::" + sid), \
                    patch("memory.chat_memory.ChatMemoryManager") as chat_class, \
                    patch("memory.file_memory.FileMemoryManager") as file_class:
                @isolate_generation_memory
                async def generate(request):
                    self.assertIs(scoped_chat_manager("account::s"), chat_class.return_value)
                    self.assertIsNone(scoped_chat_manager("s"))

                await generate(SimpleNamespace(session_id="s"))
                chat_class.assert_called_once_with("account::s", recover_pending=False)
                file_class.assert_called_once_with("account::s")

        asyncio.run(scenario())

    def test_wait_reports_generation_takeover(self):
        proxy = MagicMock()
        proxy.is_generation_running.return_value = True
        proxy.generation_seq.side_effect = [1, 1, 2]
        self.assertFalse(asyncio.run(chat_factory._wait_worker_idle(proxy, timeout=1)))
        proxy.terminate.assert_not_called()

    def test_bound_stream_ignores_old_done_during_dispatch_window(self):
        proxy = session_worker.SessionWorkerProxy("bind-window")
        stream = SimpleNamespace(worker_generation=2, done=False)
        finish = AsyncMock()
        stream.finish = finish
        proxy.bind_stream(stream)
        proxy.set_loop(asyncio.new_event_loop())
        try:
            handler = session_worker._make_worker_event_handler(proxy)
            # 新流已绑定、下一代尚未 start：旧 done 不得 finish 新流。
            handler({"type": "task_done", "generation": 1})
            self.assertFalse(finish.await_count)
        finally:
            proxy.loop.close()


class EditedRoundPersistenceTests(unittest.TestCase):
    def test_edited_text_replaces_stopped_original_round_on_disk(self):
        """停止 API 错误轮后，新代写入的必须是编辑文本，而不是旧 pending 原文。"""
        from factory.agent_runtime.round_lease import revoke_lease_file, stamp_round_lease
        from memory import chat_memory

        original_root = chat_memory.HISTORY_ROOT
        with tempfile.TemporaryDirectory() as tmp:
            chat_memory.HISTORY_ROOT = Path(tmp)
            try:
                old = chat_memory.ChatMemoryManager("stop-edit-disk", recover_pending=False)
                old._round_lease = stamp_round_lease(old._file_path.with_name(old._file_path.name + ".lease"), old.session_id)
                asyncio.run(old.add_chat_history({"role": "user", "content": "编辑前原文"}))
                asyncio.run(old.add_chat_history({"role": "assistant", "error": "API 重试中"}))
                self.assertTrue(revoke_lease_file(old._round_lease.path, "user_stop"))
                old._finish_current_round("stopped", recover_checkpoint=True, check_lease=False)

                fresh = chat_memory.ChatMemoryManager("stop-edit-disk", recover_pending=False)
                fresh._round_lease = stamp_round_lease(old._round_lease.path, old.session_id)
                fresh.set_target_round(1)
                asyncio.run(fresh.add_chat_history({"role": "user", "content": "编辑后的新问题"}))
                asyncio.run(fresh.add_chat_history({"role": "assistant", "content": "新回复"}))
                asyncio.run(fresh.add_chat_history({"role": "assistant", "done": "[DONE]"}))

                rows = [json.loads(line) for line in fresh._file_path.read_text(encoding="utf-8").splitlines() if line]
                rounds = [row for row in rows if row.get("event") == "chat_round"]
                self.assertEqual(len(rounds), 1)
                users = [e.get("content") for e in rounds[0]["events"] if e.get("role") == "user"]
                self.assertEqual(users, ["编辑后的新问题"])
                self.assertEqual(rounds[0]["status"], "done")
            finally:
                chat_memory.HISTORY_ROOT = original_root


if __name__ == "__main__":
    unittest.main()
