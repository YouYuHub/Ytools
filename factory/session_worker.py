# coding: utf-8
"""每会话独立 worker 进程：生成任务在此进程内运行，并 os.chdir 到会话工作目录。

设计（对应每会话独立工作目录改造）：
- 主进程（FastAPI）只负责路由、SSE 消费、元数据管理；生成循环迁入
  每会话一个的 worker 进程，worker 收到 generate 命令后：
    1. init_path 刷新 .env / models.json（主进程可能已改全局配置）；
    2. 解析会话生效工作目录（_meta.work_dir 覆盖 → DEFAULT_CHAT_WORK_DIR
       兜底 → 保持当前 cwd），目录失效发 warning 并回退；
    3. os.chdir(生效目录)——此后相对路径、MCP 子进程继承全部天然正确，
       无需在 MCP 调用链上显式传 cwd；
    4. 复用 factory.chat_factory._run_chat_generation 完整生成循环。
- worker 与主进程之间：cmd Pipe（generate/stop/ping/shutdown）+
  evt Pipe（sse/round_start/question_text/task_started/task_done/...）。
- worker 空闲自动退出（进程随用随建），崩溃由主进程 reader 线程感知并
  以合成 task_done 收尾 SSE；JSONL 写入靠跨进程文件锁互斥。

注意：本模块禁止在顶部导入 chat_factory 等重依赖——chat_factory 顶部会
导入本模块（SessionWorkerProxy），worker 内的重导入必须延迟到函数体内，
否则构成循环导入，也会拖慢主进程启动。
"""
# 标准库
import asyncio
import json
import multiprocessing
import os
import queue
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from util.logger import get_logger

logger = get_logger("factory.session_worker")


PROJECT_ROOT = Path(__file__).resolve().parents[1]

# worker 空闲自退出秒数：进程随用随建，避免长期驻留；>0 生效
DEFAULT_WORKER_IDLE_TIMEOUT_SECONDS = 900.0


def _safe_send(conn, payload: dict) -> bool:
    try:
        conn.send(payload)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


# ======================================================================
# worker 进程侧
# ======================================================================

def worker_main(session_id: str, cmd_conn, evt_conn) -> None:
    """spawn 子进程入口：重建项目运行环境后进入命令循环。

    Windows spawn 会重新导入主模块并重建运行时，这里不能依赖父进程内存
    状态（env_vars、会话注册表等），全部在子进程内重新初始化。
    """
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    try:
        from env_manager import init_path
        init_path(PROJECT_ROOT)
        # spawn 子进程重建运行环境后，按 .env 的 LOG_LEVEL 重新校准日志系统
        from util.logger import setup_logging
        setup_logging(force=True)
    except Exception as exc:
        _safe_send(evt_conn, {"type": "worker_error", "error": f"worker 初始化失败: {exc}"})
        return
    try:
        asyncio.run(_worker_loop(session_id, cmd_conn, evt_conn))
    except KeyboardInterrupt:
        pass
    finally:
        _safe_send(evt_conn, {"type": "worker_exit"})


def _apply_runtime_ollama_model_snapshots(snapshots: Any) -> None:
    """Install the parent process' discovered Ollama catalog in this worker."""
    from env_manager import clear_ollama_runtime_models, set_ollama_runtime_models

    # A worker may serve multiple generations before idle shutdown. Replace the
    # snapshot on every task so removed models and changed endpoints do not linger.
    clear_ollama_runtime_models()
    if not isinstance(snapshots, list):
        return
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        provider_name = snapshot.get("provider_name")
        provider_url = snapshot.get("provider_url")
        models = snapshot.get("models")
        if isinstance(models, list):
            set_ollama_runtime_models(provider_name, provider_url, models)


def _worker_idle_timeout() -> float:
    try:
        from env_manager import load_var
        value = float(
            load_var("CHAT_WORKER_IDLE_TIMEOUT_SECONDS", DEFAULT_WORKER_IDLE_TIMEOUT_SECONDS)
        )
    except Exception:
        return DEFAULT_WORKER_IDLE_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_WORKER_IDLE_TIMEOUT_SECONDS


class _WorkerStreamAdapter:
    """worker 内替代 _SessionStream 的事件发射器。

    与生成循环实际用到的 stream 接口鸭子类型兼容：
    emit(chunk) / notify() / set_round_start() / question_text（可写属性）/
    user_stop_requested / finish()。所有事件经 evt 队列由专职写线程送回
    主进程，emit 非阻塞，事件顺序与产生顺序一致。
    """

    def __init__(self, session_id: str, evt_queue: "queue.Queue", generation: int = 0):
        self.session_id = session_id
        self._evt_queue = evt_queue
        # 代次：软停止后新轮不等旧任务退出，旧任务的 task_done 会迟到。
        # 携带代次让主进程能认出“这是旧轮的事件”，不误清新轮的运行标志。
        self.generation = generation
        self._question_text = ""
        self._question_parts = None
        self._question_quotes = None
        self._live_round_no = None
        self._live_round_started_at_ms = None
        self._live_round_model = None
        self._live_round_usage_total = None
        self.user_stop_requested = False
        self.stop_requested = False
        # 写令牌：由 _run_chat_generation 在 worker 进程内创建并挂到本 adapter，
        # 供主进程跨进程读侧车判定是否已撤销（adapter 本身就是 worker 侧 stream）。
        self.round_lease: Any = None
        self.done = False
        self._finish_sent = False
        # 运行中注入的用户消息队列（消息引导）：生成循环在每轮检查点取出，
        # 作为新一轮用户消息追加进 messages 并落盘（inject 命令写入）
        self.injected_messages: "queue.Queue" = queue.Queue()

    def pop_injected_message(self) -> dict | None:
        """非阻塞取一条运行中注入的用户消息；队列为空返回 None。"""
        try:
            return self.injected_messages.get_nowait()
        except queue.Empty:
            return None

    @property
    def question_text(self) -> str:
        return self._question_text

    @question_text.setter
    def question_text(self, value: str) -> None:
        value = str(value or "")
        self._question_text = value
        self._put({"type": "question_text", "text": value})

    # 提问原始部件（多模态时含 media:// 引用）：生成循环经 question_parts 属性
    # 保存副本后，经 evt 队列同步到主进程 stream.question_parts（回放补气泡用）
    @property
    def question_parts(self):
        return self._question_parts

    @question_parts.setter
    def question_parts(self, value) -> None:
        self._question_parts = value if isinstance(value, list) or value is None else None
        self._put({
            "type": "question_parts",
            "parts": self._question_parts,
        })

    # 本轮引用快照（选中文本引用到提问）：经 evt 队列同步到主进程
    # stream.question_quotes（附接回放 marker 携带，前端重建引用卡片用）
    @property
    def question_quotes(self):
        return self._question_quotes

    @question_quotes.setter
    def question_quotes(self, value) -> None:
        self._question_quotes = value if isinstance(value, list) or value is None else None
        self._put({
            "type": "question_quotes",
            "quotes": self._question_quotes,
        })

    # 本轮最终轮次号：round_started 推送时由生成循环写入，经 evt 队列同步到
    # 主进程 stream.live_round_no（附接回放 marker 携带 round 字段用）
    @property
    def live_round_no(self):
        return self._live_round_no

    @live_round_no.setter
    def live_round_no(self, value) -> None:
        try:
            normalized = int(value)
        except (TypeError, ValueError):
            normalized = None
        if normalized is not None and normalized < 1:
            normalized = None
        self._live_round_no = normalized
        self._put({"type": "live_round_no", "round": normalized})

    # 本轮开始墙钟（epoch ms）：与轮次号同处由生成循环写入，经 evt 队列
    # 同步到主进程 stream.live_round_started_at_ms（附接 marker 携带
    # round_started_at 字段，前端大折叠计时下限用）
    @property
    def live_round_started_at_ms(self):
        return self._live_round_started_at_ms

    @live_round_started_at_ms.setter
    def live_round_started_at_ms(self, value) -> None:
        try:
            normalized = int(value)
        except (TypeError, ValueError):
            normalized = None
        if normalized is not None and normalized < 1:
            normalized = None
        self._live_round_started_at_ms = normalized
        self._put({"type": "live_round_started_at", "at_ms": normalized})

    # 本轮生效聊天模型（provider/name/id）：round_model 推送时由生成循环写入，
    # 经 evt 队列同步到主进程 stream.live_round_model（附接回放 marker 携带
    # model 字段用，与 live_round_no 同一思路）
    @property
    def live_round_model(self):
        return self._live_round_model

    @live_round_model.setter
    def live_round_model(self, value) -> None:
        normalized = None
        if isinstance(value, dict):
            normalized = {
                key: str(value[key]).strip()
                for key in ("provider", "name", "id")
                if isinstance(value.get(key), str) and value[key].strip()
            } or None
        self._live_round_model = normalized
        self._put({"type": "live_round_model", "model": normalized})

    @property
    def live_round_usage_total(self):
        return self._live_round_usage_total

    @live_round_usage_total.setter
    def live_round_usage_total(self, value) -> None:
        normalized = dict(value) if isinstance(value, dict) and value else None
        self._live_round_usage_total = normalized
        self._put({"type": "live_round_usage_total", "usage": normalized})

    def _put(self, payload: dict) -> None:
        """所有事件统一出口：自动附着代次，供主进程过滤旧轮迟到事件。

        软停止后新轮不再等旧任务退出，旧轮的 sse/task_done 会迟到。
        `task_done` 已在 finish() 里显式带 generation；其余事件的 generation
        由这里统一补齐，主进程 `_dispatch` 据此丢弃旧代次帧。
        """
        if isinstance(payload, dict) and "generation" not in payload:
            payload["generation"] = self.generation
        self._evt_queue.put(payload)

    def emit(self, chunk: str) -> None:
        if isinstance(chunk, str) and chunk:
            self._put({"type": "sse", "chunk": chunk})

    def emit_event(self, payload: dict) -> None:
        self.emit(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n")

    def notify(self) -> None:
        # 唤醒 SSE 消费者是主进程侧 stream 的职责
        return None

    def set_round_start(self) -> None:
        self._put({"type": "round_start"})

    async def finish(self) -> None:
        self.done = True
        if not self._finish_sent:
            self._finish_sent = True
            self._put({"type": "task_done", "generation": self.generation})


def _emit_uncaught_generate_error(task: "asyncio.Task", adapter: "_WorkerStreamAdapter") -> None:
    """生成任务逃逸异常的统一上报：error SSE 帧 + task_done 收尾。

    生成任务是 fire-and-forget：内部逃逸异常（含 chat_factory 兜底 except
    块内二次抛出等场景）若无上报，任务会静默终止、用户侧看不到任何提示，
    SSE 消费端也要等 worker 空闲退出才能收到结束信号。正常路径（兜底已捕获
    异常后正常返回 / 用户停止取消）不会进入本分支。
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None or isinstance(exc, asyncio.CancelledError):
        return
    adapter.emit_event({"error": f"生成任务异常终止（未捕获异常）：{exc}"})
    if not adapter.done:
        try:
            asyncio.ensure_future(adapter.finish())
        except RuntimeError:
            # 事件循环已关闭（worker 退出中）：无法再调度收尾任务，evt 写线程
            # 随进程退出，主进程 reader 会走崩溃合成路径兜底
            pass


def _complete_worker_generation(task: "asyncio.Task", adapter: "_WorkerStreamAdapter") -> None:
    """Every finished coroutine must release the parent's running state."""
    _emit_uncaught_generate_error(task, adapter)
    if (task.cancelled() or task.exception() is None) and not adapter.done:
        # Preparation can return before the generation loop's finally block
        # (e.g. an invalid model after restart). It is still a finished task.
        asyncio.get_running_loop().create_task(adapter.finish())


def _security_identity():
    from memory.storage_layout import require_identity
    require_identity()
    from security.principal import current
    principal = current()
    return {"user_id": principal.user_id, "directory": str(principal.store.root)} if principal else None


async def _worker_generate(session_id, request_data, adapter, runtime_ollama_models=None,
                           permission_resume_id=None, security_identity=None, tools_cache=None):
    """Only the parent IPC supplies identity; it never comes from model JSON."""
    token = None
    from memory.storage_layout import _REQUIRED
    required_token = _REQUIRED.set(bool(security_identity))
    if security_identity:
        from dataclasses import replace
        from memory.identity_store import IdentityStore
        from security.settings import SecuritySettings
        from security.principal import CURRENT, Principal
        store = IdentityStore(replace(SecuritySettings.from_env(), directory=Path(security_identity["directory"])))
        user = store.user(security_identity["user_id"])
        if not user or not user["enabled"] or store.owner(session_id) != user["id"]:
            raise PermissionError("后台任务账号或资源授权已失效")
        token = CURRENT.set(Principal(user["id"], user["username"], user["role"], "", 0, True, "", store))
    try:
        if security_identity:
            from security.preferences import read as read_preferences
            read_preferences()
        await _worker_generate_authorized(session_id, request_data, adapter, runtime_ollama_models, permission_resume_id, tools_cache)
    finally:
        _REQUIRED.reset(required_token)
        if token is not None:
            CURRENT.reset(token)


async def _worker_generate_authorized(
    session_id: str,
    request_data: dict,
    adapter: _WorkerStreamAdapter,
    runtime_ollama_models: Any = None,
    permission_resume_id: str | None = None,
    tools_cache: Any = None,
) -> None:
    """worker 内执行一次完整生成任务：刷新环境 → 解析会话目录 → chdir → 生成循环。"""
    from config import PROJECT_ROOT as CONFIG_PROJECT_ROOT, ChatLLMRequest
    from env_manager import init_path
    from memory.chat_memory import resolve_session_work_dir

    # 每个任务前刷新 .env / models.json：主进程可能已修改模型/全局配置，
    # 与「每次请求重新解析模型配置」的既有语义保持一致
    try:
        init_path(CONFIG_PROJECT_ROOT)
    except Exception as exc:
        logger.warning(f"worker 刷新环境配置失败（沿用启动时配置）: {exc}")
    # Windows spawn creates a fresh process, so the watcher-owned in-memory
    # catalog is not inherited from the FastAPI process. Restore its snapshot
    # after init_path, which only reloads static config from disk.
    try:
        _apply_runtime_ollama_model_snapshots(runtime_ollama_models)
    except Exception as exc:
        logger.warning(f"worker 恢复运行时 Ollama 模型列表失败: {exc}")
    # 工具探测缓存同理由父进程传入（worker 模块级缓存不共享）：装好后
    # load_all_tools() 直接命中，不再在首 token 前重新拉起 MCP 子进程。
    # 安装失败/无快照时自然回退到现场探测（行为与以前一致）。
    if tools_cache:
        try:
            from factory.agent_runtime import tool_registry as _tool_registry
            if _tool_registry.install_tools_cache_snapshot(tools_cache):
                logger.info(
                    "✅ worker 继承工具探测缓存：%d 个工具，跳过本轮 MCP 重探",
                    len(tools_cache.get("tools") or []),
                )
        except Exception as exc:
            logger.warning(f"worker 安装工具缓存快照失败（将现场探测）: {exc}")

    # 会话工作目录解析：_meta.work_dir 覆盖 → DEFAULT_CHAT_WORK_DIR 兜底；
    # 目录失效时发 warning 并回退，不终止任务
    effective_dir, warning = resolve_session_work_dir(session_id)
    if permission_resume_id:
        from memory.permission_store import task
        saved_task = task(permission_resume_id)
        if not saved_task or saved_task["session"] != session_id:
            raise ValueError("恢复任务身份无效")
        effective_dir = saved_task["data"]["root"]
        if not Path(effective_dir).is_dir():
            raise ValueError("原工作目录已失效，不能恢复执行")
    if warning:
        adapter.emit_event({
            "warning": {"code": "WORK_DIR_FALLBACK", "message": warning}
        })
    if effective_dir:
        try:
            os.chdir(effective_dir)
            logger.info(f"会话 [{session_id}] 生成任务工作目录: {effective_dir}")
        except OSError as exc:
            adapter.emit_event({
                "warning": {
                    "code": "WORK_DIR_CHDIR_FAILED",
                    "message": f"切换工作目录失败（{effective_dir}）: {exc}",
                }
            })
    tool_request = ChatLLMRequest(**(request_data or {}))
    from factory.chat_factory import _run_chat_generation
    await _run_chat_generation(tool_request, adapter, permission_resume_id=permission_resume_id)


async def _interrupt_worker_task(session_id: str, current_task: "asyncio.Task | None", user_stop: bool) -> None:
    """打断 worker 内正在运行的生成任务（新消息打断/手动停止/关停共用）。"""
    if current_task is None or current_task.done():
        return
    current_task.cancel()
    try:
        await current_task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning(f"worker 旧生成任务退出异常（已忽略）: {exc}")


def _lease_already_revoked(session_id: str, lease_path=None, epoch=None) -> bool:
    """指定旧代次的写令牌是否已撤销。

    worker 命令循环不持有登录用户 ContextVar，不能在这里重新按会话 ID
    推断账号目录；真实 IPC 会同时传入父进程已授权的侧车路径与 epoch。
    仅旧测试/兼容调用缺少这两个值时才退回原会话 ID 推断。
    """
    try:
        from factory.agent_runtime.round_lease import check_lease_file, lease_path_for, read_lease_file
        if lease_path is not None and epoch:
            return check_lease_file(Path(lease_path), str(epoch))
        from memory.chat_memory import _get_chat_history_file
        data = read_lease_file(lease_path_for(_get_chat_history_file(session_id)))
        return bool(data and data.get("revoked"))
    except Exception:  # noqa: BLE001
        return False


def _reap_task_in_background(task: "asyncio.Task", session_id: str) -> None:
    """后台收户旧任务：不阻塞当前命令循环，只防未处理异常污染日志。

    安全性：旧轮写令牌已撤销/即将被新轮 epoch 覆盖，它写不进任何历史，
    所以不需要“等它退出”来保证不交错。
    """
    async def _wait() -> None:
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"会话 [{session_id}] 后台收户旧生成任务异常（已忽略）: {exc}")
        else:
            logger.info(f"会话 [{session_id}] 旧生成任务已在后台结束")
    asyncio.create_task(_wait())


async def _worker_loop(session_id: str, cmd_conn, evt_conn) -> None:
    """worker 命令循环：处理 generate/stop/ping/shutdown，空闲自动退出。"""
    loop = asyncio.get_running_loop()
    cmd_queue: asyncio.Queue = asyncio.Queue()

    def _cmd_reader() -> None:
        while True:
            try:
                cmd = cmd_conn.recv()
            except (EOFError, OSError, ValueError):
                break
            loop.call_soon_threadsafe(cmd_queue.put_nowait, {"__raw__": cmd})
        loop.call_soon_threadsafe(cmd_queue.put_nowait, {"__eof__": True})

    threading.Thread(
        target=_cmd_reader, name=f"chat-worker-cmd-{session_id}", daemon=True
    ).start()

    evt_queue: "queue.Queue[Optional[dict]]" = queue.Queue()

    def _evt_writer() -> None:
        while True:
            item = evt_queue.get()
            if item is None:
                break
            _safe_send(evt_conn, item)

    threading.Thread(
        target=_evt_writer, name=f"chat-worker-evt-{session_id}", daemon=True
    ).start()

    idle_timeout = _worker_idle_timeout()
    current_task: asyncio.Task | None = None
    adapter: _WorkerStreamAdapter | None = None
    # worker 侧代次（每收到一次 generate 自增）：随 task_started/task_done 下发，
    # 让主进程能区分“旧轮迟到的收尾”与“新轮的事件”。
    generation_seq = 0
    current_lease_path = None
    current_lease_epoch = None

    try:
        while True:
            try:
                task_active = current_task is not None and not current_task.done()
                timeout = None if task_active else idle_timeout
                cmd = await asyncio.wait_for(cmd_queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                logger.info(f"会话 [{session_id}] worker 空闲退出")
                break
            if cmd.get("__eof__"):
                break
            raw = cmd.get("__raw__")
            if not isinstance(raw, dict):
                continue
            ctype = raw.get("type")
            try:
                if ctype == "ping":
                    evt_queue.put({"type": "pong"})
                elif ctype == "generate":
                    if current_task is not None and not current_task.done():
                        # 携带新用户消息：打断旧任务。
                        #
                        # 旧逻辑无条件等旧任务“完全收尾”再开新轮，而旧任务可能
                        # 卡在工具线程（内置工具 20s 陪等 / MCP 工具 300s 超时），
                        # 用户感知就是“发消息要等十几秒才动”。
                        #
                        # 现在：若上一轮写令牌已被撤销（已软停止）或新轮即将覆盖
                        # 侧车 epoch（旧轮写入必然被 epoch mismatch 拒绕），就不
                        # 再阻塞等它，只 cancel 并交付后台监控。安全性由写令牌
                        # 保证（旧轮已经写不进任何历史），不靠时间窗口。
                        if adapter is not None:
                            adapter.user_stop_requested = False
                            adapter.stop_requested = True
                        old_task = current_task
                        old_task.cancel()
                        if _lease_already_revoked(session_id, current_lease_path, current_lease_epoch):
                            logger.info(
                                "上一轮已被软停止（写令牌已撤销），新轮不等旧任务收尾"
                            )
                            _reap_task_in_background(old_task, session_id)
                        else:
                            # 未停止的普通打断：仍然等收尾（旧任务可能正在落盘
                            # 工具结果，让它写完再开新轮更安全）
                            await _interrupt_worker_task(session_id, old_task, user_stop=False)
                    # The parent allocates the generation before sending this
                    # command. Sharing that id closes the dispatch window in
                    # which an old task_done could arrive before task_started.
                    try:
                        dispatched_generation = int(raw.get("generation") or 0)
                    except (TypeError, ValueError):
                        dispatched_generation = 0
                    generation_seq = max(generation_seq + 1, dispatched_generation)
                    current_lease_path = raw.get("lease_path") or None
                    current_lease_epoch = raw.get("lease_epoch") or None
                    adapter = _WorkerStreamAdapter(session_id, evt_queue, generation=generation_seq)
                    evt_queue.put({"type": "task_started", "generation": generation_seq})
                    current_task = asyncio.create_task(
                        _worker_generate(
                            session_id,
                            raw.get("request") or {},
                            adapter,
                            raw.get("runtime_ollama_models"),
                            raw.get("permission_resume_id"),
                            raw.get("security_identity"),
                            raw.get("tools_cache"),
                        )
                    )

                    def _on_generate_done(
                        task: asyncio.Task,
                        _adapter: _WorkerStreamAdapter = adapter,
                    ) -> None:
                        _complete_worker_generation(task, _adapter)

                    current_task.add_done_callback(_on_generate_done)
                elif ctype == "approval_decision":
                    from factory.agent_runtime.permission_runtime import notify
                    notify(str(raw.get("approval_id") or ""))
                elif ctype == "inject":
                    # 运行中注入用户消息（消息引导）：投递到当前适配器队列，
                    # 生成循环在下一轮检查点取出并作为新一轮继续
                    message = raw.get("message")
                    if (adapter is not None and not adapter.done and current_task is not None
                            and not current_task.done() and isinstance(message, dict)):
                        adapter.injected_messages.put(message)
                        evt_queue.put({"type": "injected", "ok": True, "request_id": raw.get("request_id")})
                    else:
                        evt_queue.put({"type": "injected", "ok": False, "request_id": raw.get("request_id")})
                elif ctype == "cancel_inject":
                    # 撤回尚未消费的注入消息（前端提示行 ×）：按文本匹配移除
                    # 一条；已被生成循环取走（已消费）时回报 ok=False
                    target = str(raw.get("text") or "").strip()
                    message_id = str(raw.get("message_id") or "").strip()
                    removed = False
                    if adapter is not None and (target or message_id):
                        kept = []
                        while True:
                            try:
                                item = adapter.injected_messages.get_nowait()
                            except queue.Empty:
                                break
                            matches = item.get("message_id") == message_id if message_id else _injected_content_text(item) == target
                            if not removed and matches:
                                removed = True
                                continue
                            kept.append(item)
                        for item in kept:
                            adapter.injected_messages.put(item)
                    evt_queue.put({"type": "injected_cancelled", "ok": removed, "request_id": raw.get("request_id")})
                elif ctype == "peek_inject":
                    # 查看尚未消费的注入消息（只读快照，不出队，供前端刷新后恢复提示行）
                    snapshot = []
                    if adapter is not None and not adapter.done:
                        try:
                            pending = list(adapter.injected_messages.queue)
                        except Exception:
                            pending = []
                        for item in pending:
                            if not isinstance(item, dict):
                                continue
                            snapshot.append({
                                "message_id": item.get("message_id") or "",
                                "content": item.get("content"),
                                "quotes": item.get("quotes") or [],
                            })
                    evt_queue.put({"type": "injected_snapshot", "messages": snapshot, "request_id": raw.get("request_id")})
                elif ctype == "stop_sub_agent":
                    from factory.agent_runtime.sub_agent import request_sub_agent_stop
                    ok = request_sub_agent_stop(session_id, str(raw.get("agent_id") or ""))
                    evt_queue.put({
                        "type": "sub_agent_stop_ack", "request_id": raw.get("request_id"), "ok": ok,
                    })
                elif ctype == "stop":
                    reason = "user" if raw.get("reason") == "user" else "interrupt"
                    if current_task is not None and not current_task.done():
                        if adapter is not None:
                            # 手动停止按 stopped 语义落盘；打断按 interrupted 语义
                            adapter.user_stop_requested = (reason == "user")
                            adapter.stop_requested = True
                        current_task.cancel()
                        if _lease_already_revoked(session_id, current_lease_path, current_lease_epoch):
                            # 主进程软停止已撤销写令牌并完成轮次定稿。这里若
                            # await 旧协程，后续 generate 会排在 API 重试/慢工具
                            # 后面，表现为“后台在跑但页面不更新”。旧协程只后台
                            # 回收，其迟到写入与 task_done 分别由 lease/代次拦截。
                            logger.info(f"会话 [{session_id}] 已软停止，worker 不等待旧任务退出")
                            _reap_task_in_background(current_task, session_id)
                        else:
                            await _interrupt_worker_task(session_id, current_task, user_stop=(reason == "user"))
                    else:
                        evt_queue.put({
                            "type": "task_done", "no_task": True,
                            "generation": generation_seq,
                        })
                elif ctype == "shutdown":
                    if adapter is not None:
                        adapter.permission_suspend = True
                        adapter.stop_requested = True
                    from memory.permission_store import suspend_session
                    suspend_session(session_id)
                    if current_task is not None and not current_task.done():
                        if adapter is not None:
                            adapter.user_stop_requested = False
                        await _interrupt_worker_task(session_id, current_task, user_stop=False)
                    break
                else:
                    logger.warning(f"worker 收到未知命令: {ctype!r}")
            except Exception as exc:
                logger.warning(f"worker 处理命令 {ctype!r} 失败: {exc}")
    finally:
        if adapter is not None:
            adapter.permission_suspend = True
            adapter.stop_requested = True
        from memory.permission_store import suspend_session
        suspend_session(session_id)
        if current_task is not None and not current_task.done():
            current_task.cancel()
            try:
                await current_task
            except (asyncio.CancelledError, Exception):
                pass
        from util.mcp_client import close_persistent_mcp_clients
        await asyncio.to_thread(close_persistent_mcp_clients)
        from chat.http_pool import close_idle_connections
        close_idle_connections()
        evt_queue.put(None)  # 让 evt 写线程退出


# ======================================================================
# 主进程侧
# ======================================================================

class SessionWorkerProxy:
    """主进程侧的会话 worker 进程代理：进程生命周期 + 命令发送 + 事件分发。

    - 懒启动：首次 start_generation 时 spawn；
    - reader 线程把 evt Pipe 事件分发给注册的 handler（转发进 _SessionStream）；
    - worker 崩溃/退出由 reader 感知，置 alive=False 并合成 task_done，
      保证 SSE 消费端能收到收尾帧；
    - 事件处理在 reader 线程执行，handler 内通过 loop.call_soon_threadsafe /
      run_coroutine_threadsafe 回到主事件循环。
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._process = None
        self._cmd_conn = None
        self._evt_conn = None
        self._state_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._alive = False
        self._generation_running = False
        # 已见过的最大代次：过滤旧轮迟到的 task_done（软停止后新轮不等旧任务）
        self._latest_generation = 0
        self._handlers: list[Callable[[dict], None]] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # 是否已真实 spawn 过进程：从未启动的代理不是"死亡代理"，
        # 清理时不能弹出（否则每个请求都会重复 spawn 新 worker）
        self._started = False
        # 当前生成任务对应的主进程侧 _SessionStream：
        # 事件按绑定对象转发而不是按注册表查找——打断旧任务并启动新任务的
        # 过渡窗口里，迟到的旧 task_done 不能误把新 stream 置为完成
        self._bound_stream = None
        # 生成代次：每发一次 generate 自增。停止接口靠它区分「我等的那一轮」
        # 和「用户新起的一轮」——旧实现只看 is_generation_running（布尔量共享），
        # 新任务置位后会被误以为旧任务尚未收尾，15s 后强杀正在跑新消息的
        # worker（停止后 15s 内重发就会被吃消息）。
        self._generation_seq = 0

    def bind_stream(self, stream) -> None:
        self._bound_stream = stream

    # ---- 事件循环绑定 ----
    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def loop(self) -> Optional[asyncio.AbstractEventLoop]:
        loop = self._loop
        if loop is not None and loop.is_closed():
            return None
        return loop

    # ---- 进程生命周期 ----
    def _ensure_process(self) -> None:
        with self._state_lock:
            if self._alive and self._process is not None and self._process.is_alive():
                return
            # 清理残留旧进程/旧连接（reader 线程会随旧连接 EOF 自行退出）
            self._terminate_locked()
            ctx = multiprocessing.get_context("spawn")
            parent_cmd, child_cmd = ctx.Pipe(True)
            parent_evt, child_evt = ctx.Pipe(False)
            process = ctx.Process(
                target=worker_main,
                args=(self.session_id, child_cmd, child_evt),
                name=f"chat-worker-{self.session_id}",
                daemon=True,
            )
            process.start()
            self._process = process
            self._cmd_conn = parent_cmd
            self._evt_conn = parent_evt
            self._alive = True
            self._started = True
            self._generation_running = False
            threading.Thread(
                target=self._read_events,
                args=(parent_evt,),
                name=f"chat-worker-reader-{self.session_id}",
                daemon=True,
            ).start()

    def _terminate_locked(self) -> None:
        process = self._process
        self._process = None
        if process is not None and process.is_alive():
            try:
                process.terminate()
                process.join(timeout=3)
            except Exception:
                pass
        for conn in (self._cmd_conn, self._evt_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        self._cmd_conn = None
        self._evt_conn = None
        self._alive = False
        self._generation_running = False

    def _read_events(self, conn) -> None:
        reader_generation = self._latest_generation
        while True:
            try:
                evt = conn.recv()
            except (EOFError, OSError, ValueError):
                break
            if isinstance(evt, dict) and isinstance(evt.get("generation"), int):
                reader_generation = max(reader_generation, evt["generation"])
            self._dispatch(evt)
        try:
            conn.close()
        except Exception:
            pass
        # worker 进程退出/崩溃：感知并合成收尾事件，避免 SSE 消费端悬挂。
        # 之前只合成 task_done——用户侧"任务终止且什么提示没有"；现在补一条
        # 同构 error SSE 帧并把错误说明落盘 JSONL（与聊天循环错误路径一致）。
        with self._state_lock:
            # terminate + respawn 会换 Pipe。旧 reader 的 EOF 只属于旧进程，
            # 绝不能据此清掉新进程已置位的 running，或向新 stream 发 task_done。
            owns_connection = self._evt_conn is conn or (
                self._process is None and self._evt_conn is None
            )
            if not owns_connection:
                return
            was_running = self._generation_running
            self._alive = False
            self._generation_running = False
        if was_running:
            crash_message = "生成任务因 worker 进程退出/崩溃而终止（可能是工具执行导致 worker 异常）"
            self._dispatch({
                "type": "sse",
                "chunk": 'data: ' + json.dumps({'error': crash_message}, ensure_ascii=False) + '\n\n',
                "generation": reader_generation,
            })
            self._dispatch_crash_record(crash_message, reader_generation)
            self._dispatch({
                "type": "task_done", "reason": "worker_exit_or_crash",
                "generation": reader_generation,
            })
        # 同 task_done：旧 Pipe 的最后通知不能清除已预留的新代次运行态。
        self._dispatch({"type": "worker_exit", "generation": reader_generation})

    def _dispatch_crash_record(self, message: str, generation: int) -> None:
        """worker 崩溃时把错误说明落盘会话 JSONL（与聊天循环错误路径同结构）。

        reader 线程不能直接写盘（JSONL 写入靠事件循环侧的管理器缓存与
        跨进程文件锁），这里回主事件循环执行；失败只打日志不影响收尾。
        """
        loop = self.loop
        session_id = self.session_id
        if loop is None or loop.is_closed():
            return

        async def _record() -> None:
            # A new generate may already own the worker by the time the old
            # reader notices EOF. Its crash must not append to the new round.
            if self.generation_seq() != generation:
                return
            try:
                from memory.chat_memory import get_chat_memory_manager
                manager = await get_chat_memory_manager(session_id)
                await manager.add_chat_history({"role": "assistant", "error": message})
            except Exception as exc:
                logger.warning(f"会话 [{session_id}] worker 崩溃错误说明落盘失败: {exc}")

        try:
            asyncio.run_coroutine_threadsafe(_record(), loop)
        except RuntimeError as exc:
            logger.warning(f"会话 [{session_id}] worker 崩溃错误说明调度失败: {exc}")

    def _dispatch(self, evt: dict) -> None:
        if not isinstance(evt, dict):
            return
        evt_type = evt.get("type")
        # 代次隔离：软停止后新轮不再等旧任务退出，旧轮的 task_done 可能
        # 迟到。若不过滤，它会把新轮的运行标志误清为 False（前端看到
        # “已结束”，实际新轮正在跑）。
        evt_gen = evt.get("generation")
        stale = False
        with self._state_lock:
            if isinstance(evt_gen, int):
                if evt_gen < self._latest_generation:
                    stale = True
                elif evt_gen > self._latest_generation:
                    self._latest_generation = evt_gen
            if not stale:
                if evt_type == "task_started":
                    self._generation_running = True
                elif evt_type in ("task_done", "worker_exit"):
                    self._generation_running = False
            handlers = list(self._handlers)
        if stale:
            logger.info(
                f"会话 [{self.session_id}] 忽略旧代次事件 {evt_type}#{evt_gen}"
                f"（当前代次 {self._latest_generation}）"
            )
            return
        for handler in handlers:
            try:
                handler(evt)
            except Exception as exc:
                logger.warning(f"会话 [{self.session_id}] worker 事件处理失败: {exc}")

    # ---- 状态查询 ----
    def is_alive(self) -> bool:
        return self._alive and self._process is not None and self._process.is_alive()

    def is_generation_running(self) -> bool:
        return self._generation_running

    def generation_seq(self) -> int:
        """当前生成代次（每次 start_generation 自增）。停止接口用它判定
        "我等的轮次是否已被新 generate 接管"。"""
        with self._state_lock:
            return self._generation_seq

    def has_started(self) -> bool:
        """是否真实 spawn 过进程（供清理逻辑区分"未启动"与"已死亡"）。"""
        return self._started

    # ---- handler 管理 ----
    def add_handler(self, handler: Callable[[dict], None]) -> None:
        with self._state_lock:
            if handler not in self._handlers:
                self._handlers.append(handler)

    def remove_handler(self, handler: Callable[[dict], None]) -> None:
        with self._state_lock:
            if handler in self._handlers:
                self._handlers.remove(handler)

    # ---- 命令 ----
    def _send(self, payload: dict) -> bool:
        with self._send_lock:
            conn = self._cmd_conn
            if conn is None or not self._alive:
                return False
            return _safe_send(conn, payload)

    def start_generation(self, request_data: dict, permission_resume_id: str | None = None,
                         lease=None) -> bool:
        """确保 worker 存活并发送 generate 命令。"""
        self._ensure_process()
        try:
            from env_manager import get_ollama_runtime_model_snapshots
            runtime_ollama_models = get_ollama_runtime_model_snapshots()
        except Exception as exc:
            logger.warning(f"读取运行时 Ollama 模型快照失败: {exc}")
            runtime_ollama_models = []
        # MCP 工具探测结果同传：worker 是 spawn 的独立进程，模块级缓存不共享，
        # 不传就得在首 token 前重新拉起全部 MCP 子进程（秒级~十秒级）。
        try:
            from factory.agent_runtime import tool_registry as _tool_registry
            tools_cache = _tool_registry.get_tools_cache_snapshot()
        except Exception as exc:
            logger.warning(f"读取工具缓存快照失败（worker 将现场探测）: {exc}")
            tools_cache = None
        # 排队中的 generate 也算运行中，停止接口必须等到它被消费/取消，
        # 不能在 task_started 回执尚未到达时提前宣告停止成功。
        with self._state_lock:
            self._generation_running = True
            # 代次自增：本次 generate 成为「当前需等待的那一轮」，此前的
            # 停止等待方看到代次变化会主动退让（不再插手，更不会强杀）
            self._generation_seq += 1
            # Reserve the generation before IPC. Until task_started arrives,
            # every older event (especially task_done) is already known stale;
            # otherwise it can finish the newly bound stream prematurely.
            self._latest_generation = max(self._latest_generation, self._generation_seq)
            dispatched_generation = self._generation_seq
        sent = self._send({
            "type": "generate",
            "generation": dispatched_generation,
            "request": request_data or {},
            "runtime_ollama_models": runtime_ollama_models,
            "tools_cache": tools_cache,
            "permission_resume_id": permission_resume_id,
            "security_identity": _security_identity(),
            # 父进程在已授权上下文中确定；worker 不重新推断账号存储位置。
            "lease_path": str(getattr(lease, "path", "") or ""),
            "lease_epoch": str(getattr(lease, "epoch", "") or ""),
        })
        if not sent:
            with self._state_lock:
                self._generation_running = False
        return sent

    def request_stop(self, reason: str = "user") -> bool:
        if not self.is_alive():
            return False
        return self._send({"type": "stop", "reason": reason})

    def request_sub_agent_stop(self, agent_id: str, request_id: str) -> bool:
        return self._send({"type": "stop_sub_agent", "agent_id": agent_id, "request_id": request_id})

    def inject_message(self, message: dict, *, request_id: str = "") -> bool:
        """向运行中的生成任务注入一条用户消息（消息引导）。

        worker 未运行或无活动任务时返回 False（调用方回退为普通发送）。
        """
        if not self.is_alive() or not self.is_generation_running():
            return False
        return self._send({"type": "inject", "message": message or {}, "request_id": request_id})

    def cancel_injected_message(self, text: str, *, message_id: str = "", request_id: str = "") -> bool:
        """撤回一条尚未消费的注入消息（按文本匹配）。

        发送即视为已受理（worker 内部按匹配结果移除）；worker 未运行或
        无活动任务时返回 False。
        """
        if not self.is_alive() or not self.is_generation_running():
            return False
        return self._send({"type": "cancel_inject", "text": text, "message_id": message_id, "request_id": request_id})

    def peek_injected_messages(self, *, request_id: str = "") -> bool:
        """查看尚未消费的注入消息（只读快照，不出队）。

        worker 未运行或无活动任务时返回 False。
        """
        if not self.is_alive() or not self.is_generation_running():
            return False
        return self._send({"type": "peek_inject", "request_id": request_id})

    def shutdown(self, timeout: float = 8.0) -> None:
        """优雅关停：通知 worker 收尾后回收进程。"""
        if self.is_alive():
            self._send({"type": "shutdown"})
            try:
                self._process.join(timeout=timeout)
            except Exception:
                pass
        with self._state_lock:
            self._terminate_locked()

    def terminate(self, reason: str = "") -> None:
        """强制终止（等待优雅退出超时后的兜底，JSONL 原子写保证不损坏）。"""
        logger.warning(f"强制终止会话 [{self.session_id}] worker 进程: {reason}")
        with self._state_lock:
            self._terminate_locked()


# 主进程的 worker 代理注册表：session_id -> proxy
_WORKER_PROXIES: dict[str, SessionWorkerProxy] = {}
_worker_proxies_lock = threading.Lock()


def get_worker_proxy(session_id: str) -> SessionWorkerProxy:
    """获取或创建会话 worker 代理（不立即 spawn，首次 generate 时启动）。"""
    with _worker_proxies_lock:
        proxy = _WORKER_PROXIES.get(session_id)
        if proxy is None:
            proxy = SessionWorkerProxy(session_id)
            proxy.add_handler(_make_worker_event_handler(proxy))
            _WORKER_PROXIES[session_id] = proxy
        return proxy


def drop_worker_proxy(session_id: str, shutdown: bool = True) -> None:
    """移除并（可选）关停会话 worker 代理。"""
    with _worker_proxies_lock:
        proxy = _WORKER_PROXIES.pop(session_id, None)
    if proxy is not None and shutdown:
        try:
            proxy.shutdown()
        except Exception as exc:
            logger.warning(f"关停会话 [{session_id}] worker 失败: {exc}")


def sweep_dead_worker_proxies() -> None:
    """清理"曾启动过、进程已死且无生成任务"的 worker 代理，防止注册表膨胀。

    从未 spawn 过的代理（刚创建、等待首次 generate）不在此列——弹出它们
    会导致每次请求都重复创建代理并 spawn 新进程。
    """
    with _worker_proxies_lock:
        dead = [
            session_id
            for session_id, proxy in _WORKER_PROXIES.items()
            if proxy.has_started()
            and not proxy.is_alive()
            and not proxy.is_generation_running()
        ]
        for session_id in dead:
            proxy = _WORKER_PROXIES.pop(session_id, None)
            if proxy is not None:
                try:
                    proxy.shutdown()
                except Exception:
                    pass


def _injected_content_text(message: Any) -> str:
    """提取注入消息的纯文本（撤回匹配用；与主进程 content_part_to_text 口径一致）。"""
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        ).strip()
    return ""


def peek_worker_proxy(session_id: str) -> Optional[SessionWorkerProxy]:
    """只读查找会话 worker 代理（不创建、不 spawn）。"""
    with _worker_proxies_lock:
        return _WORKER_PROXIES.get(session_id)


def get_running_worker_session_ids() -> list[str]:
    """Read the existing registry without creating proxies or starting workers."""
    with _worker_proxies_lock:
        proxies = list(_WORKER_PROXIES.items())
    return [sid for sid, proxy in proxies if proxy.is_generation_running()]


def _make_worker_event_handler(proxy: SessionWorkerProxy) -> Callable[[dict], None]:
    """把 worker 事件转发进绑定的 _SessionStream（reader 线程执行）。"""

    def _handle(evt: dict) -> None:
        evt_type = evt.get("type")
        stream = proxy._bound_stream
        if stream is None:
            return
        # bind_stream 到新 start_generation 预留代次之间有一个极短窗口。
        # 旧 task_done 若恰好落在这里，不得直接 finish 新流。
        expected_generation = getattr(stream, "worker_generation", None)
        event_generation = evt.get("generation")
        if (isinstance(expected_generation, int) and isinstance(event_generation, int)
                and event_generation != expected_generation):
            return
        loop = proxy.loop
        if evt_type == "sse":
            stream.emit(str(evt.get("chunk") or ""))
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(stream.notify)
                except RuntimeError:
                    pass
        elif evt_type == "round_start":
            stream.set_round_start()
        elif evt_type == "question_text":
            stream.question_text = str(evt.get("text") or "")
        elif evt_type == "question_parts":
            # 提问原始部件（media:// 引用形态）：直接赋值不回发事件队列
            #（_SessionStream 为普通属性，无 setter 副作用）
            try:
                stream.question_parts = evt.get("parts")
            except Exception:
                pass
        elif evt_type == "question_quotes":
            # 本轮引用快照：附接回放 marker 携带（前端重建引用卡片用）
            try:
                stream.question_quotes = evt.get("quotes")
            except Exception:
                pass
        elif evt_type == "live_round_no":
            # 本轮最终轮次号：附接回放 marker 携带 round 字段用
            try:
                stream.live_round_no = evt.get("round")
            except Exception:
                pass
        elif evt_type == "live_round_started_at":
            # 本轮开始墙钟：附接回放 marker 携带 round_started_at 字段用
            try:
                at_ms = evt.get("at_ms")
                stream.live_round_started_at_ms = int(at_ms) if at_ms else None
            except Exception:
                pass
        elif evt_type == "live_round_model":
            # 本轮生效聊天模型：附接回放 marker 携带 model 字段用
            try:
                stream.live_round_model = evt.get("model")
            except Exception:
                pass
        elif evt_type == "live_round_usage_total":
            # 缓冲区截断时仍能在附接 marker 中提供最新的整轮绝对用量。
            try:
                stream.live_round_usage_total = evt.get("usage")
            except Exception:
                pass
        elif evt_type == "task_done":
            if not stream.done and loop is not None:
                try:
                    asyncio.run_coroutine_threadsafe(stream.finish(), loop)
                except RuntimeError:
                    pass

    return _handle
